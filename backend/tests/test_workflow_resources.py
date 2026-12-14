from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from briefready import review_service, workflow_scenarios
from briefready.db import Base, session_scope
from briefready.extraction import ExtractedItem, ExtractionResult, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction
from briefready.models import EvidenceRecord
from briefready.repository import add_source, create_project
from briefready.simulation import SimulationResult
from briefready.workflow_compilation import RuleProposal, RuleReview
from briefready.workflow_rules import Compare, FieldReference, GroundedRule, LiteralValue, Negation
from briefready.workflow_scenarios import ExplorationLimits, explore_workflows


ACTIVE = {"appointment_booking", "delivery"}
SHARING = "delivery.shares_booking_capacity"
CAPACITY = "appointment_booking.shared_service_capacity"


def _policy(field, op, value, *, evidence=None, unit=None, reverse=False):
    evidence = evidence or uuid4()
    left, right = FieldReference(kind="field", id=field), LiteralValue(kind="literal", value=value, unit=unit)
    if reverse:
        left, right = right, left
    return GroundedRule(id=f"{field}:{op}:{value}", workflow_id=field.partition(".")[0],
        clause_ids=(f"{evidence}:0",), modality="mandatory",
        expression=Compare(kind="compare", op=op, left=left, right=right, evidence_ids=(evidence,)))


def test_evidenced_capacity_serializes_requests_and_releases_in_both_orders():
    sharing = _policy(SHARING, "eq", True)
    minimum = _policy(CAPACITY, "ge", 1, unit="assignments")
    maximum = _policy(CAPACITY, "gt", 2, unit="assignments", reverse=True)
    review = explore_workflows(ACTIVE, [sharing, minimum, maximum]).shared_resource
    assert review.outcome == "contended" and (review.minimum, review.maximum) == (1, 1)
    assert review.hypothetical and review.scenario == "same_slot_one_assignment_each"
    assert review.sharing_evidence_ids == sharing.expression.evidence_ids
    assert set(review.capacity_evidence_ids) == {*minimum.expression.evidence_ids, *maximum.expression.evidence_ids}
    assert review.workflow_trace_ids == ("appointment_booking.cancellation", "delivery.delivery_success")
    assert {trace.steps[0].workflow_id for trace in review.traces} == ACTIVE
    for trace in review.traces:
        assert [step.outcome for step in trace.steps] == ["allocated", "blocked", "released", "allocated"]
        assert trace.steps[0].workflow_id == trace.steps[2].workflow_id != trace.steps[1].workflow_id
        assert trace.steps[1].workflow_id == trace.steps[3].workflow_id


def test_unknown_sharing_and_capacity_are_distinct_from_refusal_or_conflict():
    sharing = _policy(SHARING, "eq", True)
    separate = _policy(SHARING, "eq", False)
    capacity = _policy(CAPACITY, "ge", 2, unit="assignments")
    appointment_only = _policy("appointment_booking.capacity", "eq", 1, unit="bookings")
    conditional = sharing.model_copy(update={"scope": Negation(kind="not", operand=sharing.expression)})
    assert explore_workflows({"delivery"}, [sharing, capacity]).shared_resource is None
    assert explore_workflows(ACTIVE, [conditional, capacity]).shared_resource.outcome == "sharing_unknown"
    assert explore_workflows(ACTIVE, [separate, capacity]).shared_resource.outcome == "separate"
    assert explore_workflows(ACTIVE, [sharing, appointment_only]).shared_resource.outcome == "capacity_unknown"
    assert explore_workflows(ACTIVE, [sharing, separate, capacity]).shared_resource.outcome == "conflicting_policy"
    maximum = _policy(CAPACITY, "le", 1, unit="assignments")
    assert explore_workflows(ACTIVE, [sharing, capacity, maximum]).shared_resource.outcome == "conflicting_policy"
    scoped_maximum = maximum.model_copy(update={"scope": sharing.expression})
    scoped = explore_workflows(ACTIVE, [sharing, capacity, scoped_maximum]).shared_resource
    assert scoped.outcome == "capacity_unknown" and not scoped.traces
    unresolved = explore_workflows(ACTIVE, [sharing, _policy(CAPACITY, "ge", 1, unit="assignments")]).shared_resource
    assert unresolved.outcome == "capacity_unknown"
    assert unresolved.traces[0].steps[1].outcome == "unknown"


