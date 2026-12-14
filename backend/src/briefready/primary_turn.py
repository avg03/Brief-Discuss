"""Persist the raw turn before semantic interpretation or checkpoint changes."""

import os
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from briefready.config import load_settings
from briefready.contracts import ConversationDoubtProof, SpokenAnswer
from briefready.db import session_scope
from briefready.errors import AnswerInterpretationPending, ModelOutputError, ModelUnavailableError
from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord, SourceRecord
from briefready.primary_fast_path import interpret_structured
from briefready.primary_nlu import DialogueDelta, interpret_primary
from briefready.primary_state import apply_delta
from briefready.question_forms import QuestionFormSchema
from briefready.repository import ConflictError, SubmittedAnswer, submit_answer
from briefready.security import require_project_owner
from briefready.workflow_metrics import logger, measure_stage


def new_primary_strategy() -> str | None:
    load_settings()
    strategy = os.getenv("PRIMARY_ENGINE", "baseline").strip().lower()
    return strategy if strategy in {"adaptive", "fixed"} else None


def initialize_intake(session: Session, project: ProjectRecord, source: SourceRecord,
                      delta: DialogueDelta, expected_version: int) -> int:
    if project.version != expected_version or project.primary_dialogue.get("messages"):
        raise ConflictError("Project changed before intake could be saved")
    project.primary_dialogue = apply_delta(project.primary_dialogue, delta, str(source.id), source.raw_text, method="nlu")
    project.status = "clarifying_primary"
    project.version += 1
    session.flush()
    from briefready.incremental_quality import run_incremental_quality

    run_incremental_quality(session, project.id, checkpoint="after_intake_extraction")
    return project.version


def save_primary_turn(engine: Engine, project_id: UUID, question_id: UUID, raw: str, key: str,
                      token: str, version: int, *, voice: SpokenAnswer | None = None,
                      conversation_doubt: ConversationDoubtProof | None = None) -> SubmittedAnswer | None:
    with session_scope(engine) as session:
        project = require_project_owner(session, project_id, token)
        if project.primary_dialogue is None:
            return None
        question = session.get(QuestionRecord, question_id)
        if question is None or question.project_id != project_id or "adaptive_question" not in question.planning_metadata:
            return None
        result = submit_answer(session, project_id, question_id, raw, key,
                               expected_project_version=version, reserve_only=True, voice=voice, conversation_doubt=conversation_doubt)
        answer_id = str(result.answer.id)
        if answer_id in project.primary_dialogue["messages"] or question.state != "open":
            return SubmittedAnswer(result.answer, duplicate=True)
        state = project.primary_dialogue
        targets = question.planning_metadata["targets"]
        form = QuestionFormSchema.model_validate(question.form_schema)
        prompt = question.prompt
        original = session.scalar(select(SourceRecord.raw_text).where(SourceRecord.project_id == project_id,
                                  SourceRecord.kind == "original").order_by(SourceRecord.created_at).limit(1))

    delta = interpret_structured(raw, targets, form)
    method = "fast_path" if delta is not None else "nlu"
    if delta is None:
        try:
            with measure_stage("primary_nlu", project_id):
                relevant = {slot: {key: value for key, value in data.items() if key in {"value", "status"}}
                            for slot, data in state["slots"].items()}
                context = {"slots": relevant, "domains": sorted((state.get("domains") or {}).keys()),
                           "capabilities": {cap: data["status"] for cap, data in state["capabilities"].items()}}
                delta = interpret_primary(raw, project_id=project_id, question=prompt,
                                          original=(original or "")[:2500], current=context, targeted=targets)
        except (ValueError, ModelOutputError, ModelUnavailableError) as exc:
            logger.info("primary_nlu_failed project_id=%s category=%s", project_id, type(exc).__name__)

    with session_scope(engine) as session:
        project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
        question = session.get(QuestionRecord, question_id)
        if answer_id in project.primary_dialogue["messages"]:
            return SubmittedAnswer(result.answer, duplicate=True)
        if project.version != version or question.state != "open":
            raise ConflictError("Project changed after the raw answer was saved")
        if delta is None:
            raise AnswerInterpretationPending
        state = apply_delta(project.primary_dialogue, delta, answer_id, raw, method=method)
        project.primary_dialogue = state
        question.state = "answered"
        decision = session.get(DecisionRecord, question.decision_id)
        decision.state = "deferred"
        decision.answer = raw
        decision.version += 1
        project.version += 1
        message = state["messages"][answer_id]
        logger.info("primary_turn project_id=%s method=%s outcome=%s updates=%d additional_facts=%d rejected=%d",
                    project_id, method, message["outcome"], len(message.get("updates", [])),
                    len(message.get("additional_facts", [])), message.get("rejected", 0))
        from briefready.question_service import plan_primary_questions
        from briefready.incremental_quality import run_incremental_quality

        run_incremental_quality(session, project_id, checkpoint="after_primary_answer")
        plan_primary_questions(session, project_id, expected_project_version=project.version, mode="initial")
        return SubmittedAnswer(result.answer, duplicate=False)
