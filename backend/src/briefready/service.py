"""B1 project workflow coordinator. Public authorization stays at the API boundary."""

from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.engine import Engine

from briefready.db import session_scope
from briefready.answer_extraction import enrich_answer, needs_semantic_extraction
from briefready.answer_facts import extract_answer_facts
from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord
from briefready.simulation_store import current_findings
from briefready.repository import (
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

    def create_user_project(self, source_text: str) -> CreatedUserProject:
        """Store the unchanged request and issue its owner credential once."""
        credential = issue_owner_token()
        with session_scope(self.engine) as session:
            project = create_project(session, credential.digest)
            source = add_source(session, project.id, source_text)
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
            session.scalar(select(ProjectRecord.id).where(ProjectRecord.id == project_id).with_for_update())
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
                    return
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
    ) -> SubmittedAnswer:
        adaptive = save_primary_turn(self.engine, project_id, question_id, raw_text, idempotency_key,
                                     owner_token, expected_project_version)
        if adaptive is not None:
            self.ensure_workflow_started(project_id)
            return adaptive
        reviewed_facts = None
        if raw_text.strip():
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
                                      expected_project_version=expected_project_version, reserve_only=True)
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
            )
        self.ensure_workflow_started(project_id)
        return result


def _config(project_id: UUID) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(project_id)}}

