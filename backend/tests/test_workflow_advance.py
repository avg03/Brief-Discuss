from contextlib import contextmanager

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from briefready.api.projects import AdvanceWorkflowRequest, advance_workflow
from briefready.brief_store import create_initial_brief_snapshot, review_generated_brief
from briefready.db import Base
from briefready.errors import ModelUnavailableError
from briefready.models import QualityRunRecord, QuestionRecord, SimulationRunRecord
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.security import issue_owner_token
from briefready.service import ProjectService
from briefready.workflow import build_workflow


def test_owner_advance_schedules_and_resumes_secondary_then_audits(monkeypatch):
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    saver = InMemorySaver()

    @contextmanager
    def checkpoints():
        yield build_workflow(saver)

    def provider_unavailable(**_kwargs):
        raise ModelUnavailableError("Test provider unavailable")

    monkeypatch.setattr("briefready.api.projects.engine", lambda: db)
    monkeypatch.setattr("briefready.api.projects.postgres_workflow", checkpoints)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", provider_unavailable)
    owner = issue_owner_token()
    with Session(db) as session, session.begin():
        project = create_project(session, owner.digest)
        add_source(session, project.id, "Customers must be able to book an appointment.")
        primary = add_question(session, project.id, "Scope", "What should visitors be able to do?")
        submit_answer(session, project.id, primary.id, "Customers must be able to book an appointment.",
                      "initial-answer", expected_project_version=1)
        create_initial_brief_snapshot(session, project.id, expected_project_version=project.version)
        project_id, version = project.id, project.version

    def advance(current_version):
        return advance_workflow(project_id, AdvanceWorkflowRequest(expected_project_version=current_version),
                                f"Bearer {owner.plaintext}")

    with pytest.raises(HTTPException) as unauthorized:
        advance_workflow(project_id, AdvanceWorkflowRequest(expected_project_version=version), "Bearer invalid")
    assert unauthorized.value.status_code == 404

    config = {"configurable": {"thread_id": str(project_id)}}
    status = advance(version)
    assert status.next_action == "answer_secondary"
    assert len(status.open_question_ids) == 3
    assert advance(status.project_version) == status
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(SimulationRunRecord)) == 1
        assert session.scalar(select(func.count()).select_from(QualityRunRecord)) == 0

    rounds = []
    while status.next_action == "answer_secondary":
        rounds.append(len(status.open_question_ids))
        current_version = status.project_version
        assert build_workflow(saver).get_state(config).values["question_ids"] == [
            str(question_id) for question_id in status.open_question_ids
        ]
        for question_id in status.open_question_ids:
            with Session(db) as session:
                question = session.get(QuestionRecord, question_id)
                assert question.phase == "secondary" and question.form_schema["kind"] == "long_text"
            with checkpoints() as graph:
                ProjectService(db, graph).submit_project_answer(
                    project_id, question_id, "The salon receptionist handles this during business hours.",
                    str(question_id), owner.plaintext, expected_project_version=current_version,
                )
            current_version += 1
        assert not build_workflow(saver).get_state(config).next
        status = advance(current_version)

    assert rounds == [3]
    assert status.next_action == "review_brief"
    with Session(db) as session, session.begin():
        run = session.scalar(select(QualityRunRecord).where(QualityRunRecord.project_version == status.project_version))
        assert run.result_json["document_audit_status"] == "failed"
        assert run.result_json["reliability"]["verification"] == "partial"
        review_generated_brief(session, project_id, expected_project_version=status.project_version,
                               allow_incomplete=True)

    ready = advance(status.project_version + 1)
    assert ready.next_action == "review_brief"
    assert not ready.open_question_ids


def test_advance_does_not_extract_without_client_action(monkeypatch):
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    owner = issue_owner_token()
    monkeypatch.setattr("briefready.api.projects.engine", lambda: db)
    with Session(db) as session, session.begin():
        project_id = create_project(session, owner.digest).id
    status = advance_workflow(project_id, AdvanceWorkflowRequest(expected_project_version=1),
                              f"Bearer {owner.plaintext}")
    assert status.next_action == "extract" and status.project_version == 1


def test_ready_project_runs_freelancer_before_synthesis_and_skips_empty_followup(monkeypatch, caplog):
    from briefready.recommendations import RecommendationBatch, record_recommendations
    from briefready.security import hash_token
    from briefready.simulation import SimulationResult
    from briefready.workflow_advance import advance_project_workflow
    from briefready.workflow_status import workflow_status

    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_NOVEL_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", "")
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    monkeypatch.setattr("briefready.review_service.simulate_v3",
                        lambda *args, **kwargs: SimulationResult(modules=[], findings=[], model_used=False))
    def provider_unavailable():
        raise ModelUnavailableError("Test provider unavailable")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", provider_unavailable)
    with Session(db) as session, session.begin():
        project = create_project(session, hash_token("owner"))
        project.draft_objective = "Sell clothing online"
        add_source(session, project.id, "Customers place orders using website checkout.")
        question = add_question(session, project.id, "Scope", "Where do customers place orders?", rule_id="ordering_method")
        submit_answer(session, project.id, question.id, "Customers place orders using website checkout.",
                      "order-answer", expected_project_version=1)
        project_id, version = project.id, project.version
        assert workflow_status(session, project_id).next_action == "run_simulation"

    with caplog.at_level("INFO", logger="uvicorn.error.workflow"):
        status = advance_project_workflow(db, project_id, version, ensure_questions=lambda _: pytest.fail("Unexpected follow-up"))
        assert status.next_action == "review_recommendations" and status.recommendations
        with Session(db) as session, session.begin():
            version = record_recommendations(session, project_id, "owner", RecommendationBatch(expected_project_version=status.project_version))
        status = advance_project_workflow(db, project_id, version, ensure_questions=lambda _: pytest.fail("Unexpected follow-up"))
    assert status.next_action == "review_brief"
    assert status.client_details_ready_to_ask and not status.open_question_ids
    stages = [record.args[0] for record in caplog.records if record.msg.startswith("workflow_stage=")]
    assert stages == ["simulation_db_read", "freelancer_graph_and_discovery", "simulation_db_write",
                      "run_simulation", "generate_brief"]
