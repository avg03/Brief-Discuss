"""B1 project workflow coordinator. Public authorization stays at the API boundary."""

from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from briefready.contracts import ConversationDoubtProof, SpokenAnswer
from briefready.db import session_scope
from briefready.answer_extraction import enrich_answer, needs_semantic_extraction
from briefready.answer_facts import extract_answer_facts
from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord
from briefready.public_trial import TrialSettings, admit_trial_project
from briefready.simulation_store import current_findings
from briefready.repository import (
    NotFoundError,
    SubmittedAnswer,
    add_question,
    add_source,
    create_project,
    get_project,
    submit_answer,
)
from briefready.security import issue_owner_token, require_project_owner
from briefready.primary_state import empty_dialogue
from briefready.primary_turn import new_primary_strategy, save_primary_turn
from briefready.workflow_metrics import logger


class Graph(Protocol):
    def get_state(self, config: dict[str, Any]) -> Any: ...
    def invoke(self, input: Any, config: dict[str, Any]) -> Any: ...


@dataclass(frozen=True)
class CreatedProject:
    project_id: UUID
    question_id: UUID
    version: int
    owner_token: str = field(repr=False)


@dataclass(frozen=True)
class CreatedUserProject:
    project_id: UUID
    source_id: UUID
    version: int
    owner_token: str = field(repr=False)


class ProjectService:
    def __init__(self, engine: Engine, graph: Graph | None = None) -> None:
        self.engine = engine
        self.graph = graph

    def create_example_project(self, source_text: str | None = None) -> CreatedProject:
        """Create a B1 demonstration project; no extraction is claimed."""
        credential = issue_owner_token()
        with session_scope(self.engine) as session:
            project = create_project(session, credential.digest)
            if source_text is not None:
                add_source(session, project.id, source_text)
            question = add_question(
                session,
                project.id,
                "Project goal",
                "What is the main goal of your website project?",
            )
            project.status = "clarifying_primary"
            created = CreatedProject(project.id, question.id, project.version, credential.plaintext)
        self.ensure_workflow_started(created.project_id)
        return created

    def create_user_project(self, source_text: str, *, recognized_text: str | None = None,
                            owner_account_id: UUID | None = None, trial: TrialSettings | None = None) -> CreatedUserProject:
        """Store the unchanged request and issue its owner credential once."""
        credential = issue_owner_token()
        with session_scope(self.engine) as session:
            expiry = admit_trial_project(session, trial) if trial is not None else None
            project = create_project(session, credential.digest, owner_account_id=owner_account_id, trial_expires_at=expiry)
            source = add_source(session, project.id, source_text, recognized_text=recognized_text)
            strategy = new_primary_strategy()
            if strategy:
                project.primary_dialogue = {**empty_dialogue(), "strategy": strategy}
            return CreatedUserProject(project.id, source.id, project.version, credential.plaintext)

    def ensure_workflow_started(self, project_id: UUID) -> None:
        """Bring the checkpoint in line with committed questions, including after a retry."""
        if self.graph is None:
            raise RuntimeError("Workflow is not configured")
        config = _config(project_id)
        with session_scope(self.engine) as session:
            if session.scalar(select(ProjectRecord.id).where(ProjectRecord.id == project_id).with_for_update()) is None:
                raise NotFoundError("Project not found")
            rows = list(session.scalars(
                select(QuestionRecord).where(QuestionRecord.project_id == project_id)
                .order_by(QuestionRecord.created_at, QuestionRecord.id)
            ))
            snapshot = self.graph.get_state(config)
            if snapshot.next:
                checkpoint_ids = set(snapshot.values.get("question_ids", []))
                resolved = next(
                    (row for row in rows if str(row.id) in checkpoint_ids and row.state in {"answered", "deferred"}),
                    None,
                )
                if resolved is None:
                    if any(str(row.id) in checkpoint_ids and row.state == "open" for row in rows):
                        return
                    # This obsolete interrupt has no authoritative question to resolve.
                    if checkpoint_ids:
                        self.graph.invoke(Command(resume={
                            "question_id": sorted(checkpoint_ids)[0], "resolution": "deferred",
                        }), config)
                else:
                    self.graph.invoke(Command(resume={
                        "question_id": str(resolved.id), "resolution": resolved.state,
                    }), config)
            open_rows = [row for row in rows if row.state == "open"]
            if open_rows:
                self.graph.invoke({
                    "project_id": str(project_id),
                    "question_ids": [str(row.id) for row in open_rows],
                    "phase": open_rows[0].phase,
                }, config)

    def get_project_status(self, project_id: UUID) -> tuple[str, int]:
        with session_scope(self.engine) as session:
            project = get_project(session, project_id)
            return project.status, project.version

    def submit_project_answer(
        self,
        project_id: UUID,
        question_id: UUID,
        raw_text: str,
        idempotency_key: str,
        owner_token: str,
        *,
        expected_project_version: int,
        voice: SpokenAnswer | None = None,
        conversation_doubt: ConversationDoubtProof | None = None,
    ) -> SubmittedAnswer:
        adaptive = save_primary_turn(self.engine, project_id, question_id, raw_text, idempotency_key,
                                     owner_token, expected_project_version, voice=voice, conversation_doubt=conversation_doubt)
        if adaptive is not None:
            if self.graph is not None:
                self.ensure_workflow_started(project_id)
            return adaptive
        reviewed_facts = None
        # A conversation presentation is revision-bound. Reconcile it within the
        # answer transaction so a model call cannot strand a pending reservation.
        if conversation_doubt is None and raw_text.strip():
            local = extract_answer_facts(raw_text)
            if needs_semantic_extraction(local):
                with session_scope(self.engine) as session:
                    project = require_project_owner(session, project_id, owner_token)
                    question = session.get(QuestionRecord, question_id)
                    eligible = (project.version == expected_project_version and question is not None
                                and question.project_id == project_id and question.state == "open"
                                and question.form_schema.get("kind") == "long_text")
                    if eligible:
                        submit_answer(session, project_id, question_id, raw_text, idempotency_key,
                                      expected_project_version=expected_project_version, reserve_only=True, voice=voice,
                                      conversation_doubt=conversation_doubt)
                        definitions = [{"id": row.rule_id, "decision": row.topic} for row in session.scalars(
                            select(DecisionRecord).where(DecisionRecord.project_id == project_id,
                                                         DecisionRecord.rule_id.is_not(None)))]
                        definitions.extend({"id": finding.decision_id, "decision": finding.question}
                                           for finding in current_findings(session, project_id))
                if eligible:
                    reviewed_facts = enrich_answer(raw_text, local, project_decisions=definitions, project_id=project_id)
        with session_scope(self.engine) as session:
            require_project_owner(session, project_id, owner_token)
            result = submit_answer(
                session,
                project_id,
                question_id,
                raw_text,
                idempotency_key,
                expected_project_version=expected_project_version,
                reviewed_facts=reviewed_facts,
                voice=voice,
                conversation_doubt=conversation_doubt,
            )
        if self.graph is not None:
            self.ensure_workflow_started(project_id)
        import os
        if os.getenv("BRIEFREADY_WORKING_MEMORY_URL", "").strip():
            from briefready.working_memory import project_memory
            from briefready.repository import ConflictError

            try:
                _, rev = self.get_project_status(project_id)
                project_memory(self.engine, project_id, rev)
            except (ConflictError, SQLAlchemyError):
                logger.info("working_memory_refresh_pending project_id=%s", project_id)
        return result


def _config(project_id: UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(project_id)}}

