import os
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from briefready import conversation, review_doubt, review_service
from briefready.api import conversation as conversation_api
from briefready.brief_store import project_brief_context
from briefready.capability_classifier import ChoiceAnswer, DecisionsClassifier
from briefready.contracts import ConversationDoubtProof, SpokenAnswer
from briefready.db import Base, session_scope
from briefready.errors import ModelUnavailableError
from briefready.freelancer_recognition import CapabilityProposals, CapabilityReview
from briefready.freelancer_v3 import TaskProposal
from briefready.models import (
    ConversationTurnRecord, EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, RequirementRevisionRecord,
    ScopeEventRecord, SimulationRunRecord, SourceRecord, WorkflowDoubtRecord, now_utc,
)
from briefready.primary_compilation import _current_inputs, primary_messages
from briefready.primary_state import empty_dialogue
from briefready.repository import ConflictError, add_question, add_source, create_project, submit_answer
from briefready.security import hash_token
from briefready.scope_events import record_scope_change
from briefready.service import ProjectService
from briefready.simulation import SimulationResult
from briefready.workflow_execution import claim_stage


def test_current_question_history_omits_previous_doubt_and_reply(monkeypatch):
    engine = _database()
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_ENABLED", "true")
    monkeypatch.setattr(conversation_api, "engine", lambda: engine)
    voice = uuid4()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        first = add_question(session, project.id, "Bookings", "What kind of booking?")
        current = add_question(session, project.id, "Payment", "How do people pay?")
        first.state = "answered"
        for question, words in [(first, "What does a booking request mean?"), (current, "When should they pay?")]:
            session.add(ConversationTurnRecord(project_id=project.id, session_id=voice, client_turn_id=uuid4(),
                question_id=question.id, original_text=words, reviewed_text=words, source_revision=project.version,
                reply_revision=project.version, reply=words + " Reply.", state="ready", attempts=1, lease_until=now_utc()))
    app = FastAPI()
    app.include_router(conversation_api.router)
    path = f"/api/projects/{project.id}/conversation/{voice}"
    with TestClient(app) as client:
        headers = {"X-Project-Token": "Bearer owner"}
        response = client.get(path, headers=headers, params={"current_only": "true", "question_id": str(current.id)})
        assert response.status_code == 200
        assert [item["question_id"] for item in response.json()["turns"]] == [str(current.id)]
        assert "booking request" not in response.text
        assert not client.get(path, headers=headers, params={"current_only": "true"}).json()["turns"]
        assert len(client.get(path, headers=headers).json()["turns"]) == 2


@pytest.mark.parametrize("grounded", [True, False])
def test_primary_review_doubt_is_grounded_revision_bound_and_saved_once(monkeypatch, grounded):
    engine = _database()
    calls = []
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        project.primary_dialogue = empty_dialogue()
        source = add_source(session, project.id, "Build a website for workshop bookings.")

    class Nano:
        def generate(self, prompt, schema, *, reasoning):
            assert not reasoning and schema is review_doubt.PromptDraft
            assert "Build a website for workshop bookings." in prompt
            calls.append(prompt)
            return schema(question="What budget should we plan for the workshop website?", slot_id="budget",
                          source_id=source.id, quote=source.raw_text if grounded else "Unsupported wording.")

    monkeypatch.setattr(review_doubt, "_conversation_provider", Nano)
    propose = lambda: review_doubt.propose_review_doubt(engine, project.id, "owner", 1)
    assert propose() is None and not calls
    claim_stage(engine, project.id, 1, "compile_primary", "test")
    prompt = propose()
    assert propose() == prompt and len(calls) == 1
    if not grounded:
        assert prompt is None
        return
    reply = review_doubt.ReviewDoubtAnswer(expected_project_version=1, raw_text="The budget is ₹85,000.",
                                         recognized_text="The budget is 5,000.")
    assert review_doubt.answer_review_doubt(engine, project.id, prompt.id, "owner", reply) == 2
    assert review_doubt.answer_review_doubt(engine, project.id, prompt.id, "owner", reply) == 2
    with session_scope(engine) as session:
        supplements = list(session.scalars(select(SourceRecord).where(SourceRecord.project_id == project.id,
                                                                       SourceRecord.kind == "review_doubt")))
        assert len(supplements) == 1 and supplements[0].recognized_text == reply.recognized_text
        assert primary_messages(session, project.id)[-1]["text"] == reply.raw_text
        assert primary_messages(session, project.id)[-1]["question"] == prompt.prompt
        publication_evidence = next(item for item in project_brief_context(session, project.id).conversation
                                    if item["id"] == str(supplements[0].id))
        assert publication_evidence["question"] == prompt.prompt
        with pytest.raises(ConflictError):
            _current_inputs(session, project.id, 1, [])


def test_advance_restarts_compilation_after_optional_review_reply(monkeypatch):
    from briefready import workflow_advance as advance
    from briefready.workflow_status import WorkflowStatus

    engine = _database()
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", " ")
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        question_id = uuid4()
        project.primary_dialogue = {**empty_dialogue(), "review_doubt": {"id": str(question_id), "prompt": "What is the budget?"}}
        add_source(session, project.id, "Build an online shop.")

    def status(session, project_id):
        row = session.get(ProjectRecord, project_id)
        return WorkflowStatus(project_id=project_id, project_version=row.version,
                              next_action="review_brief" if row.primary_dialogue.get("compilation") else "compile_primary")

    seen = []

    def compile_snapshot(db, project_id, version):
        with session_scope(db) as session:
            messages = primary_messages(session, project_id)
        seen.append((version, len(messages)))
        if version == 1:
            review_doubt.answer_review_doubt(db, project_id, question_id, "owner",
                review_doubt.ReviewDoubtAnswer(expected_project_version=1, raw_text="Budget is ₹85,000."))
        with session_scope(db) as session:
            row = _current_inputs(session, project_id, version, messages)
            row.primary_dialogue = {**row.primary_dialogue, "compilation": {"status": "complete"}}

    monkeypatch.setattr(advance, "workflow_status", status)
    monkeypatch.setattr(advance, "compile_primary", compile_snapshot)
    final = advance.advance_project_workflow(engine, project.id, 1, ensure_questions=lambda _: None)
    assert final.next_action == "review_brief" and seen == [(1, 1), (2, 2)]


