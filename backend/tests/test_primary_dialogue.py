import json

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, select

from briefready.brief_store import brief_validation_status, project_brief_context
from briefready.db import Base, session_scope
from briefready.errors import AnswerInterpretationPending, ModelUnavailableError
from briefready.extraction import ExtractedItem, ExtractionProposal, ExtractionResult, SupportReview, TextEvidence
from briefready.models import AnswerRecord, BriefVersionRecord, EvidenceRecord, ProjectRecord, QuestionRecord
from briefready.primary_nlu import DialogueDelta
from briefready.primary_compilation import _uncovered_objective_updates
from briefready.primary_selection import rank_questions, simulation_ready
from briefready.primary_state import apply_delta, empty_dialogue
from briefready.primary_turn import initialize_intake
from briefready.question_service import plan_primary_questions
from briefready.service import ProjectService
from briefready.workflow import build_workflow
from briefready.workflow_advance import advance_project_workflow
from briefready.workflow_status import workflow_status
from briefready.models import SourceRecord


def test_multi_intent_evidence_merging_and_correction():
    raw = "Haan online payment chahiye, cash bhi reception pe lete hain, trainers ko payment details nahi dikhni chahiye aur students ko 15% discount denge."
    delta = DialogueDelta.model_validate({"intents": ["provide_information", "define_constraint"],
        "slot_updates": [
            {"slot_id": "payment_preferences", "operation": "merge", "value": ["Online", "At reception"],
             "evidence": "Haan online payment chahiye, cash bhi reception pe lete hain"},
            {"slot_id": "user_roles_permissions", "value": ["Trainers cannot see payments"],
             "evidence": "trainers ko payment details nahi dikhni chahiye"},
        ], "additional_facts": [{"text": "Students receive a 15% discount", "evidence": "students ko 15% discount denge"},
                                 {"text": "Lifetime discount of 50%", "evidence": "students ko 15% discount denge"}]})
    state = apply_delta(empty_dialogue(), delta, "first", raw, method="nlu")
    assert len(state["slots"]["payment_preferences"]["value"]) == 2
    assert state["slots"]["user_roles_permissions"]["value"] == ["Trainers cannot see payments"]
    assert state["messages"]["first"]["rejected"] == 1
    assert len(state["messages"]["first"]["additional_facts"]) == 1
    conditional = "Cash on Delivery would be nice if possible."
    delta = DialogueDelta.model_validate({"slot_updates": [{"slot_id": "order_fulfilment", "value": ["Cash on Delivery"],
                                                             "status": "conditional", "evidence": conditional}]})
    state = apply_delta(state, delta, "second", conditional, method="nlu")
    assert state["slots"]["order_fulfilment"]["status"] == "conditional"
    correction = "Actually, accept cash only."
    delta = DialogueDelta.model_validate({"intents": ["correct_previous_information"], "slot_updates": [
        {"slot_id": "payment_preferences", "operation": "correct", "value": ["Cash only"], "evidence": correction}]})
    state = apply_delta(state, delta, "third", correction, method="nlu")
    payment = state["slots"]["payment_preferences"]
    assert payment["value"] == ["Cash only"] and payment["history"][0]["evidence"][0]["message_id"] == "first"


def test_selector_suppresses_covered_and_prefers_focused():
    state = empty_dialogue()
    for slot in ("target_audience", "business_objective", "primary_visitor_action", "core_functionality"):
        state["slots"][slot] = {"status": "filled"}
    state["slots"]["customer_journey"] = {"status": "partial", "remaining": ["Final handoff"]}
    state["domains"]["services"] = {}
    first, rows, _ = rank_questions(state, [])
    assert not simulation_ready(state)
    assert rank_questions(state, [])[0] == first
    outcomes = {row.rule_id.removeprefix("primary_slot:"): row for row in rows}
    assert outcomes["audience"].eligibility == "covered_or_deferred"
    assert outcomes["journey_handoff"].score > outcomes["visitor_journey"].score
    state["slots"]["customer_journey"] = {"status": "filled"}
    assert simulation_ready(state)


class CompilerFixture:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = 0
        self.messages = []
        self.schemas = []

    def generate(self, prompt, schema, **kwargs):
        self.calls += 1
        self.schemas.append(schema)
        if self.fail is True or (self.fail == "review_once" and schema is SupportReview and self.calls == 2):
            raise ModelUnavailableError("fixture timeout")
        if schema is ExtractionProposal:
            data = prompt.split("<client_request_json>\n", 1)[1].split("\n</client_request_json>", 1)[0]
            self.messages = json.loads(data)["messages"]
            source = self.messages[0]
            return schema.model_validate({"items": [{"text": source["text"], "status": "confirmed",
                "quote": source["text"], "message_id": source["id"]}]})
        assert schema is SupportReview
        answer = self.messages[1]
        return schema.model_validate({"reviewed_message_ids": [message["id"] for message in self.messages],
            "verdicts": [{"item_index": 0, "outcome": "supported", "reason": "Stated in intake"}],
            "additions": [{"text": answer["text"], "status": "confirmed", "quote": answer["text"],
                           "message_id": answer["id"], "kind": "policy"}]})


