from contextlib import contextmanager

from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from briefready.db import Base
from briefready.errors import ModelUnavailableError
from briefready.main import app
from briefready.models import EvidenceRecord, RequirementRecord
from briefready.repository import add_source, create_project
from briefready.security import issue_owner_token
from briefready.workflow import build_workflow


def test_planning_api_limits_conversation_and_skips_to_draft(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    credential = issue_owner_token()
    with Session(engine) as session, session.begin():
        project = create_project(session, credential.digest)
        source = add_source(session, project.id, "Customers can browse the collection and place orders online.")
        requirement = RequirementRecord(project_id=project.id, text=source.raw_text, status="confirmed",
            origin="explicit_requirement", version=1)
        session.add(requirement)
        session.flush()
        session.add(EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=source.id,
            start_offset=0, end_offset=len(source.raw_text), quote=source.raw_text))
        project_id = project.id
    graph = build_workflow(InMemorySaver())
    @contextmanager
    def workflow():
        yield graph
    calls = []
    def unavailable():
        calls.append(True)
        raise ModelUnavailableError("Synthetic outage")
    for module in ("questions", "projects"):
        monkeypatch.setattr(f"briefready.api.{module}.engine", lambda: engine)
        monkeypatch.setattr(f"briefready.api.{module}.postgres_workflow", workflow)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", unavailable)
    client = TestClient(app)
    root = f"/api/projects/{project_id}"
    headers = {"Authorization": f"Bearer {credential.plaintext}"}
    preview = client.get(root + "/questions/planning", headers=headers)
    assert preview.status_code == 200
    expected_ids = [rule["id"] for rule in preview.json()["selected"]]
    response = client.post(root + "/questions/plan", json={"expected_project_version": 1}, headers=headers)
    assert response.status_code == 200
    assert [question["rule_id"] for question in response.json()] == expected_ids
    assert len(expected_ids) == 1
    assert expected_ids == ["ordering_method"]
    assert all(question["planning"]["catalog_version"] == 4 for question in response.json())
    version = 2
    for question in response.json():
        answer_headers = {**headers, "Idempotency-Key": "answer-" + question["id"]}
        payload = {"expected_project_version": version, "raw_text": "Not sure"}
        answered = client.post(root + f"/questions/{question['id']}/answers", json=payload, headers=answer_headers)
        assert answered.status_code == 200
        retry = client.post(root + f"/questions/{question['id']}/answers", json=payload, headers=answer_headers)
        assert retry.json()["duplicate"] is True
        version += 1
    resumed = client.get(root + "/questions/planning", headers=headers)
    assert resumed.status_code == 200
    assert not set(expected_ids).intersection(rule["id"] for rule in resumed.json()["selected"])
    assert client.get(root + "/workflow", headers=headers).json()["next_action"] == "plan_primary"
    assert calls == []
    assert client.post(root + "/questions/plan", json={
        "expected_project_version": version, "mode": "details"}, headers=headers).status_code == 409
    assert client.post(root + "/questions/stop", json={"expected_project_version": version}, headers=headers).status_code == 204
    assert client.get(root + "/workflow", headers=headers).json()["next_action"] == "run_simulation"
    engine.dispose()