def test_opt_in_review_doubt_caps_presentations_and_preserves_each_answer(monkeypatch):
    engine = _database()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        project.primary_dialogue = empty_dialogue()
        source = add_source(session, project.id, "Build an online shop with a quick launch.")
    proposed = iter([("budget", "What budget should the shop fit?"),
                     ("delivery_timeline", "When must the shop launch?")])

    class Nano:
        def generate(self, prompt, schema, *, reasoning):
            slot, question = next(proposed)
            assert str(source.id) not in prompt
            return schema(question=question, slot_id=slot, source_id=1, quote=source.raw_text)

    monkeypatch.setattr(review_doubt, "_conversation_provider", Nano)
    expected = ["The budget is ₹85,000.", "Launch within six weeks."]
    prompts = []
    for version, answer in enumerate(expected, 1):
        claim_stage(engine, project.id, version, "compile_primary", "test")
        doubt = review_doubt.propose_review_doubt(engine, project.id, "owner", version)
        assert doubt is not None
        prompts.append(doubt.prompt)
        assert review_doubt.propose_review_doubt(engine, project.id, "owner", version) == doubt
        with session_scope(engine) as session:
            dialogue = session.get(ProjectRecord, project.id).primary_dialogue
            assert not review_doubt.reply_active(dialogue, version)
        review_doubt.change_reply_state(engine, project.id, doubt.id, "owner",
                                       review_doubt.ReviewDoubtInput(expected_project_version=version), skip=False)
        with session_scope(engine) as session:
            dialogue = session.get(ProjectRecord, project.id).primary_dialogue
            assert review_doubt.reply_active(dialogue, version)
        assert review_doubt.answer_review_doubt(engine, project.id, doubt.id, "owner",
            review_doubt.ReviewDoubtAnswer(expected_project_version=version, raw_text=answer)) == version + 1
    claim_stage(engine, project.id, 3, "compile_primary", "test")
    assert review_doubt.propose_review_doubt(engine, project.id, "owner", 3) is None
    with session_scope(engine) as session:
        messages = primary_messages(session, project.id)[1:]
        assert [item["text"] for item in messages] == expected
        assert [item["question"] for item in messages] == prompts
        rows = list(session.scalars(select(WorkflowDoubtRecord).where(WorkflowDoubtRecord.project_id == project.id)))
        assert {row.decision_id for row in rows} == {"budget", "timeline"}
        assert all(row.context["answer_source_id"] for row in rows)


def test_compilation_waits_for_a_started_review_reply_and_continues_after_skip(monkeypatch):
    import time

    from briefready import primary_compilation

    engine = _database()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        doubt_id = uuid4()
        project.primary_dialogue = {**empty_dialogue(), "review_doubt": {
            "id": str(doubt_id), "prompt": "What is the project budget?", "revision": 1,
        }}
        add_source(session, project.id, "Build a workshop booking website.")
        messages = primary_messages(session, project.id)
    claim_stage(engine, project.id, 1, "compile_primary", "test")
    reply = review_doubt.ReviewDoubtInput(expected_project_version=1)
    review_doubt.change_reply_state(engine, project.id, doubt_id, "owner", reply, skip=False)
    events = []

    def skip_between_attempts(_):
        events.append("waiting")
        review_doubt.change_reply_state(engine, project.id, doubt_id, "owner", reply, skip=True)

    def persist(session, row, *_args, **_kwargs):
        assert row.primary_dialogue["review_doubt"]["dismissed"]
        events.append("compiled")

    monkeypatch.setattr(time, "sleep", skip_between_attempts)
    monkeypatch.setattr(primary_compilation, "persist_compilation", persist)
    primary_compilation._finish_compilation(engine, project.id, 1, messages, None, stopping="fixture",
                                            failures=[], attempts=1, uncovered_objectives=None)
    assert events == ["waiting", "compiled"]


def _database():
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    if url:
        return create_engine(url)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine


@pytest.mark.parametrize(("choice", "confidence", "expected"), [
    ("answer", .98, "answer"), ("question", .96, "question"), ("mixed", .94, "mixed"),
    ("question", .40, "unclear"), ("timeout", 0, "unavailable"), ("stale", 0, None),
])
def test_main_voice_intent_is_revision_bound_and_never_saves_answers(monkeypatch, choice, confidence, expected):
    engine = _database()
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_MAIN_VOICE_ROUTING_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_FOUNDRY_ENABLED", "false")
    monkeypatch.setenv("MICROSOFT_DECISIONS_ENDPOINT", "https://test.invalid")
    monkeypatch.setenv("MICROSOFT_DECISIONS_DEPLOYMENT", "test")
    monkeypatch.setenv("MICROSOFT_DECISIONS_API_KEY", "test")
    monkeypatch.setenv("MICROSOFT_DECISIONS_MIN_CONFIDENCE", ".85")
    monkeypatch.setattr(conversation_api, "engine", lambda: engine)
    with session_scope(engine) as session:
        owner = create_project(session, hash_token("owner"))
        question = add_question(session, owner.id, "Booking", "Should customers pick a time slot?")
    app = FastAPI()
    app.include_router(conversation_api.router)
    client = TestClient(app)
    route = f"/api/projects/{owner.id}/conversation/{uuid4()}/main-intent"
    body = {"question_id": str(question.id), "expected_project_version": owner.version, "transcript": "What does a time slot mean"}
    calls = []

    def decide(_classifier, state, instructions, criteria, *, attempts, timeout):
        assert attempts == 1 and timeout == 2.0
        assert state["active_question"] == question.prompt and state["transcript"] == body["transcript"]
        assert set(instructions) == {"intent"} and set(criteria) == {"answer", "question", "mixed", "unclear"}
        calls.append(1)
        if choice == "timeout":
            raise httpx.ReadTimeout("simulation")
        if choice == "stale":
            with session_scope(engine) as session:
                session.get(ProjectRecord, owner.id).version += 1
            return {"intent": ChoiceAnswer(type="choice", choice="question", probabilities={"question": .99})}
        return {"intent": ChoiceAnswer(type="choice", choice=choice, probabilities={choice: confidence})}

    monkeypatch.setattr(DecisionsClassifier, "choices", decide)
    assert client.post(route, json=body, headers={"X-Project-Token": "Bearer other"}).status_code == 404
    headers = {"X-Project-Token": "Bearer owner"}
    assert client.post(route, json={**body, "question_id": str(uuid4())}, headers=headers).status_code == 409
    response = client.post(route, json=body, headers=headers)
    assert response.status_code == (200 if expected else 409)
    if expected:
        assert response.json() == {"project_version": owner.version, "kind": expected}
    assert calls == [1]
    with session_scope(engine) as session:
        assert session.get(QuestionRecord, question.id).state == "open"
        assert session.scalar(select(ConversationTurnRecord).where(ConversationTurnRecord.project_id == owner.id)) is None


