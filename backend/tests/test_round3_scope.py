import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

import pytest
from sqlalchemy import create_engine

from briefready.contracts import RequirementStatus
from briefready.db import Base, session_scope
from briefready.models import ProjectRecord
from briefready.repository import ConflictError, add_question, create_project, submit_answer
from briefready.requirement_review import revise_requirement
from briefready.scope_dependencies import affected_scope, canonical_decision, capability_dependencies, shortlist_workflows
from briefready.scope_events import scope_events_after
from briefready.working_memory import ProjectMemory, _PUBLISH, project_memory


@pytest.fixture
def scope_engine():
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    engine = create_engine(url or "sqlite://")
    if not url:
        Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _answer_project(engine):
    with session_scope(engine) as session:
        project = create_project(session, "test-owner")
        question = add_question(session, project.id, "Delivery area", "Where do you deliver?",
                                rule_id="delivery_regions")
        return project.id, question.id


def test_answer_retry_and_requirement_remapping(scope_engine) -> None:
    project_id, question_id = _answer_project(scope_engine)
    with session_scope(scope_engine) as session:
        created = submit_answer(session, project_id, question_id, "Bengaluru", "first", expected_project_version=1)
        assert not created.duplicate
    with session_scope(scope_engine) as session:
        duplicate = submit_answer(session, project_id, question_id, "Bengaluru", "first", expected_project_version=1)
        assert duplicate.duplicate and duplicate.answer.id == created.answer.id
        event, = scope_events_after(session, project_id, 0)
        requirement_id, = event.changes["requirement_versions"]
        revise_requirement(session, project_id, UUID(requirement_id), new_text="Deliver across India",
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
    with session_scope(scope_engine) as session:
        first, change = scope_events_after(session, project_id, 0)
        assert (first.revision, change.revision) == (2, 3)
        assert "decision:delivery_regions" in change.changes["old_keys"]
        assert "decision:delivery_regions" not in change.changes["new_keys"]
        affected = affected_scope(change, capability_dependencies())
        assert "slot:delivery.service_area" in affected
        assert "scenario:delivery.address_outside_area" in affected
        assert "scenario:appointment_booking.concurrent_booking" not in affected


def test_rolled_back_answer_leaves_no_event_and_can_retry(scope_engine) -> None:
    project_id, question_id = _answer_project(scope_engine)
    with pytest.raises(RuntimeError, match="abort transaction"):
        with session_scope(scope_engine) as session:
            submit_answer(session, project_id, question_id, "Bengaluru", "retry", expected_project_version=1)
            raise RuntimeError("abort transaction")
    with session_scope(scope_engine) as session:
        assert session.get(ProjectRecord, project_id).version == 1
        assert scope_events_after(session, project_id, 0) == []
        assert not submit_answer(session, project_id, question_id, "Bengaluru", "retry",
                                 expected_project_version=1).duplicate


def test_registry_aliases_and_reverse_index_removal() -> None:
    assert canonical_decision("refund_policy") == "decision:refund_policy"
    assert canonical_decision("decision:refund_policy") == "decision:refund_policy"
    assert canonical_decision("unmapped") is None
    index = capability_dependencies()
    scenario = "scenario:payment_refund.refund_after_payment"
    slot = "slot:payment_refund.refund_allowed"
    initial = index.fingerprint(scenario, {slot: "v1", "unrelated": "v1"}, configuration="v1")
    assert index.fingerprint(scenario, {slot: "v1", "unrelated": "v2"}, configuration="v1") == initial
    assert index.fingerprint(scenario, {slot: "v2"}, configuration="v1") != initial
    assert scenario in index.affected({"decision:refund_policy"})
    index.replace_inputs(scenario, ())
    assert scenario not in index.affected({"decision:refund_policy"})


def test_workflow_shortlist_uses_evidence_or_a_known_decision() -> None:
    text = "Customers need online appointment booking."
    assert "appointment_booking" in shortlist_workflows(text, [text])
    assert shortlist_workflows(text, ["Use a blue logo."], active_capabilities=["booking"]) == ()
    assert shortlist_workflows("Bengaluru", ["Bengaluru"], decision_ids=["delivery_regions"]) == ("delivery",)


def test_postgres_serializes_competing_scope_writes(scope_engine) -> None:
    if scope_engine.dialect.name != "postgresql":
        pytest.skip("Set BRIEFREADY_TEST_POSTGRES_URL to an isolated migrated PostgreSQL database")
    project_id, question_id = _answer_project(scope_engine)
    start = Barrier(2)

    def submit(value: str) -> str:
        start.wait(timeout=5)
        try:
            with session_scope(scope_engine) as session:
                submit_answer(session, project_id, question_id, value, value, expected_project_version=1)
                return "accepted"
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, ["India", "Bengaluru"])) == ["accepted", "conflict"]
    with session_scope(scope_engine) as session:
        assert session.get(ProjectRecord, project_id).version == 2
        event, = scope_events_after(session, project_id, 0)
        assert event.revision == 2


def test_live_redis_revision_fence_and_rebuild(scope_engine, monkeypatch) -> None:
    url = os.getenv("BRIEFREADY_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set BRIEFREADY_TEST_REDIS_URL to an isolated Redis service")
    from redis import Redis

    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", url)
    monkeypatch.setenv("BRIEFREADY_MEMORY_FACT_LIMIT", "32")
    monkeypatch.setenv("BRIEFREADY_MEMORY_TTL_SECONDS", "60")
    project_id, question_id = _answer_project(scope_engine)
    client = Redis.from_url(url, decode_responses=True)
    key = f"briefready:scope:v1:{project_id}:32"
    initial = project_memory(scope_engine, project_id, 1)
    with session_scope(scope_engine) as session:
        submit_answer(session, project_id, question_id, "Bengaluru", "first", expected_project_version=1)
    current = project_memory(scope_engine, project_id, 2)
    assert current.recent_events and "decision:delivery_regions" in current.affected_keys
    assert "Bengaluru" not in current.model_dump_json()
    assert 0 < client.ttl(key) <= 60
    assert client.eval(_PUBLISH, 1, key, 1, initial.model_dump_json(), 900) == 0
    assert ProjectMemory.model_validate_json(client.get(key)) == current
    client.delete(key)
    assert project_memory(scope_engine, project_id, 2) == current
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", "redis://127.0.0.1:1")
    assert project_memory(scope_engine, project_id, 2) == current
