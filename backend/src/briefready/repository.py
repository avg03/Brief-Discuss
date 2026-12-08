"""Transactional business-data operations. Callers own the Session transaction."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import derive_capabilities
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.answer_facts import AnswerFact, extract_answer_facts
from briefready.answer_reconciliation import reconcile_answer
from briefready.models import (
    AnswerRecord,
    DecisionRecord,
    EvidenceRecord,
    ProjectRecord,
    QuestionRecord,
    RequirementRecord,
    SourceRecord,
)
from briefready.question_forms import QuestionFormSchema, validate_answer


class NotFoundError(Exception):
    """The requested project-owned record does not exist."""


class ConflictError(Exception):
    """A write conflicts with an existing answer or project version."""


@dataclass(frozen=True)
class SubmittedAnswer:
    answer: AnswerRecord
    duplicate: bool


def _uncertain_answer(value: str) -> bool:
    normalized = " ".join(value.casefold().strip().split())
    return normalized.rstrip(".!?") in {
        "not sure", "unsure", "i don't know", "don't know", "tbd", "to be confirmed",
        "another way", "we need to decide together",
    } or normalized.startswith((
        "maybe ", "probably ", "i think ", "not sure ", "i'm not sure ",
    ))


def _ordering_conflict(session: Session, project_id: UUID, topic: str, answer: str) -> bool:
    existing = list(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id)))
    prior = derive_capabilities(existing)
    candidate = RequirementRecord(text=f"{topic}: {answer}", status="confirmed")
    proposed = derive_capabilities([candidate])
    return ("whatsapp_only" in prior and "checkout" in proposed) or (
        "checkout" in prior and "whatsapp_only" in proposed
    )


def create_project(session: Session, owner_token_hash: str) -> ProjectRecord:
    project = ProjectRecord(status="draft", version=1, owner_token_hash=owner_token_hash)
    session.add(project)
    session.flush()
    return project


def get_project(session: Session, project_id: UUID) -> ProjectRecord:
    project = session.get(ProjectRecord, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    return project


def add_source(session: Session, project_id: UUID, raw_text: str, *, kind: str = "original") -> SourceRecord:
    if not raw_text.strip():
        raise ValueError("Source text cannot be empty")
    get_project(session, project_id)
    source = SourceRecord(project_id=project_id, raw_text=raw_text, kind=kind)
    session.add(source)
    session.flush()
    return source


def add_question(
    session: Session,
    project_id: UUID,
    topic: str,
    prompt: str,
    *,
    owner: str = "client",
    phase: str = "primary",
    rule_id: str | None = None,
    form: QuestionFormSchema | None = None,
) -> QuestionRecord:
    get_project(session, project_id)
    if not topic.strip() or not prompt.strip():
        raise ValueError("Topic and prompt cannot be empty")
    decision = DecisionRecord(project_id=project_id, topic=topic, owner=owner, state="open", version=1, rule_id=rule_id)
    session.add(decision)
    session.flush()
    question = QuestionRecord(
        project_id=project_id,
        decision_id=decision.id,
        prompt=prompt,
        form_schema=(form or QuestionFormSchema()).model_dump(mode="json"),
        phase=phase,
        state="open",
    )
    session.add(question)
    session.flush()
    return question


def submit_answer(
    session: Session,
    project_id: UUID,
    question_id: UUID,
    raw_text: str,
    idempotency_key: str,
    *,
    expected_project_version: int,
    reviewed_facts: list[AnswerFact] | None = None,
    reserve_only: bool = False,
) -> SubmittedAnswer:
    """Persist an answer once; a committed retry returns the original row."""
    if not raw_text.strip() or not idempotency_key.strip():
        raise ValueError("Answer and idempotency key cannot be empty")
    if len(idempotency_key) > 128:
        raise ValueError("Idempotency key is too long")

    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")

    existing = session.scalar(
        select(AnswerRecord).where(
            AnswerRecord.project_id == project_id,
            AnswerRecord.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        if existing.question_id != question_id or existing.raw_text != raw_text:
            raise ConflictError("Idempotency key was used for a different answer")
        pending = session.get(QuestionRecord, question_id)
        if reserve_only or pending is None or pending.state != "open":
            return SubmittedAnswer(existing, duplicate=True)

    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before answering")
    question = session.scalar(
        select(QuestionRecord).where(
            QuestionRecord.id == question_id,
            QuestionRecord.project_id == project_id,
        )
    )
    if question is None:
        raise NotFoundError("Question not found in project")
    if question.state != "open":
        raise ConflictError("Question has already been resolved")
    form = QuestionFormSchema.model_validate(question.form_schema)
    validate_answer(form, raw_text)
    previous = session.scalar(select(AnswerRecord).where(AnswerRecord.question_id == question_id))
    if previous is not None and existing is None:
        raise ConflictError("Question already has an answer")
    decision = session.scalar(
        select(DecisionRecord).where(
            DecisionRecord.id == question.decision_id,
            DecisionRecord.project_id == project_id,
        )
    )
    if decision is None:
        raise NotFoundError("Question decision not found in project")

    answer = existing or AnswerRecord(
        project_id=project_id,
        question_id=question_id,
        raw_text=raw_text,
        idempotency_key=idempotency_key,
    )
    session.add(answer)
    session.flush()
    if reserve_only:
        return SubmittedAnswer(answer, duplicate=False)
    conflict = _ordering_conflict(session, project_id, decision.topic, raw_text)
    uncertain = _uncertain_answer(raw_text) or conflict
    facts = (reviewed_facts if reviewed_facts is not None else extract_answer_facts(raw_text)) \
        if form.kind == "long_text" and not conflict and (not uncertain or reviewed_facts is not None) else []
    explicit_coverage = (question.planning_metadata or {}).get("require_explicit_coverage", False)
    atomic = bool(facts) and (explicit_coverage or len(facts) > 1
                             or any(fact.key or fact.uncertain or fact.decisions or fact.literal_only for fact in facts))
    if atomic:
        uncertain = not reconcile_answer(session, answer, facts, decision, require_explicit=explicit_coverage)
    question.state = "deferred" if uncertain else "answered"
    decision.state = "deferred" if uncertain else "answered"
    decision.answer = raw_text
    decision.version += 1
    if atomic:
        project.version += 1
        reviewed_ids = {proof.decision_id for fact in facts for proof in fact.attributes.reviewed_aspects}
        refresh_recorded_decisions(session, project_id, reviewed_ids)
        session.flush()
        return SubmittedAnswer(answer, duplicate=False)
    requirement = RequirementRecord(
        project_id=project_id,
        text=f"{decision.topic}: {raw_text.strip()}",
        status="unclear" if uncertain else "confirmed",
        origin="explicit_requirement",
        support_note=(
            "Potential conflict with earlier ordering scope; client review required" if conflict
            else "Client expressed uncertainty" if uncertain else "Direct client answer"
        ),
        version=1,
        decision_coverage={"requirement_version": 1, "links": {
            decision.rule_id: "uncertain" if uncertain else "resolved"}} if decision.rule_id else {},
    )
    session.add(requirement)
    session.flush()
    session.add(EvidenceRecord(
        requirement_id=requirement.id,
        requirement_version=1,
        answer_id=answer.id,
        start_offset=0,
        end_offset=len(raw_text),
        quote=raw_text,
    ))
    project.version += 1
    session.flush()
    return SubmittedAnswer(answer, duplicate=False)

