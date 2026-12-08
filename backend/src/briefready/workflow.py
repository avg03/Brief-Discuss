"""Question-phase checkpoint. PostgreSQL owns answers and decisions."""

from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt


class WorkflowState(TypedDict, total=False):
    project_id: str
    phase: str
    question_ids: list[str]
    last_question_id: str


def mark_awaiting(state: WorkflowState) -> WorkflowState:
    if not state.get("question_ids"):
        raise ValueError("A question is required before pausing")
    return {"phase": state.get("phase", "primary")}


def wait_for_answer(state: WorkflowState) -> WorkflowState:
    value = interrupt({
        "project_id": state["project_id"],
        "phase": state["phase"],
        "question_ids": state["question_ids"],
    })
    if not isinstance(value, dict) or not isinstance(value.get("question_id"), str):
        raise ValueError("A question ID is required to resume")
    if value["question_id"] not in state["question_ids"]:
        raise ValueError("The answer does not belong to this checkpoint")
    if value.get("resolution") not in {"answered", "deferred"} and (
        not isinstance(value.get("answer"), str) or not value["answer"].strip()
    ):
        raise ValueError("A nonempty answer or explicit deferral is required to resume")
    return {"last_question_id": value["question_id"]}


def route_question_phase(state: WorkflowState) -> str:
    return "secondary" if state.get("phase") == "secondary" else "primary"


def mark_primary_resumed(state: WorkflowState) -> WorkflowState:
    return {"phase": "primary_resumed"}


def mark_secondary_resumed(state: WorkflowState) -> WorkflowState:
    return {"phase": "secondary_resumed"}


def build_workflow(checkpointer: BaseCheckpointSaver):
    builder = StateGraph(WorkflowState)
    builder.add_node("mark_awaiting", mark_awaiting)
    builder.add_node("wait_for_answer", wait_for_answer)
    builder.add_node("primary_resumed", mark_primary_resumed)
    builder.add_node("secondary_resumed", mark_secondary_resumed)
    builder.add_edge(START, "mark_awaiting")
    builder.add_edge("mark_awaiting", "wait_for_answer")
    builder.add_conditional_edges("wait_for_answer", route_question_phase, {
        "primary": "primary_resumed",
        "secondary": "secondary_resumed",
    })
    builder.add_edge("primary_resumed", END)
    builder.add_edge("secondary_resumed", END)
    return builder.compile(checkpointer=checkpointer)