@pytest.mark.parametrize("scenario", ["disabled", "conflict", "low_confidence", "outage", "bad_label", "stale"])
def test_foundry_conversation_advice_is_bounded_and_preserves_local_authority(monkeypatch, scenario):
    engine = _database()
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_FOUNDRY_ENABLED", "false" if scenario == "disabled" else "true")
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "existing")
    monkeypatch.setenv("MICROSOFT_DECISIONS_ENDPOINT", "https://fixture.test")
    monkeypatch.setenv("MICROSOFT_DECISIONS_DEPLOYMENT", "decision-fixture")
    monkeypatch.setenv("MICROSOFT_DECISIONS_API_KEY", "fixture-key")
    monkeypatch.setenv("MICROSOFT_DECISIONS_MAX_QUESTIONS", "6")
    monkeypatch.setenv("MICROSOFT_DECISIONS_MIN_CONFIDENCE", "0.85")
    original_policy = "Refunds are open for 14 days."
    private = "Refunds secret account label."
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        question = add_question(session, project.id, "Returns", "How should customers request refunds?")
        for text, metadata in ((original_policy, {}), (private, {"links": {"project_name": "resolved"}})):
            record = RequirementRecord(project_id=project.id, text=text, status="confirmed",
                                       origin="explicit_requirement", decision_coverage=metadata)
            session.add(record)
            source = add_source(session, project.id, text)
            session.add(EvidenceRecord(requirement_id=record.id, requirement_version=1, source_id=source.id,
                                       start_offset=0, end_offset=len(text), quote=text))
    first, second = "Refunds are open for 45 days.", "Maybe add gift wrapping."
    transcript = f"{first} {second}"
    monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(reply="Review these.", candidates=[
        conversation.CandidateDraft(quote=first, statement="first paraphrase", kind="new"),
        conversation.CandidateDraft(quote=second, statement=second, kind="new"),
        conversation.CandidateDraft(quote="fabricated quote", statement="absent", kind="new"),
    ]))
    calls = []
    real_client = httpx.Client

    def respond(request):
        calls.append(json.loads(request.content))
        assert request.url.path == "/providers/microsoft/v1/systemone"
        payload = calls[-1]
        assert payload["model"] == "decision-fixture" and len(payload["questions"]) == 2
        assert payload["state"]["quote_0"] == {"quote": first, "current_evidence": [original_policy]}
        raw = request.content.decode()
        assert not any(value in raw for value in (private, "fabricated quote", "first paraphrase", "raw dictation"))
        with session_scope(engine) as session:
            saved = session.scalar(select(ConversationTurnRecord).where(ConversationTurnRecord.project_id == project.id))
            assert saved.state == "processing" and saved.original_text == "raw dictation"
            if scenario == "stale":
                record_scope_change(session, session.get(ProjectRecord, project.id), "test_revision")
        if scenario == "outage":
            return httpx.Response(503)
        choice = "invented_label" if scenario == "bad_label" else "potential_conflict"
        confidence = .65 if scenario == "low_confidence" else .99
        return httpx.Response(200, json={"answers": {
            "quote_0": {"type": "choice", "choice": choice, "probabilities": {choice: confidence}},
            f"quote_{len(first) + 1}": {"type": "choice", "choice": "supported_new", "probabilities": {"supported_new": .99}},
        }})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    session_id = uuid4()
    request = conversation.TurnInput(client_turn_id=uuid4(), original_text="raw dictation",
                                     reviewed_text=transcript, question_id=question.id, expected_project_version=1)
    result = conversation.submit_conversation(engine, project.id, session_id, "owner", request)
    assert len(calls) == (0 if scenario == "disabled" else 1)
    assert conversation.submit_conversation(engine, project.id, session_id, "owner", request).model_dump() == result.model_dump()
    assert len(calls) == (0 if scenario == "disabled" else 1)
    if scenario == "stale":
        assert result.turn.status == "stale" and not result.turn.candidates and result.project_version == 2
        return
    candidate, tentative = result.turn.candidates
    assert result.turn.status == "ready" and not tentative["can_confirm"] and not tentative["can_draft"]
    assert candidate["can_confirm"] == candidate["can_draft"] == (scenario != "conflict")
    with session_scope(engine) as session:
        assert len(list(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project.id)))) == 2
    if scenario in {"conflict", "low_confidence"}:
        assert candidate["foundry_advice"]["label"] == "potential_conflict"
        assert candidate["foundry_advice"]["source_revision"] == 1
    else:
        assert "foundry_advice" not in candidate
    if scenario == "conflict":
        with pytest.raises(ConflictError, match="further clarification"):
            conversation.review_conversation_candidates(engine, project.id, session_id, result.turn.id, "owner",
                conversation.CandidateReview(expected_project_version=1, selections=[conversation.CandidateSelection(start=0)]))


