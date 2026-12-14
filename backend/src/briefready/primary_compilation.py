"""Compile the persisted conversation through the authoritative evidence pipeline."""

from uuid import UUID
from hashlib import sha256
import os

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from briefready.db import session_scope
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.errors import ModelConfigurationError, ModelOutputError, ModelUnavailableError
from briefready.extraction import ExtractionProposal, ExtractionResult, FactAttributes, ProposedStatus, extract_requirements
from briefready.models import AnswerRecord, DecisionRecord, EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, SourceRecord
from briefready.primary_nlu import primary_provider
from briefready.primary_catalog import load_slots
from briefready.question_service import explain_primary_questions
from briefready.repository import ConflictError, get_project
from briefready.scope_events import record_scope_change
from briefready.workflow_metrics import logger, measure_stage
from briefready.prompt_data import data_json


def primary_messages(session: Session, project_id: UUID) -> list[dict]:
    sources = session.scalars(select(SourceRecord).where(SourceRecord.project_id == project_id,
        SourceRecord.kind == "original").order_by(SourceRecord.created_at, SourceRecord.id))
    answers = session.execute(select(AnswerRecord, QuestionRecord).join(
        QuestionRecord, QuestionRecord.id == AnswerRecord.question_id).where(
        AnswerRecord.project_id == project_id, QuestionRecord.project_id == project_id,
        QuestionRecord.phase == "primary").order_by(AnswerRecord.created_at, AnswerRecord.id))
    messages = [{"id": str(source.id), "type": "source", "text": source.raw_text} for source in sources] + [
        {"id": str(answer.id), "type": "answer", "text": answer.raw_text, "question": question.prompt}
        for answer, question in answers
    ]
    from briefready.review_doubt import review_doubt_marks

    supplemental = list(session.scalars(select(SourceRecord).where(
        SourceRecord.project_id == project_id, SourceRecord.kind == "review_doubt")
        .order_by(SourceRecord.created_at, SourceRecord.id)))
    if supplemental:
        dialogue = session.scalar(select(ProjectRecord.primary_dialogue).where(ProjectRecord.id == project_id)) or {}
        prompts = {mark.get("answer_id"): mark.get("prompt") for mark in review_doubt_marks(dialogue)}
        messages.extend({"id": str(source.id), "type": "source", "text": source.raw_text,
                         "question": prompts.get(str(source.id))} for source in supplemental)
    return messages


