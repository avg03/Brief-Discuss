from datetime import timedelta
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError

from briefready.api.briefs import _pdf_response
from briefready.brief_store import brief_validation_status
from briefready.brief_synthesis import DocumentVerdict
from briefready.checkpoint import postgres_workflow
from briefready.db import Base, session_scope
from briefready.errors import ModelUnavailableError
from briefready.models import BriefVersionRecord, ProjectRecord, WorkflowStageRecord, now_utc
from briefready.repository import ConflictError, add_question, add_source, create_project, submit_answer
from briefready.review_service import generate_project_brief, retry_brief_verification
from briefready.slack_delivery import post_to_slack, reserve_delivery
from briefready.service import ProjectService
from briefready.workflow_execution import assert_stage_lease, claim_stage, finish_stage, stage_lease
from briefready.working_memory import ProjectMemory, project_memory


@pytest.fixture
def project_db():
    test_url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    db = create_engine(test_url or "sqlite://")
    if not test_url:
        Base.metadata.create_all(db)
    with session_scope(db) as session:
        project_id = create_project(session, "owner").id
    yield db, project_id
    db.dispose()


def test_expired_stage_fences_first_worker_and_retryable_db_error_is_recorded(project_db):
    db, project_id = project_db
    first = claim_stage(db, project_id, 1, "run_simulation", "test")
    with session_scope(db) as session:
        session.get(WorkflowStageRecord, first[0]).lease_until = now_utc() - timedelta(seconds=1)
    second = claim_stage(db, project_id, 1, "run_simulation", "test")
    with pytest.raises(ConflictError), stage_lease(first), session_scope(db) as session:
        assert_stage_lease(session, project_id)
        session.get(ProjectRecord, project_id).status = "invalid"
    finish_stage(db, first)
    with stage_lease(second), session_scope(db) as session:
        assert_stage_lease(session, project_id)
        assert session.get(ProjectRecord, project_id).status == "draft"
    finish_stage(db, second, error=OperationalError(None, None, OSError("offline"), connection_invalidated=True))
    with session_scope(db) as session:
        row = session.get(WorkflowStageRecord, second[0])
        assert row.status == "failed_retryable" and row.error_code == "database_transaction_failed"
    with pytest.raises(ConflictError, match="retry budget"):
        claim_stage(db, project_id, 1, "run_simulation", "test")


@pytest.mark.parametrize("offline", [True, False])
def test_redis_outage_or_stale_hit_keeps_postgres_projection(project_db, monkeypatch, offline):
    db, project_id = project_db
    with session_scope(db) as session:
        session.get(ProjectRecord, project_id).version = 2
    written = []

    class RedisFailure(Exception):
        pass

    class Cache:
        def get(self, key):
            if offline:
                raise RedisFailure
            return ProjectMemory(project_id=project_id, revision=1, status="draft", facts=[],
                                 decisions=[], questions=[], recent_events=[], affected_keys=[]).model_dump_json()

        def eval(self, *args):
            if offline:
                raise RedisFailure
            written.append(ProjectMemory.model_validate_json(args[4]))

    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", "redis://fixture")
    monkeypatch.setattr("briefready.working_memory._redis_from_url", lambda _: (Cache(), RedisFailure))
    assert project_memory(db, project_id, 2).revision == 2
    assert [snapshot.revision for snapshot in written] == ([] if offline else [2])