def test_owner_routes_save_turn_before_reply_and_never_promote_model_candidates(monkeypatch):
    engine = _database()
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_ENABLED", "true")
    monkeypatch.setattr(conversation_api, "engine", lambda: engine)
    app = FastAPI()
    app.include_router(conversation_api.router)
    client = TestClient(app)
    with session_scope(engine) as session:
        owner = create_project(session, hash_token("owner"))
        other = create_project(session, hash_token("other"))
    calls = []

    def reply(_engine, project_id, session_id, turn_id, revision, request):
        with session_scope(engine) as session:
            saved = session.get(ConversationTurnRecord, turn_id)
            assert saved.state == "processing" and saved.original_text == "I ship in cities"
            assert saved.reviewed_text == "I ship in Pune"
        duplicate = conversation.submit_conversation(engine, project_id, session_id, "owner", request)
        assert duplicate.turn.status == "processing" and duplicate.turn.id == turn_id
        with pytest.raises(conversation.ConversationLimit):
            conversation.submit_conversation(engine, project_id, session_id, "owner",
                                             request.model_copy(update={"client_turn_id": uuid4()}))
        calls.append(turn_id)
        return conversation.ConversationReply(reply="Which postcodes do you want to cover?", candidates=[
            conversation.CandidateDraft(quote="ship in Pune", statement="Deliver in Pune.", kind="new"),
            conversation.CandidateDraft(quote="express delivery", statement="Offer express delivery.", kind="new"),
        ])

    monkeypatch.setattr(conversation, "_get_reply", reply)
    session_id, key = uuid4(), uuid4()
    path = f"/api/projects/{owner.id}/conversation/{session_id}"
    body = dict(client_turn_id=str(key), original_text="I ship in cities", reviewed_text="I ship in Pune",
                expected_project_version=1)
    assert client.get(path, headers={"X-Project-Token": "Bearer other"}).status_code == 404
    headers = {"X-Project-Token": "Bearer owner"}
    response = client.post(path + "/turns", json=body, headers=headers)
    assert response.status_code == 200
    original = response.json()["turn"]
    assert original["status"] == "ready"
    assert [(item["quote"], item["start"], item["status"]) for item in original["candidates"]] == [
        ("ship in Pune", 2, "provisional"),
    ]
    assert client.post(path + "/turns", json=body, headers=headers).json()["turn"] == original
    assert client.post(path + "/turns", json={**body, "reviewed_text": "Different"}, headers=headers).status_code == 409
    assert client.get(path, headers=headers).json()["turns"] == [original]
    assert client.get(f"/api/projects/{other.id}/conversation/{session_id}",
                      headers={"X-Project-Token": "Bearer other"}).json()["turns"] == []
    with session_scope(engine) as session:
        assert session.get(ProjectRecord, owner.id).version == 1
        assert session.scalar(select(RequirementRecord).where(RequirementRecord.project_id == owner.id)) is None
        assert session.scalar(select(EvidenceRecord.id).join(RequirementRecord).where(RequirementRecord.project_id == owner.id)) is None
    assert len(calls) == 1


def test_reply_failure_retry_and_revision_fence_preserve_reviewed_text(monkeypatch):
    engine = _database()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
    session_id = uuid4()
    request = conversation.TurnInput(client_turn_id=uuid4(), reviewed_text="Can you explain checkout?", expected_project_version=1)

    def moved(*args):
        with session_scope(engine) as session:
            session.get(ProjectRecord, project.id).version = 2
        return conversation.ConversationReply(reply="An old reply", candidates=[])

    monkeypatch.setattr(conversation, "_get_reply", moved)
    first = conversation.submit_conversation(engine, project.id, session_id, "owner", request)
    assert first.turn.status == "stale" and not first.turn.reply and first.turn.retry_allowed
    assert conversation.submit_conversation(engine, project.id, session_id, "owner", request) == first

    def failed(*args):
        raise ModelUnavailableError("offline")

    monkeypatch.setattr(conversation, "_get_reply", failed)
    retry = request.model_copy(update={"retry": True, "expected_project_version": 2})
    final = conversation.submit_conversation(engine, project.id, session_id, "owner", retry)
    assert final.turn.id == first.turn.id and final.turn.status == "failed" and not final.turn.retry_allowed
    assert final.turn.source_revision == 1 and final.turn.reply_revision == 2
    assert final.turn.original_text == final.turn.reviewed_text == request.reviewed_text