def persist_compilation(session: Session, project: ProjectRecord, messages: list[dict],
                        result: ExtractionResult | None, *, stopping: str, failures: list[str],
                        attempts: int, uncovered_objectives: list[dict] | None = None) -> None:
    inventory = [message["id"] for message in messages]
    status = "complete" if result is not None else "failed"
    state = dict(project.primary_dialogue)
    if result is not None:
        state.pop("compilation_proposal", None)
    project.primary_dialogue = {**state, "compilation": {"status": status, "message_ids": inventory,
        "reviewed_message_ids": result.reviewed_message_ids if result else [], "failures": failures,
        "attempts": attempts, "stop_reason": stopping,
        **({"uncovered_objectives": uncovered_objectives} if uncovered_objectives else {}),
        "capability_review_complete": bool(result and result.capability_review_complete)}}
    project.status = "primary_compiled" if result else "primary_incomplete"
    if result is None:
        gap = RequirementRecord(project_id=project.id, status="missing", origin="candidate_gap",
            text="Review the original request and clarification answers because conversation review did not finish.")
        session.add(gap)
        record_scope_change(session, project, "primary_compilation_incomplete", [gap])
        return
    project.draft_objective, project.draft_domain = result.objective, result.domain
    boundaries = []
    offset = 0
    for message in messages:
        end = offset + len(message["text"])
        boundaries.append((offset, end, message))
        offset = end + 1
    affected: set[str] = set()
    seen = {}
    extracted = []
    for item in result.items:
        span = item.evidence
        anchor = next(((start, message) for start, end, message in boundaries
                       if span and start <= span.start < span.end <= end), None)
        if span and (anchor is None or anchor[1]["text"][span.start-anchor[0]:span.end-anchor[0]] != span.quote):
            raise ModelOutputError("Compiled evidence is outside its source message")
        if item.status == ProposedStatus.CONFIRMED and (anchor is None or not item.support_note):
            raise ModelOutputError("Compiled confirmed fact lacks reviewed evidence")
        extracted.append((item, anchor))
    positions = {message_id: index for index, message_id in enumerate(inventory)}
    corrections = {}
    for item, anchor in extracted:
        if (anchor and item.correction and item.fact_key and item.status == ProposedStatus.CONFIRMED
                and not item.conditional and not item.remaining_aspects):
            index = positions[anchor[1]["id"]]
            corrections[item.fact_key] = max(corrections.get(item.fact_key, -1), index)
    for item, anchor in extracted:
        span = item.evidence
        superseded = bool(anchor and item.fact_key in corrections
                          and positions[anchor[1]["id"]] < corrections[item.fact_key])
        key = (" ".join(item.text.casefold().split()), item.status, superseded, item.conditional,
               tuple(item.remaining_aspects))
        if not item.text.strip():
            continue
        links = {} if superseded else {rule: "resolved" if rule in item.resolved_decision_ids else
            "conditional" if item.conditional else "partial" if item.remaining_aspects else "uncertain"
            for rule in item.decision_ids}
        affected.update(links)
        affected.update(proof.decision_id for proof in item.reviewed_aspects)
        row = seen.get(key)
        if row is None:
            row = RequirementRecord(project_id=project.id, text=item.text,
                status="unclear" if superseded else item.status.value,
                origin="candidate_gap" if item.status == ProposedStatus.MISSING else "explicit_requirement",
                support_note=item.support_note, decision_coverage={**item.model_dump(include=set(FactAttributes.model_fields)),
                    "requirement_version": 1, "links": links, "superseded": superseded,
                    "capability_reviewed": result.capability_review_complete,
                    "atomic_answer": bool(anchor and anchor[1]["type"] == "answer")})
            session.add(row)
            session.flush()
            seen[key] = row
        else:
            prior = row.decision_coverage
            proofs = {(proof["decision_id"], proof["aspect_id"]): proof for proof in prior["reviewed_aspects"]}
            proofs.update({(proof.decision_id, proof.aspect_id): proof.model_dump() for proof in item.reviewed_aspects})
            merged = {**prior["links"], **links}
            merged.update({rule: "resolved" for rule, state in prior["links"].items() if state == "resolved"})
            row.decision_coverage = {**prior, "links": merged, "reviewed_aspects": list(proofs.values())}
            row.decision_coverage = {**row.decision_coverage, "reviewed_capabilities": list(dict.fromkeys([
                *prior.get("reviewed_capabilities", []), *item.reviewed_capabilities]))}
        if anchor and span:
            start, message = anchor
            source_id = UUID(message["id"])
            session.add(EvidenceRecord(requirement_id=row.id, requirement_version=1,
                source_id=source_id if message["type"] == "source" else None,
                answer_id=source_id if message["type"] == "answer" else None,
                start_offset=span.start - start, end_offset=span.end - start, quote=span.quote))
    refresh_recorded_decisions(session, project.id, affected)
    record_scope_change(session, project, "primary_compilation", seen.values(),
                        origin_ids=(UUID(message_id) for message_id in inventory))
    from briefready.incremental_quality import run_incremental_quality

    run_incremental_quality(session, project.id, checkpoint="after_primary_compilation")


def _uncovered_objective_updates(result: ExtractionResult, messages: list[dict], updates: dict) -> list[dict]:
    witnesses = [item.evidence for item in result.items if item.kind == "objective"
                 and item.status == ProposedStatus.CONFIRMED and item.evidence is not None]
    offset = 0
    missing = []
    for message in messages:
        for update in updates.get(message["id"], []):
            quote = update.get("evidence") or ""
            if (update.get("slot_id") != "business_objective" or update.get("operation") not in {"set", "merge"}
                    or update.get("status") not in {"filled", "partial"} or not quote):
                continue
            start = message["text"].find(quote)
            if start < 0:
                continue
            start += offset
            end = start + len(quote)
            if not any(span.start < end and span.end > start for span in witnesses):
                missing.append({"message_id": message["id"], "quote": quote})
        offset += len(message["text"]) + 1
    return missing


