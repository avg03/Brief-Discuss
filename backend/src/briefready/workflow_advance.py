"""Route automatic work from committed project state to the next user action."""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sqlalchemy import func, select
from sqlalchemy.engine import Engine

from briefready.db import session_scope
from briefready.models import ProjectRecord, QuestionRecord
from briefready.primary_compilation import compile_primary
from briefready.repository import ConflictError
from briefready.review_service import generate_project_brief, run_freelancer_review, run_quality_audit
from briefready.secondary_store import schedule_secondary
from briefready.workflow_status import WorkflowStatus, workflow_status
from briefready.workflow_metrics import logger, measure_stage
from briefready.simulation_store import discovery_route
from briefready.workflow_execution import claim_stage, finish_stage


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
        if current.next_action in actions and (key in state["completed"] or len(state["completed"]) >= 8):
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
                    with measure_stage(action, project_id):
                        result = actions[action](current_version)
                except Exception as exc:
                    finish_stage(engine, claim, error=exc)
                    raise
                finish_stage(engine, claim, result=result)
            return {"completed": [*state["completed"], (action, current_version)]}

        return step

    def pause_for_questions(state: AdvanceState) -> dict:
        ensure_questions(project_id)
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
    return result["status"]
