import os
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from briefready.api import simulation
from briefready.contracts import RequirementStatus
from briefready.db import Base, session_scope
from briefready.models import DecisionRecord, EvidenceRecord, QuestionRecord, RequirementRecord, SimulationRunRecord
from briefready.repository import add_question, add_source, create_project
from briefready.requirement_review import revise_requirement
from briefready.security import hash_token
from briefready.simulation import Finding, SimulationResult
from briefready.simulation_store import scope_fingerprint
from briefready.workflow_scenarios import explore_workflows


def _fact(session, project_id, text, metadata=None):
    source = add_source(session, project_id, text)
    row = RequirementRecord(project_id=project_id, text=text, status="confirmed",
                            origin="explicit_requirement", decision_coverage=metadata or {})
    session.add(row)
    session.flush()
    span = EvidenceRecord(requirement_id=row.id, requirement_version=1, source_id=source.id, quote=text,
                          start_offset=0, end_offset=len(text))
    session.add(span)
    session.flush()
    return row.id, span.id


def test_simulation_projects_saved_counts_owned_quotes_and_current_question_status(monkeypatch):
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    db = (create_engine(url) if url else
          create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool))
    if not url:
        Base.metadata.create_all(db)
    monkeypatch.setattr(simulation, "engine", lambda: db)
    app = FastAPI()
    app.include_router(simulation.router)
    with session_scope(db) as session:
        owner = create_project(session, hash_token("owner"))
        other = create_project(session, hash_token("other"))
        booking, booking_evidence = _fact(session, owner.id, "Customers can book appointments.")
        _, foreign_evidence = _fact(session, other.id, "Another project's policy.")
        question = add_question(session, owner.id, "Capacity", "How many bookings can share a slot?",
                                phase="secondary", rule_id="booking_capacity")
        scenarios = explore_workflows({"appointment_booking"}, [], scope_evidence={"appointment_booking": (booking_evidence,)})
        finding = Finding(decision_id="booking_capacity", triggering_requirement_id=booking, scenario="boundary",
                          question=question.prompt, owner="client", severity="high", rationale="Capacity limits affect bookings.",
                          evidence_ids=[booking_evidence, foreign_evidence, uuid4()])
        saved = SimulationResult(modules=[], findings=[finding], model_used=False, workflow_scenarios=scenarios)
        session.add(SimulationRunRecord(project_id=owner.id, project_version=owner.version,
                                        scope_fingerprint=scope_fingerprint(session, owner.id),
                                        result_json=saved.model_dump(mode="json")))
    route = f"/api/projects/{owner.id}/simulation"
    headers = {"X-Project-Token": "Bearer owner"}
    with TestClient(app) as client:
        assert client.get(route, headers={"X-Project-Token": "Bearer other"}).status_code == 404
        first = client.get(route, headers=headers)
        assert first.status_code == 200
        review = first.json()
        assert not review["stale"]
        assert review["result"]["workflow_scenarios"]["scenarios_evaluated"] == scenarios.scenarios_evaluated
        assert review["finding_dispositions"]["booking_capacity"] == {"status": "question_open", "question_id": str(question.id)}
        assert review["evidence"] == {str(booking_evidence): {"requirement_id": str(booking), "requirement_version": 1,
                                                             "quote": "Customers can book appointments.", "current": True}}
        with session_scope(db) as session:
            revise_requirement(session, owner.id, booking, new_text="Customers can book consultation slots.",
                               new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
            _fact(session, owner.id, "Allow four bookings per slot.", {
                "requirement_version": 1, "links": {"booking_capacity": "resolved"},
            })
            session.get(QuestionRecord, question.id).state = "answered"
            session.get(DecisionRecord, question.decision_id).state = "answered"
        updated = client.get(route, headers=headers).json()
        assert updated["stale"] and updated["evidence"][str(booking_evidence)]["current"] is False
        assert updated["finding_dispositions"]["booking_capacity"]["status"] == "resolved"
        assert updated["resolved_followups"] == [{
            "decision_id": "booking_capacity", "question_id": str(question.id), "question": question.prompt,
        }]
    db.dispose()