def test_review_batches_additions_corrections_and_question_suppression(monkeypatch):
    engine = _database()
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_ENABLED", "true")
    monkeypatch.setattr(conversation_api, "engine", lambda: engine)
    app = FastAPI()
    app.include_router(conversation_api.router)
    client = TestClient(app)
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        question = add_question(session, project.id, "Ordering", "How do customers order?", rule_id="ordering_method")
        previous = RequirementRecord(project_id=project.id, text="Customers can call for returns.",
                                     status="confirmed", origin="explicit_requirement")
        session.add(previous)
        source = add_source(session, project.id, previous.text)
        session.add(EvidenceRecord(requirement_id=previous.id, requirement_version=1, source_id=source.id,
                                   start_offset=0, end_offset=len(previous.text), quote=previous.text))

    new, correction = "All orders must go through WhatsApp.", "Correction: customers must email for returns."
    transcript = f"{new} {correction} What if we add subscriptions? We do not offer instant refunds."
    monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(reply="Review these.", candidates=[
        conversation.CandidateDraft(quote=new, statement="Use an automated WhatsApp integration.", kind="new"),
        conversation.CandidateDraft(quote=correction, statement="Return requests must use email.", kind="correction"),
        conversation.CandidateDraft(quote="add subscriptions", statement="Add subscriptions.", kind="new"),
        conversation.CandidateDraft(quote="offer instant refunds", statement="Offer instant refunds.", kind="new"),
    ]))
    session_id = uuid4()
    turn = conversation.submit_conversation(engine, project.id, session_id, "owner", conversation.TurnInput(
        client_turn_id=uuid4(), original_text="An unedited dictation", reviewed_text=transcript, expected_project_version=1,
    )).turn
    assert [item["can_confirm"] for item in turn.candidates] == [True, True, False, False]
    first, second, hypothetical, negated = [item["start"] for item in turn.candidates]
    path = f"/api/projects/{project.id}/conversation/{session_id}/turns/{turn.id}/review"
    headers = {"X-Project-Token": "Bearer owner"}
    selections = [{"start": first}, {"start": second, "requirement_id": str(previous.id), "requirement_version": 1}]
    body = {"expected_project_version": 1, "selections": selections}
    assert client.post(path, json=body, headers={"X-Project-Token": "Bearer other"}).status_code == 404
    assert client.post(path.replace(str(session_id), str(uuid4())), json=body, headers=headers).status_code == 404
    for bad in ({"start": second}, {"start": hypothetical}, {"start": negated},
                {**selections[1], "requirement_version": 2}, {**selections[1], "requirement_id": str(uuid4())}):
        assert client.post(path, json={**body, "selections": [selections[0], bad]}, headers=headers).status_code == 409
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 200
    saved = response.json()
    assert saved["project_version"] == 2 and saved["turn"]["reviewed"]
    assert [item["status"] for item in saved["turn"]["candidates"]] == ["confirmed", "confirmed", "provisional", "provisional"]
    assert client.post(path, json={**body, "selections": selections[::-1]}, headers=headers).json() == saved
    assert client.post(path, json={**body, "selections": [selections[0]]}, headers=headers).status_code == 409
    retry = conversation.TurnInput(client_turn_id=turn.client_turn_id, original_text="An unedited dictation",
                                   reviewed_text=transcript, expected_project_version=2, retry=True)
    assert conversation.submit_conversation(engine, project.id, session_id, "owner", retry).turn.reviewed

    with session_scope(engine) as session:
        requirements = {row.text: row for row in session.scalars(select(RequirementRecord).where(
            RequirementRecord.project_id == project.id))}
        assert set(requirements) == {new, correction}
        assert requirements[correction].id == previous.id and requirements[correction].version == 2
        revision = session.scalar(select(RequirementRevisionRecord).where(RequirementRevisionRecord.requirement_id == previous.id))
        assert revision.old_text == previous.text
        event = session.scalars(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project.id)).one()
        assert event.operation == "conversation_review" and len(event.changes["evidence_ids"]) == 2
        assert str(turn.id) in event.changes["origin_ids"]
        assert session.get(QuestionRecord, question.id).state == "answered"
        for evidence_id in event.changes["evidence_ids"]:
            span = session.get(EvidenceRecord, UUID(evidence_id))
            source = session.get(SourceRecord, span.source_id)
            assert source.raw_text == transcript and source.raw_text[span.start_offset:span.end_offset] == span.quote


def test_conversation_review_rejects_stale_turn_and_replays_duplicate_without_revision(monkeypatch):
    engine = _database()
    quote = "We deliver in Pune."
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        session.add(RequirementRecord(project_id=project.id, text="We deliver in Pune",
                                      status="confirmed", origin="explicit_requirement"))
    monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(
        reply="Review delivery.", candidates=[conversation.CandidateDraft(quote=quote, statement=quote, kind="new")]))
    session_id = uuid4()
    request = conversation.TurnInput(client_turn_id=uuid4(), reviewed_text=quote, expected_project_version=1)
    turn = conversation.submit_conversation(engine, project.id, session_id, "owner", request).turn
    with session_scope(engine) as session:
        record_scope_change(session, session.get(ProjectRecord, project.id), "test_unrelated_change")
    review = conversation.CandidateReview(expected_project_version=1, selections=[conversation.CandidateSelection(start=0)])
    with pytest.raises(ConflictError, match="Project changed"):
        conversation.review_conversation_candidates(engine, project.id, session_id, turn.id, "owner", review)
    refreshed = conversation.submit_conversation(engine, project.id, session_id, "owner",
                                                 request.model_copy(update={"expected_project_version": 2, "retry": True}))
    review.expected_project_version = 2
    saved = conversation.review_conversation_candidates(engine, project.id, session_id, refreshed.turn.id, "owner", review)
    assert saved.project_version == 2 and saved.turn.reviewed and saved.turn.candidates[0]["status"] == "duplicate"
    assert conversation.review_conversation_candidates(engine, project.id, session_id, turn.id, "owner", review) == saved


def test_postgres_conversation_reviews_share_one_revision_fence(monkeypatch):
    engine = _database()
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locking is required")
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
    monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(
        reply="Review your requirement.",
        candidates=[conversation.CandidateDraft(quote=args[-1].reviewed_text, statement="A new policy.", kind="new")]))
    turns = []
    for quote in ("We deliver in Pune.", "We deliver in Delhi."):
        session_id = uuid4()
        turn = conversation.submit_conversation(engine, project.id, session_id, "owner", conversation.TurnInput(
            client_turn_id=uuid4(), reviewed_text=quote, expected_project_version=1,
        )).turn
        turns.append((session_id, turn.id))
    gate = Barrier(2)

    def review_turn(entry):
        gate.wait(timeout=5)
        try:
            return conversation.review_conversation_candidates(engine, project.id, *entry, "owner", conversation.CandidateReview(
                expected_project_version=1, selections=[conversation.CandidateSelection(start=0)],
            )).project_version
        except ConflictError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(review_turn, turns))
    assert results.count(2) == results.count("stale") == 1
    with session_scope(engine) as session:
        assert session.scalars(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project.id)).one().revision == 2


