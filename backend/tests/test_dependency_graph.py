from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from briefready.db import Base
from briefready.dependency_graph import GraphDecision, GraphDefinition, answer_value, load_dependency_graph, traverse
from briefready.models import DecisionRecord, ProjectRecord, RequirementRecord
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.secondary import SecondaryProgress, next_secondary_questions
from briefready.secondary_store import schedule_secondary
from briefready.simulation import ConfirmedFeature, SimulationProposal, SuggestedFinding, simulate_freelancer
from briefready.simulation_store import confirmed_features, graph_decisions, save_simulation, scope_fingerprint


def simulate(payment: str | None = None):
    context = {} if payment is None else {"payment_method": GraphDecision(state="answered", value=payment)}
    return simulate_freelancer(
        [ConfirmedFeature(requirement_id=uuid4(), text="Checkout", capabilities={"checkout"})],
        resolved_decisions={"payment_method"} if payment else set(),
        primary_decisions=set(), decisions=context,
    )


def test_unknown_payment_is_pending_and_never_scheduled():
    result = simulate()
    failed = next(f for f in result.findings if f.decision_id == "failed_payment")
    assert failed.blocked_by == ["payment_method"]
    assert failed.activation_path == ["checkout", "checkout_review", "payment_method", "failed_payment"]
    assert result.graph_version == 2
    eligible = next_secondary_questions(result.findings, SecondaryProgress(rounds_used=0, questions_asked=0))
    assert "failed_payment" not in {f.decision_id for f in eligible}


def test_payment_answer_selects_branch_without_inventing_scope():
    online = {f.decision_id: f for f in simulate("online").findings}
    cod = {f.decision_id: f for f in simulate("cod").findings}
    assert "cod_confirmation" not in online
    assert online["failed_payment"].blocked_by == []
    assert "failed_payment" not in cod
    assert cod["cod_confirmation"].provisional
    assert all(f.origin == "graph" for f in cod.values())


def test_unknown_and_deferred_payment_do_not_open_branch():
    for decision in [GraphDecision(state="deferred"), GraphDecision(state="answered", value=None)]:
        visits = traverse({"checkout"}, {"payment_method": decision})
        assert next(v for v in visits if v.node.id == "failed_payment").blocked_by == ["payment_method"]
    assert answer_value("payment_method", "No Stripe, cash on delivery") is None
    assert answer_value("payment_method", "Maybe PayPal") is None
    assert answer_value("payment_method", "Cash on delivery") == "cod"


def test_whatsapp_only_does_not_activate_checkout_dependencies():
    assert traverse({"whatsapp_only"}, {}) == []
    assert traverse({"checkout", "whatsapp_only"}, {}) == []


@pytest.mark.parametrize("capability,expected", [
    ("booking", {"booking_changes", "booking_capacity"}),
    ("catalog", {"catalog_updates"}), ("contact_form", {"enquiry_response"}),
])
def test_domain_branches_and_ownership(capability, expected):
    result = simulate_freelancer([ConfirmedFeature(requirement_id=uuid4(), text=capability,
        capabilities={capability})], resolved_decisions=set(), primary_decisions=set())
    assert {f.decision_id for f in result.findings} == expected


@pytest.mark.parametrize("mutation", ["cycle", "unknown", "duplicate", "guard"])
def test_invalid_graph_fails_closed(mutation):
    payload = load_dependency_graph().model_dump()
    if mutation == "cycle":
        payload["edges"].append(("failed_payment", "checkout_review"))
    elif mutation == "unknown":
        payload["edges"].append(("missing", "failed_payment"))
    elif mutation == "duplicate":
        payload["nodes"].append(payload["nodes"][0])
    else:
        next(n for n in payload["nodes"] if n["id"] == "failed_payment")["answer_rule"] = "booking_changes"
    with pytest.raises(ValueError):
        GraphDefinition.model_validate(payload)