@pytest.mark.parametrize("superseded", [False, True])
def test_independent_verification_retries_exact_saved_draft(project_db, monkeypatch, superseded):
    db, project_id = project_db
    with session_scope(db) as session:
        raw = "Visitors can view the studio's portfolio."
        add_source(session, project_id, raw)
        question = add_question(session, project_id, "Portfolio", "What should visitors see?")
        submit_answer(session, project_id, question.id, raw, "fixture", expected_project_version=1)
        version = session.get(ProjectRecord, project_id).version

    class Verifier:
        available = False
        calls = 0

        def generate(self, prompt, schema, *, reasoning):
            assert schema is DocumentVerdict and reasoning
            self.calls += 1
            if not self.available:
                raise ModelUnavailableError("Fixture verifier outage", code="ReadTimeout")
            if superseded:
                with session_scope(db) as session:
                    session.get(ProjectRecord, project_id).version += 1
            return DocumentVerdict(status="passed")

    verifier = Verifier()
    monkeypatch.setattr("briefready.review_service._post_primary_provider",
                        lambda role, **kwargs: verifier if role == "verification" else None)
    draft = generate_project_brief(db, project_id, version)
    with session_scope(db) as session:
        assert brief_validation_status(session, draft) == "unvalidated_draft"
        version = session.get(ProjectRecord, project_id).version
    verifier.available = True
    if superseded:
        with pytest.raises(ConflictError, match="Project changed"):
            retry_brief_verification(db, project_id, version)
        with session_scope(db) as session:
            assert brief_validation_status(session, draft) == "unvalidated_draft"
        return
    checked = retry_brief_verification(db, project_id, version)
    assert checked.id == draft.id and checked.content_markdown == draft.content_markdown
    assert verifier.calls == 2
    with session_scope(db) as session:
        assert len(list(session.scalars(select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id)))) == 1
        assert brief_validation_status(session, checked) == "validated"
    with pytest.raises(ConflictError):
        retry_brief_verification(db, project_id, version - 1)


def test_postgres_checkpoint_reopens_after_a_durable_answer_without_checkpoint_write(project_db, monkeypatch):
    db, project_id = project_db
    if db.dialect.name != "postgresql":
        pytest.skip("Requires an isolated PostgreSQL checkpointer")
    monkeypatch.setenv("DATABASE_URL", os.environ["BRIEFREADY_TEST_POSTGRES_URL"])
    with session_scope(db) as session:
        question_id = add_question(session, project_id, "Delivery area", "Where do you deliver?").id
    config = {"configurable": {"thread_id": str(project_id)}}
    with postgres_workflow() as graph:
        ProjectService(db, graph).ensure_workflow_started(project_id)
        assert graph.get_state(config).next
    with session_scope(db) as session:
        answer = submit_answer(session, project_id, question_id, "Bengaluru", "fixture", expected_project_version=1)
        answer_id = answer.answer.id
    with postgres_workflow() as graph:
        ProjectService(db, graph).ensure_workflow_started(project_id)
        state = graph.get_state(config)
        assert not state.next and state.values["last_question_id"] == str(question_id)
    with session_scope(db) as session:
        duplicate = submit_answer(session, project_id, question_id, "Bengaluru", "fixture", expected_project_version=1)
        assert duplicate.duplicate and duplicate.answer.id == answer_id


def test_truncated_pdf_does_not_become_a_download(monkeypatch):
    row = BriefVersionRecord(id=uuid4(), project_id=uuid4(), content_markdown="# Example")
    monkeypatch.setattr("briefready.api.briefs.render_brief_pdf", lambda _: b"%PDF-1.7\n")
    with pytest.raises(HTTPException) as caught:
        _pdf_response(row)
    assert caught.value.status_code == 503 and caught.value.detail["code"] == "pdf_export_unavailable"
    assert row.content_markdown == "# Example"


def test_ambiguous_slack_delivery_remains_deduplicated(project_db, monkeypatch):
    db, project_id = project_db

    def no_response(*args, **kwargs):
        raise httpx.ReadTimeout("Fixture response lost")

    monkeypatch.setattr(httpx.Client, "post", no_response)
    with session_scope(db) as session:
        row, message = reserve_delivery(session, project_id, expected_project_version=1, idempotency_key="original")
        row.state = post_to_slack("https://hooks.slack.com/services/fixture", message)
        assert row.state == "unknown"
    with session_scope(db) as session:
        same, message = reserve_delivery(session, project_id, expected_project_version=1, idempotency_key="original")
        assert same.id == row.id and message is None
        with pytest.raises(ConflictError, match="may have been delivered"):
            reserve_delivery(session, project_id, expected_project_version=1, idempotency_key="second-key")