def test_conversation_discovery_runs_on_confirmed_unmapped_evidence_and_reuses_unchanged_scope(monkeypatch):
    engine = _database()
    monkeypatch.setattr(review_service, "symbolic_workflow_enabled", lambda: False)
    monkeypatch.setattr(review_service.DecisionsClassifier, "from_env", lambda **_kwargs: None)
    ordinary = "Show a collection of our completed campaigns."
    booking = "Customers can choose an open half hour to speak with a designer."
    unknown = "Customers can collect a coloured badge at the front desk."
    correction = "Correction: visitors should meet the designer without choosing a time."
    proposals = []

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is TaskProposal:
                return schema(tasks=[], findings=[])
            data = json.loads(prompt.split("\n", 1)[1])
            if schema is CapabilityProposals:
                proposals.append([item["text"] for item in data["scope"]])
                mappings = [{"requirement_id": item["requirement_id"], "evidence_id": item["evidence"][0]["id"],
                             "capability": {ordinary: "portfolio", booking: "booking"}.get(item["text"], "invented_badge")}
                            for item in data["scope"]]
                return schema(mappings=mappings)
            assert schema is CapabilityReview and reasoning
            return schema(mappings=[{**item, "verdict": "supported"} for item in data["proposals"]])

    monkeypatch.setattr(review_service, "_post_primary_provider", lambda *_args, **_kwargs: Provider())
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        source = add_source(session, project.id, ordinary)
        fact = RequirementRecord(project_id=project.id, text=ordinary, status="confirmed", origin="explicit_requirement")
        session.add(fact)
        session.flush()
        session.add(EvidenceRecord(requirement_id=fact.id, requirement_version=1, source_id=source.id, start_offset=0,
                                   end_offset=len(ordinary), quote=ordinary))
    initial = review_service.run_freelancer_review(engine, project.id, 1)
    assert initial.result_json["capabilities"][str(fact.id)] == ["portfolio"]
    session_id = uuid4()

    def send_quote(quote, version, kind="new"):
        monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(reply="Review this.", candidates=[
            conversation.CandidateDraft(quote=quote, statement=quote, kind=kind),
        ]))
        return conversation.submit_conversation(engine, project.id, session_id, "owner", conversation.TurnInput(
            client_turn_id=uuid4(), reviewed_text=quote, expected_project_version=version)).turn

    def confirm(turn, revision, **target):
        saved = conversation.review_conversation_candidates(engine, project.id, session_id, turn.id, "owner",
            conversation.CandidateReview(expected_project_version=revision,
                selections=[conversation.CandidateSelection(start=0, **target)]))
        return UUID(saved.turn.candidates[0]["requirement_id"])

    pending = send_quote(booking, 1)
    assert review_service.run_freelancer_review(engine, project.id, 1).id == initial.id
    assert proposals == [[ordinary]]
    booking_id = confirm(pending, 1)
    after_booking = SimulationResult.model_validate(review_service.run_freelancer_review(engine, project.id, 2).result_json)
    assert proposals == [[ordinary], [booking]]
    assert after_booking.capabilities[booking_id] == ["booking"]
    assert after_booking.capabilities[fact.id] == ["portfolio"]
    assert after_booking.capability_discovery[booking_id].conversation
    assert set(after_booking.capability_discovery[booking_id].verified_mappings) == {"booking"}
    assert any(item.triggering_requirement_id == booking_id and item.evidence_ids for item in after_booking.findings)
    assert review_service.run_freelancer_review(engine, project.id, 2).result_json["diagnostics"]["conversation_discovery_inputs"] == 1
    assert len(proposals) == 2

    unknown_id = confirm(send_quote(unknown, 2), 2)
    after_unknown = SimulationResult.model_validate(review_service.run_freelancer_review(engine, project.id, 3).result_json)
    assert proposals[-1] == [unknown] and len(proposals) == 3
    assert after_unknown.capability_discovery[unknown_id].status == "unmapped"
    assert after_unknown.capability_discovery[unknown_id].evidence_ids
    assert not after_unknown.capabilities[unknown_id]
    assert after_unknown.capability_discovery[booking_id] == after_booking.capability_discovery[booking_id]

    assert confirm(send_quote(correction, 3, "correction"), 3, requirement_id=booking_id, requirement_version=1) == booking_id
    after_correction = SimulationResult.model_validate(review_service.run_freelancer_review(engine, project.id, 4).result_json)
    assert proposals[-1] == [correction] and len(proposals) == 4
    assert after_correction.capability_discovery[booking_id].status == "unmapped"
    assert not after_correction.capabilities[booking_id]
    assert not any(item.triggering_requirement_id == booking_id for item in after_correction.findings)
    assert after_correction.capability_discovery[unknown_id] == after_unknown.capability_discovery[unknown_id]


def test_spoken_formal_answer_preserves_original_and_uses_reviewed_text_as_evidence():
    engine = _database()
    voice = SpokenAnswer(session_id=uuid4(), recognized_text="Around one weak")
    with session_scope(engine) as session:
        project = create_project(session, "owner")
        question = add_question(session, project.id, "Delivery", "What is your delivery time?")
        result = submit_answer(session, project.id, question.id, "Around one week", "voice-1",
                               expected_project_version=1, voice=voice)
        assert result.answer.voice_metadata == {**voice.model_dump(mode="json"), "revision": 1}
        assert session.scalar(select(EvidenceRecord.quote).where(EvidenceRecord.answer_id == result.answer.id)) == "Around one week"
    with session_scope(engine) as session:
        assert submit_answer(session, project.id, question.id, "Around one week", "voice-1",
                             expected_project_version=2, voice=voice).duplicate
        with pytest.raises(ConflictError, match="different answer"):
            submit_answer(session, project.id, question.id, "Around one week", "voice-1", expected_project_version=2)