@pytest.mark.parametrize("fail", [False, True, "review_once"])
def test_raw_answer_survives_nlu_failure_and_compilation_is_explicit(monkeypatch, fail):
    monkeypatch.setenv("PRIMARY_ENGINE", "adaptive")
    monkeypatch.setenv("PRIMARY_QUESTION_CAP", "1")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_NOVEL_WORKFLOW_ENABLED", "false")
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    saver = InMemorySaver()
    service = ProjectService(db, build_workflow(saver))
    owner = service.create_user_project("Customers need to book appointments.")
    compiler = CompilerFixture(fail=fail)

    def unavailable(**kwargs):
        raise ModelUnavailableError("fixture timeout")

    monkeypatch.setattr("briefready.primary_nlu.primary_provider", unavailable)
    monkeypatch.setattr("briefready.primary_compilation.primary_provider", lambda **kwargs: compiler)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", unavailable)
    with session_scope(db) as session:
        project = session.get(ProjectRecord, owner.project_id)
        version = initialize_intake(session, project, session.get(SourceRecord, owner.source_id), DialogueDelta(), owner.version)
        question, = plan_primary_questions(session, project.id, expected_project_version=version, mode="initial")
        question_id, version = question.id, project.version
    service.ensure_workflow_started(owner.project_id)
    raw = "Students receive a 15% discount during January."
    with pytest.raises(AnswerInterpretationPending):
        service.submit_project_answer(owner.project_id, question_id, raw, "test", owner.owner_token,
                                      expected_project_version=version)
    with session_scope(db) as session:
        reserved = session.scalar(select(AnswerRecord).where(AnswerRecord.question_id == question_id))
        assert reserved.raw_text == raw and reserved.idempotency_key == "test"
        assert session.get(QuestionRecord, question_id).state == "open"
        assert session.get(ProjectRecord, owner.project_id).version == version
        assert session.scalar(select(EvidenceRecord).where(EvidenceRecord.answer_id == reserved.id)) is None
        reserved_id = reserved.id
    monkeypatch.setattr("briefready.primary_turn.interpret_primary", lambda *args, **kwargs:
                        DialogueDelta(additional_facts=[{"text": raw, "evidence": raw}]))
    resumed_service = ProjectService(db, build_workflow(InMemorySaver()))
    answered = resumed_service.submit_project_answer(owner.project_id, question_id, raw, "test", owner.owner_token,
                                                    expected_project_version=version)
    assert answered.answer.id == reserved_id
    assert resumed_service.submit_project_answer(owner.project_id, question_id, raw, "test", owner.owner_token,
            expected_project_version=version).duplicate
    with session_scope(db) as session:
        assert session.get(AnswerRecord, answered.answer.id).raw_text == raw
        assert session.get(ProjectRecord, owner.project_id).primary_dialogue["messages"][str(answered.answer.id)]["outcome"] == "accepted"
        status = workflow_status(session, owner.project_id)
        assert status.next_action == "compile_primary"
    status = advance_project_workflow(db, owner.project_id, status.project_version,
                                      ensure_questions=resumed_service.ensure_workflow_started)
    with session_scope(db) as session:
        compilation = session.get(ProjectRecord, owner.project_id).primary_dialogue["compilation"]
        assert compilation["message_ids"] == [str(owner.source_id), str(answered.answer.id)]
        assert compiler.calls == (3 if fail == "review_once" else 2)
        if fail == "review_once":
            assert compiler.schemas == [ExtractionProposal, SupportReview, SupportReview]
        if fail is True:
            assert compilation["status"] == "failed" and compilation["attempts"] == 2
            brief = session.scalar(select(BriefVersionRecord))
            assert brief.incomplete and brief_validation_status(session, brief) == "unvalidated_draft"
        else:
            assert compilation["status"] == "complete" and len(compilation["reviewed_message_ids"]) == 2
            evidence = session.scalar(select(EvidenceRecord).where(EvidenceRecord.answer_id == answered.answer.id))
            assert evidence.quote == raw and evidence.start_offset == 0
            assert any(item["text"] == raw for item in project_brief_context(session, owner.project_id).facts.values())
    assert status.next_action in {"answer_secondary", "review_brief", "review_recommendations"}


def test_objective_summary_does_not_satisfy_material_witness_check():
    quote = "Increase service bookings by 30%."
    messages = [{"id": "answer", "text": quote}]
    updates = {"answer": [{"slot_id": "business_objective", "operation": "merge",
                          "status": "filled", "evidence": quote}]}
    result = ExtractionResult(objective=quote, domain=None, items=[])
    assert _uncovered_objective_updates(result, messages, updates) == [{"message_id": "answer", "quote": quote}]
    result.items.append(ExtractedItem(text=quote, kind="objective", status="confirmed",
                                     evidence=TextEvidence(start=0, end=len(quote), quote=quote)))
    assert _uncovered_objective_updates(result, messages, updates) == []
