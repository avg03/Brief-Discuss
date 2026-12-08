from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from briefready.workflow import build_workflow


def test_interrupt_and_resume_on_stable_thread() -> None:
    project_id = str(uuid4())
    config = {"configurable": {"thread_id": project_id}}
    graph = build_workflow(InMemorySaver())

    question_id = str(uuid4())
    paused = graph.invoke({"project_id": project_id, "phase": "primary", "question_ids": [question_id]}, config)
    assert paused["phase"] == "primary"
    assert paused["__interrupt__"][0].value["project_id"] == project_id
    assert paused["__interrupt__"][0].value["question_ids"] == [question_id]

    resumed = graph.invoke(Command(resume={"question_id": question_id, "answer": "Blue"}), config)
    assert resumed["phase"] == "primary_resumed"
    assert resumed["last_question_id"] == question_id
    assert not resumed.get("__interrupt__")


def test_secondary_checkpoint_resumes_from_committed_deferral() -> None:
    project_id, question_id = str(uuid4()), str(uuid4())
    config = {"configurable": {"thread_id": project_id}}
    saver = InMemorySaver()
    build_workflow(saver).invoke(
        {"project_id": project_id, "phase": "secondary", "question_ids": [question_id]}, config
    )

    resumed = build_workflow(saver).invoke(
        Command(resume={"question_id": question_id, "resolution": "deferred"}), config
    )
    assert resumed["phase"] == "secondary_resumed"
    assert resumed["last_question_id"] == question_id
    assert not resumed.get("__interrupt__")