def test_only_concrete_candidates_linked_to_the_open_question_can_be_drafted(monkeypatch):
    engine = _database()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        question = add_question(session, project.id, "Delivery", "Where do you deliver?", rule_id="delivery_regions")
    monkeypatch.setattr(conversation, "_get_reply", lambda *args: conversation.ConversationReply(reply="Review these details.", candidates=[
        conversation.CandidateDraft(quote="Deliver to Pune", statement="Deliver in Pune.", kind="new", decision_id="delivery_regions"),
        conversation.CandidateDraft(quote="also Nashik", statement="Deliver in Nashik.", kind="new", decision_id="invented-id"),
        conversation.CandidateDraft(quote="change Mumbai", statement="Change the Mumbai offer.", kind="correction", decision_id="delivery_regions"),
    ]))
    request = conversation.TurnInput(client_turn_id=uuid4(), reviewed_text="Deliver to Pune, also Nashik, and change Mumbai.",
                                     question_id=question.id, expected_project_version=1)
    result = conversation.submit_conversation(engine, project.id, uuid4(), "owner", request)
    assert [item["decision_id"] for item in result.turn.candidates] == ["decision:delivery_regions", None, "decision:delivery_regions"]
    assert [item["can_draft"] for item in result.turn.candidates] == [True, False, False]
    assert result.turn.candidates[0]["quote"] == "Deliver to Pune"
    with session_scope(engine) as session:
        assert session.scalar(select(RequirementRecord).where(RequirementRecord.project_id == project.id)) is None


def _issued_doubt(engine):
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        run = SimulationRunRecord(project_id=project.id, project_version=1, scope_fingerprint="f" * 64, result_json={})
        session.add(run)
        statement = "Checkout supports online payments."
        source = add_source(session, project.id, statement)
        requirement = RequirementRecord(project_id=project.id, text=statement, status="confirmed", origin="explicit_requirement")
        session.add(requirement)
        session.flush()
        evidence = EvidenceRecord(requirement_id=requirement.id, requirement_version=requirement.version, source_id=source.id,
                                  start_offset=0, end_offset=len(statement), quote=statement)
        session.add(evidence)
        session.flush()
        question = add_question(session, project.id, "Refund policy", "When should customers receive a refund?",
                                phase="secondary", rule_id="refund_policy")
        doubt = WorkflowDoubtRecord(project_id=project.id, decision_id="refund_policy", simulation_id=run.id,
            source_revision=1, scenario_trace_id="payment_refund.refund_after_payment", dependency_fingerprint="e" * 64,
            evidence_ids=[str(evidence.id)], state="claimed", question_id=question.id)
        session.add(doubt)
        session.flush()
        question.planning_metadata = {"workflow_doubt_id": str(doubt.id)}
        project.secondary_rounds_used = project.secondary_questions_asked = 1
        project.version = 2
        return project.id, question.id, doubt.id


def test_conversation_claim_replays_and_saves_through_the_one_issued_question(monkeypatch):
    engine = _database()
    project_id, question_id, doubt_id = _issued_doubt(engine)
    monkeypatch.setenv("BRIEFREADY_CONVERSATION_ENABLED", "true")
    monkeypatch.setattr(conversation_api, "engine", lambda: engine)
    app = FastAPI()
    app.include_router(conversation_api.router)
    client = TestClient(app)
    session_id, other_session = uuid4(), uuid4()

    def present(sid, token="owner"):
        return client.post(f"/api/projects/{project_id}/conversation/{sid}/doubts/{question_id}",
                           headers={"X-Project-Token": f"Bearer {token}"}, json={"expected_project_version": 2})

    assert present(session_id, token="wrong").status_code == 404
    opened = present(session_id)
    assert opened.status_code == 200 and opened.json()["doubt_id"] == str(doubt_id)
    assert present(session_id).json() == opened.json()
    assert present(other_session).status_code == 409
    with session_scope(engine) as session:
        assert session.get(ProjectRecord, project_id).version == 2
        wrong_session = ConversationDoubtProof(session_id=other_session, doubt_id=doubt_id)
        with pytest.raises(ConflictError, match="Refresh the conversation"):
            submit_answer(session, project_id, question_id, "Refund within 14 days.", "wrong-session",
                          expected_project_version=2, conversation_doubt=wrong_session)
        proof = ConversationDoubtProof(session_id=session_id, doubt_id=doubt_id)
        answer = submit_answer(session, project_id, question_id, "Refund within 14 days.", "voice-doubt",
                               expected_project_version=2, conversation_doubt=proof)
        assert answer.answer.voice_metadata == {"conversation_doubt": proof.model_dump(mode="json"), "revision": 2}
        assert submit_answer(session, project_id, question_id, "Refund within 14 days.", "voice-doubt",
                             expected_project_version=2, conversation_doubt=proof).duplicate
        assert session.get(ProjectRecord, project_id).secondary_questions_asked == 1
        assert session.get(WorkflowDoubtRecord, doubt_id).state == "resolved"
    assert present(session_id).status_code == 409


def test_conversation_doubt_rejects_an_older_scope_and_leaves_formal_fallback_available():
    engine = _database()
    project_id, question_id, doubt_id = _issued_doubt(engine)
    session_id = uuid4()
    conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 2)
    with session_scope(engine) as session:
        record_scope_change(session, session.get(ProjectRecord, project_id), "test_material_change", decisions={"refund_policy"})

    with pytest.raises(ConflictError, match="question changed"):
        conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 3)
    with session_scope(engine) as session:
        proof = ConversationDoubtProof(session_id=session_id, doubt_id=doubt_id)
        with pytest.raises(ConflictError, match="question changed"):
            submit_answer(session, project_id, question_id, "Refund within 14 days.", "stale-conversation",
                          expected_project_version=3, conversation_doubt=proof)
        assert submit_answer(session, project_id, question_id, "Refund within 14 days.", "formal",
                             expected_project_version=3).answer.voice_metadata is None