def test_model_cannot_bypass_guard_or_duplicate_known_question():
    feature = ConfirmedFeature(requirement_id=uuid4(), text="Checkout", capabilities={"checkout"})
    class Provider:
        def generate(self, *args, **kwargs):
            return SimulationProposal(findings=[SuggestedFinding(
                decision_id="invented_payment_failure", triggering_requirement_id=feature.requirement_id,
                trigger_capability="checkout", scenario="failure", owner="client", severity="high",
                question="How should failed payments be handled?",
            ), SuggestedFinding(
                decision_id="renamed_inventory", triggering_requirement_id=feature.requirement_id,
                trigger_capability="checkout", scenario="boundary", owner="client", severity="high",
                question="HOW should stock availability be tracked before an order is accepted!!!",
            )])
    result = simulate_freelancer([feature], resolved_decisions=set(), primary_decisions=set(), provider=Provider())
    assert not {"invented_payment_failure", "renamed_inventory"}.intersection(f.decision_id for f in result.findings)


def test_persisted_answers_recompute_graph_and_retry_is_idempotent():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        project = create_project(session, "test-hash")
        add_source(session, project.id, "Checkout")
        # Use the real answer path, including evidence, to build confirmed scope.
        scope_question = add_question(session, project.id, "Scope", "What is required?")
        submit_answer(session, project.id, scope_question.id, "Checkout", "scope-key", expected_project_version=1)
        question = add_question(session, project.id, "payment_method", "How should customers pay?", rule_id="payment_method")
        before = scope_fingerprint(session, project.id)
        result = submit_answer(session, project.id, question.id, "Cash on delivery", "payment-key", expected_project_version=2)
        duplicate = submit_answer(session, project.id, question.id, "Cash on delivery", "payment-key", expected_project_version=2)
        assert duplicate.duplicate and duplicate.answer.id == result.answer.id
        assert scope_fingerprint(session, project.id) != before
        assert graph_decisions(session, project.id)["payment_method"].value == "cod"
        simulation = simulate_freelancer(confirmed_features(session, project.id),
            resolved_decisions={"payment_method"}, primary_decisions={"payment_method"},
            decisions=graph_decisions(session, project.id))
        run = save_simulation(session, project.id, simulation, expected_project_version=3)
        assert save_simulation(session, project.id, simulation, expected_project_version=3).id == run.id
        scheduled = schedule_secondary(session, project.id, expected_project_version=3)
        ids = {session.get(DecisionRecord, q.decision_id).rule_id for q in scheduled}
        assert "failed_payment" not in ids and "cod_confirmation" in ids
        # A later owner edit invalidates the simulation fingerprint and its answer guard.
        requirement = session.scalar(select(RequirementRecord).where(RequirementRecord.text == "payment_method: Cash on delivery"))
        requirement.version += 1
        requirement.status = "unclear"
        session.flush()
        assert graph_decisions(session, project.id)["payment_method"].value is None
        assert scope_fingerprint(session, project.id) != run.scope_fingerprint


def test_graph_change_keeps_old_snapshot_and_invalidates_cache(monkeypatch):
    from briefready.simulation_store import existing_simulation
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        project = create_project(session, "test-hash")
        add_source(session, project.id, "Booking")
        question = add_question(session, project.id, "Scope", "What is required?")
        submit_answer(session, project.id, question.id, "Booking a table", "booking-key", expected_project_version=1)
        result = simulate_freelancer(confirmed_features(session, project.id),
            resolved_decisions=set(), primary_decisions=set())
        old = save_simulation(session, project.id, result, expected_project_version=2)
        monkeypatch.setattr("briefready.simulation_store.graph_fingerprint", lambda: "changed-graph")
        assert existing_simulation(session, project.id, 2) is None
        new = save_simulation(session, project.id, result, expected_project_version=2)
        assert old.id != new.id and old.scope_fingerprint != new.scope_fingerprint
        assert existing_simulation(session, project.id, 2).id == new.id
