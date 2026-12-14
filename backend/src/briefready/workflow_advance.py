"""Route automatic work from committed project state to the next user action."""

from collections.abc import Callable
from datetime import datetime, timezone
import os
from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from briefready.db import session_scope
from briefready.models import ProjectRecord, QuestionRecord
from briefready.primary_compilation import compile_primary
from briefready.repository import ConflictError
from briefready.review_service import generate_project_brief, run_freelancer_review, run_quality_audit
from briefready.secondary_store import schedule_secondary
from briefready.workflow_status import WorkflowStatus, workflow_status
from briefready.workflow_metrics import logger, measure_stage
from briefready.simulation_store import discovery_route
from briefready.workflow_execution import claim_stage, finish_stage, stage_lease
from briefready.working_memory import project_memory


class AdvanceState(TypedDict):
    status: WorkflowStatus
    completed: list[tuple[str, int]]


def advance_project_workflow(
    engine: Engine, project_id: UUID, version: int, *, ensure_questions: Callable[[UUID], None],
) -> WorkflowStatus:
    """Resume automatic work from the database. Questions keep their own durable interrupt."""
    def read_status() -> WorkflowStatus:
        with session_scope(engine) as session:
            return workflow_status(session, project_id)

    status = read_status()
    if status.project_version != version:
        raise ConflictError("Project version changed; refresh before continuing")

    def plan_secondary(current_version: int) -> None:
        with session_scope(engine) as session:
            schedule_secondary(session, project_id, expected_project_version=current_version)

    actions = {
        "compile_primary": lambda current_version: compile_primary(engine, project_id, current_version),
        "generate_brief": lambda current_version: generate_project_brief(engine, project_id, current_version),
        "run_simulation": lambda current_version: run_freelancer_review(engine, project_id, current_version),
        "plan_secondary": plan_secondary,
        "run_quality": lambda current_version: run_quality_audit(engine, project_id, current_version),
    }

    def inspect(state: AdvanceState) -> dict:
        current = read_status() if state["completed"] else state["status"]
        key = (current.next_action, current.project_version)
        if current.next_action in actions and (key in state["completed"] or len(state["completed"]) >= 10):
            raise ConflictError("Automatic review could not advance. Refresh and try again.")
        return {"status": current}

    def dispatch(state: AdvanceState) -> str:
        status = state["status"]
        action = status.next_action
        if state["completed"] and action == "generate_brief":
            stages = {completed for completed, _ in state["completed"]}
            logger.info("workflow_brief_transition project_id=%s simulation=%s secondary=%s",
                        project_id, "executed" if "run_simulation" in stages else "current_or_no_confirmed_scope",
                        "scheduled" if "plan_secondary" in stages else "no_eligible_questions_or_budget_used")
        return action if action in actions or action == "answer_secondary" else "stop"

    def run_step(action: str) -> Callable[[AdvanceState], dict]:
        def step(state: AdvanceState) -> dict:
            current_version = state["status"].project_version
            claim = claim_stage(engine, project_id, current_version, action, discovery_route())
            if claim is not None:
                try:
                    with stage_lease(claim), measure_stage(action, project_id):
                        result = actions[action](current_version)
                except Exception as exc:
                    try:
                        finish_stage(engine, claim, error=exc)
                    except SQLAlchemyError:
                        logger.info("stage_failure_write_unavailable project_id=%s execution_id=%s", project_id, claim[0])
                    if not (action in {"compile_primary", "run_simulation", "run_quality"} and isinstance(exc, ConflictError)
                            and review_answer_superseded(current_version)):
                        raise
                else:
                    finish_stage(engine, claim, result=result)
            return {"completed": [*state["completed"], (action, current_version)]}

        return step

    def review_answer_superseded(revision: int) -> bool:
        with session_scope(engine) as session:
            project = session.get(ProjectRecord, project_id)
            return (project is not None and project.version > revision
                    and (project.primary_dialogue or {}).get("review_doubt", {}).get("answer_revision") == project.version)

    def pause_for_questions(state: AdvanceState) -> dict:
        ensure_questions(project_id)
        logger.info("workflow_recovery_completed project_id=%s revision=%s", project_id,
                    state["status"].project_version)
        return {}

    graph = StateGraph(AdvanceState)
    graph.add_node("inspect_project", inspect)
    graph.add_node("pause_for_questions", pause_for_questions)
    graph.add_edge(START, "inspect_project")
    for action in actions:
        graph.add_node(action, run_step(action))
        graph.add_edge(action, "inspect_project")
    graph.add_conditional_edges("inspect_project", dispatch, {
        **{action: action for action in actions},
        "answer_secondary": "pause_for_questions",
        "stop": END,
    })
    graph.add_edge("pause_for_questions", END)
    result = graph.compile().invoke({"status": status, "completed": []}, {"recursion_limit": 20})
    if result["completed"] and result["status"].next_action == "review_brief":
        with session_scope(engine) as session:
            created_at = session.get(ProjectRecord, project_id).created_at
            counts = dict(session.execute(select(QuestionRecord.phase, func.count()).where(
                QuestionRecord.project_id == project_id).group_by(QuestionRecord.phase)).all())
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        logger.info("workflow_review_ready project_id=%s elapsed_ms=%.0f primary=%d secondary=%d",
                    project_id, (datetime.now(timezone.utc) - created_at).total_seconds() * 1000,
                    counts.get("primary", 0), counts.get("secondary", 0))
    status = result["status"]
    if os.getenv("BRIEFREADY_WORKING_MEMORY_URL", "").strip():
        try:
            project_memory(engine, project_id, status.project_version)
        except (ConflictError, SQLAlchemyError):
            # A later advancement can project the newer revision from PostgreSQL.
            pass
    return status