def test_unrelated_scope_change_requires_a_fresh_presentation_without_using_another_question():
    engine = _database()
    project_id, question_id, doubt_id = _issued_doubt(engine)
    session_id = uuid4()
    conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 2)
    proof = ConversationDoubtProof(session_id=session_id, doubt_id=doubt_id)
    with session_scope(engine) as session:
        record_scope_change(session, session.get(ProjectRecord, project_id), "unrelated_change", decisions={"delivery_regions"})
    with session_scope(engine) as session:
        with pytest.raises(ConflictError, match="Refresh the conversation"):
            submit_answer(session, project_id, question_id, "Refund within 14 days.", "old-presentation",
                          expected_project_version=3, conversation_doubt=proof)
    refreshed = conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 3)
    assert refreshed.question_id == question_id and refreshed.doubt_id == doubt_id
    with session_scope(engine) as session:
        assert session.get(ProjectRecord, project_id).secondary_questions_asked == 1


def test_concurrent_postgres_conversations_share_one_presentation_claim():
    engine = _database()
    if engine.dialect.name != "postgresql":
        pytest.skip("Requires isolated PostgreSQL for row-lock verification")
    project_id, question_id, doubt_id = _issued_doubt(engine)
    start = Barrier(2)

    def claim(session_id):
        start.wait(timeout=5)
        try:
            claimed = conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 2)
            assert claimed.doubt_id == doubt_id
            return "claimed"
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, [uuid4(), uuid4()])) == ["claimed", "conflict"]
    with session_scope(engine) as session:
        assert session.get(ProjectRecord, project_id).secondary_questions_asked == 1


def test_conversation_answer_service_uses_the_locked_evidence_path(monkeypatch):
    engine = _database()
    project_id, question_id, doubt_id = _issued_doubt(engine)
    session_id = uuid4()
    conversation.present_conversation_doubt(engine, project_id, session_id, question_id, "owner", 2)

    def unexpected_enrichment(*args, **kwargs):
        pytest.fail("A revision-bound conversation answer must not create a pending model reservation")

    monkeypatch.setattr("briefready.service.needs_semantic_extraction", lambda _: True)
    monkeypatch.setattr("briefready.service.enrich_answer", unexpected_enrichment)
    service = ProjectService(engine)
    monkeypatch.setattr(service, "ensure_workflow_started", lambda _: None)
    result = service.submit_project_answer(project_id, question_id, "Refund within 14 days.", "conversation-service", "owner",
        expected_project_version=2, conversation_doubt=ConversationDoubtProof(session_id=session_id, doubt_id=doubt_id))
    with session_scope(engine) as session:
        assert session.scalar(select(EvidenceRecord.quote).where(EvidenceRecord.answer_id == result.answer.id)) == "Refund within 14 days."


def test_doubt_answer_retries_third_person_paraphrase_and_preserves_mixed_facts(monkeypatch):
    engine = _database()
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        src = add_source(
            session, project.id,
            "SpaceCraft in Hyderabad sells ready-made furniture and provides customized interior design.",
        )
        req = RequirementRecord(
            project_id=project.id,
            text="SpaceCraft sells ready-made furniture and custom interior design services.",
            status="confirmed",
            origin="explicit_requirement",
        )
        session.add(req)
        session.flush()
        session.add(EvidenceRecord(
            requirement_id=req.id, requirement_version=1, source_id=src.id,
            start_offset=0, end_offset=len(src.raw_text), quote=src.raw_text,
        ))
        q = add_question(session, project.id, "Payment methods", "Which online payment methods do you want to accept?", rule_id="payment_method")
        project.secondary_questions_asked = 1
        pid, qid, ver = project.id, q.id, project.version

    prompts: list[str] = []
    calls = 0

    class FakeProvider:
        def generate(self, prompt, schema, **kwargs):
            nonlocal calls
            calls += 1
            prompts.append(prompt)
            if calls == 1:
                return conversation.ConversationReply(
                    internal_topic="User wants payment options compared.",
                    reply="The client's question is asking which payment methods are more popular in today's market.",
                    candidates=[conversation.CandidateDraft(
                        quote="Customers can browse furniture", statement="Fake", kind="new",
                    )],
                )
            return conversation.ConversationReply(
                internal_topic="Compare UPI, cards, and net banking for SpaceCraft.",
                reply=(
                    "For ready-made furniture, UPI handles fast everyday payments while cards suit larger purchases. "
                    "Net banking is practical for high-value interior design milestones, so supporting all three gives customers flexibility."
                ),
                candidates=[conversation.CandidateDraft(
                    quote="We want milestone payments",
                    statement="Use milestone payments.",
                    kind="new",
                    decision_id="payment_method",
                )],
            )

    monkeypatch.setattr(conversation, "_conversation_provider", lambda: FakeProvider())
    res = conversation.submit_conversation(
        engine, pid, uuid4(), "owner",
        conversation.TurnInput(
            client_turn_id=uuid4(),
            expected_project_version=ver,
            reviewed_text="We want milestone payments. Can you tell that which is more preferable in today's market, UPI, courts and banking?",
            question_id=qid,
            explain_current_question=True,
        ),
    )
    assert calls == 2
    assert "business_overview" in prompts[0]
    assert "NEVER refer to the user in the third person" in prompts[0]
    assert "The client's question" not in res.turn.reply
    assert "UPI" in res.turn.reply and "Net banking" in res.turn.reply
    # Mixed confirmed clause is offered for drafting while question stays open and budgets stay untouched.
    assert [c["quote"] for c in res.turn.candidates] == ["We want milestone payments"]
    with session_scope(engine) as session:
        assert session.get(QuestionRecord, qid).state == "open"
        assert session.get(ProjectRecord, pid).secondary_questions_asked == 1


def test_main_intent_allows_freelancer_followup_questions(monkeypatch):
    from briefready import conversation_intent
    engine = _database()
    project_id, question_id, _ = _issued_doubt(engine)
    monkeypatch.setattr(DecisionsClassifier, "from_env", classmethod(lambda cls, **kw: None))
    result = conversation_intent.classify_main_voice(
        engine, project_id, "owner",
        conversation_intent.MainVoiceInput(
            question_id=question_id,
            expected_project_version=2,
            transcript="What does refund window mean?",
        ),
    )
    assert result.kind == "unavailable" and result.project_version == 2