def compile_primary(engine: Engine, project_id: UUID, version: int) -> None:
    with session_scope(engine) as session:
        project = get_project(session, project_id)
        if project.version != version:
            raise ConflictError("Project changed before conversation review")
        state = project.primary_dialogue
        if state is None or state.get("compilation"):
            return
        plan = explain_primary_questions(session, project_id, expected_project_version=version, mode="initial")
        if plan.stop_reason in {None, "open_question_group", "intake_pending"}:
            raise ConflictError("Primary clarification is still in progress")
        messages = primary_messages(session, project_id)
        registry = load_slots().by_id
        questions = session.execute(select(QuestionRecord, DecisionRecord).join(
            DecisionRecord, DecisionRecord.id == QuestionRecord.decision_id).where(
            QuestionRecord.project_id == project_id, QuestionRecord.phase == "primary"))
        asked_definitions = [{"id": decision.rule_id, "decision": question.prompt,
            "resolved_only_when": "All targeted business aspects are sufficiently answered: " + "; ".join(
                registry[slot].resolution for slot in question.planning_metadata["targets"])}
            for question, decision in questions if "adaptive_question" in question.planning_metadata]
    raw = "\n".join(message["text"] for message in messages)
    hints = {"slots": {key: {"value": value.get("value"), "status": value["status"],
                             "remaining": value.get("remaining")} for key, value in state["slots"].items()},
             "capabilities": {key: value["status"] for key, value in state["capabilities"].items()},
             "accepted_updates": {mid: info.get("updates", []) for mid, info in state["messages"].items()},
             "additional_facts": {mid: info.get("additional_facts", []) for mid, info in state["messages"].items()},
             "ambiguities": {mid: info.get("ambiguities", []) for mid, info in state["messages"].items()}}
    route = [os.getenv(key) for key in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_REASONING_DEPLOYMENT",
                                      "AZURE_OPENAI_LIGHT_DEPLOYMENT")]
    fingerprint = sha256(data_json(["primary-compilation-azure-v1", route, version, messages, hints,
                                    asked_definitions]).encode()).hexdigest()
    stored = state.get("compilation_proposal") or {}
    proposal = ExtractionProposal.model_validate(stored["result"]) if stored.get("fingerprint") == fingerprint else None

    def save_proposal(result: ExtractionProposal) -> None:
        nonlocal proposal
        with session_scope(engine) as session:
            project = _current_inputs(session, project_id, version, messages)
            project.primary_dialogue = {**project.primary_dialogue, "compilation_proposal": {
                "fingerprint": fingerprint, "result": result.model_dump(mode="json"),
            }}
        proposal = result
    failures = []
    partial = None
    for attempt in (1, 2):
        try:
            with measure_stage("compile_conversation", project_id):
                result = extract_requirements(raw, primary_provider(compilation=True), project_id=project_id,
                                              conversation=messages, dialogue=hints, project_decisions=asked_definitions,
                                              saved_proposal=proposal, save_proposal=save_proposal)
            if not result.items:
                raise ModelOutputError("Compilation produced no requirements or decisions")
            uncovered = _uncovered_objective_updates(result, messages, hints["accepted_updates"])
            if uncovered and attempt == 1:
                partial = (result, uncovered)
                hints["objective_evidence_to_review"] = uncovered
                failures.append("UncoveredObjectiveEvidence")
                continue
            _finish_compilation(engine, project_id, version, messages, result, stopping=plan.stop_reason,
                                failures=failures, attempts=attempt, uncovered_objectives=uncovered)
            logger.info("primary_compilation project_id=%s status=complete questions=%d stop_reason=%s messages=%d facts=%d recovered=%d",
                        project_id, plan.questions_asked, plan.stop_reason, len(messages), len(result.items),
                        sum(item.support_note == "Recovered by independent source review" for item in result.items))
            return
        except (ValueError, ModelOutputError, ModelUnavailableError) as exc:
            failures.append(type(exc).__name__)
            if (isinstance(exc, ModelConfigurationError) or isinstance(exc, ModelUnavailableError) and not exc.retryable
                    or isinstance(exc, ModelOutputError) and not exc.retryable):
                break
    result, uncovered = partial or (None, None)
    _finish_compilation(engine, project_id, version, messages, result, stopping=plan.stop_reason, failures=failures,
                        attempts=attempt, uncovered_objectives=uncovered)
    if partial is not None:
        logger.info("primary_compilation project_id=%s status=partial objectives_pending=%d attempts=%d reasons=%s",
                    project_id, len(uncovered), attempt, failures)
        return
    logger.info("primary_compilation project_id=%s status=failed questions=%d stop_reason=%s messages=%d reasons=%s",
                project_id, plan.questions_asked, plan.stop_reason, len(messages), failures)


def _finish_compilation(engine: Engine, project_id: UUID, version: int, messages: list[dict],
                        result: ExtractionResult | None, *, stopping: str, failures: list[str],
                        attempts: int, uncovered_objectives: list[dict] | None) -> None:
    from time import sleep

    from briefready.review_doubt import reply_active, retire_review_prompt

    while True:
        with session_scope(engine) as session:
            project = _current_inputs(session, project_id, version, messages)
            if not reply_active(project.primary_dialogue or {}, version):
                retire_review_prompt(session, project, version)
                persist_compilation(session, project, messages, result, stopping=stopping, failures=failures,
                                    attempts=attempts, uncovered_objectives=uncovered_objectives)
                return
        sleep(0.5)


def _current_inputs(session: Session, project_id: UUID, version: int, messages: list[dict]) -> ProjectRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    from briefready.workflow_execution import assert_stage_lease

    assert_stage_lease(session, project_id)
    if project is None or project.version != version or primary_messages(session, project_id) != messages:
        raise ConflictError("Project changed while reviewing the persisted conversation")
    return project