def test_resource_analysis_reuses_unchanged_inputs_and_respects_bounded_exploration():
    sharing = _policy(SHARING, "ne", False)
    capacity = _policy(CAPACITY, "eq", 2, unit="assignments")
    first = explore_workflows(ACTIVE, [sharing, capacity])
    assert first.shared_resource.outcome == "fits"
    assert all(step.outcome == "allocated" for trace in first.shared_resource.traces for step in trace.steps)
    expanded = explore_workflows(ACTIVE | {"payment_refund"}, [sharing, capacity], previous=first)
    assert expanded.shared_resource == first.shared_resource
    changed = explore_workflows(ACTIVE, [sharing, _policy(CAPACITY, "eq", 1, unit="assignments")], previous=first)
    assert changed.shared_resource.outcome == "contended" and changed.shared_resource.fingerprint != first.shared_resource.fingerprint
    deadline = explore_workflows(ACTIVE, [sharing, capacity], limits=ExplorationLimits(milliseconds=0))
    assert deadline.coverage == "partial" and deadline.shared_resource.outcome == "limited"


def test_locally_reachable_delivery_does_not_bypass_an_active_order_prerequisite(monkeypatch):
    catalog = workflow_scenarios.load_workflow_probes()
    failed_checkout = catalog.model_copy(update={"joint_runtime": {**catalog.joint_runtime, "checkout.payment_accepted": False}})
    monkeypatch.setattr(workflow_scenarios, "load_workflow_probes", lambda: failed_checkout)
    result = explore_workflows(ACTIVE | {"checkout", "inventory"}, [
        _policy(SHARING, "eq", True), _policy(CAPACITY, "eq", 1, unit="assignments"),
    ])
    assert any(link.link.workflow_id == "delivery" and link.outcome == "blocked_in_probe"
               for link in result.cross_workflow.links)
    assert result.shared_resource.outcome == "not_reachable" and not result.shared_resource.traces


def test_freelancer_snapshot_persists_only_reviewed_shared_resource_evidence(monkeypatch):
    pytest.importorskip("spacy")
    pytest.importorskip("z3")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    statement = "For online appointment booking and website delivery, the same service staff pool handles one assignment per time slot."
    with session_scope(engine) as session:
        project_id = create_project(session, "test-owner").id
        source = add_source(session, project_id, statement)
        apply_extraction(session, project_id, source.id, ExtractionResult(objective=None, domain=None,
            items=[ExtractedItem(text=statement, status=ProposedStatus.CONFIRMED, support_note="Exact reviewed source",
                                 evidence=TextEvidence(start=0, end=len(statement), quote=statement))]), expected_project_version=1)
        evidence = session.scalar(select(EvidenceRecord.id))
    sharing = _policy(SHARING, "eq", True, evidence=evidence)
    capacity = _policy(CAPACITY, "eq", 1, unit="assignments", evidence=evidence)

    class Provider:
        def generate(self, prompt, schema, *, reasoning):
            assert reasoning
            if schema is RuleProposal:
                return RuleProposal(rules=[sharing, capacity], dispositions=[])
            return RuleReview(approved_rule_ids=[sharing.id, capacity.id])

    monkeypatch.setattr(review_service, "_post_primary_provider", lambda stage, **kw:
                        Provider() if stage == "workflow_compilation" else None)
    saved = review_service.run_freelancer_review(engine, project_id, 2)
    result = SimulationResult.model_validate(saved.result_json)
    resource = result.workflow_scenarios.shared_resource
    assert resource.outcome == "contended"
    assert resource.sharing_evidence_ids == resource.capacity_evidence_ids == (evidence,)
    assert all(finding.scenario_trace_id != resource.resource_id for finding in result.findings)
