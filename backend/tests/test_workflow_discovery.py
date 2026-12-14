from uuid import uuid4

from briefready.dependency_graph import DecisionImpact
from briefready.errors import ModelUnavailableError
from briefready.freelancer_v3 import SimulationContext
from briefready.simulation import ConfirmedFeature, Finding, NovelWorkflowScenario, SimulationEvidence, SimulationResult
from briefready.workflow_discovery import NovelWorkflowProposal, RiskWeights, discover_novel_workflows, rank_workflow_findings
from briefready.workflow_scenarios import explore_workflows


def test_novel_workflow_candidates_are_filtered_and_remain_provisional():
    checkout = ConfirmedFeature(requirement_id=uuid4(), text="Customers place online orders.", evidence=[
        SimulationEvidence(id=uuid4(), quote="Customers place online orders."),
    ])
    booking = ConfirmedFeature(requirement_id=uuid4(), text="Customers book appointments.", evidence=[
        SimulationEvidence(id=uuid4(), quote="Customers book appointments."),
    ])
    anchor = checkout.evidence[0].id
    booking_id = booking.evidence[0].id
    result = SimulationResult(modules=[], findings=[], model_used=False,
        capabilities={checkout.requirement_id: ["checkout"], booking.requirement_id: ["booking"]},
        excluded_capabilities=["subscriptions"], workflow_scenarios=explore_workflows(
            {"checkout", "appointment_booking"}, [], scope_evidence={"checkout": (anchor,), "appointment_booking": (booking_id,)},
        ))
    valid = NovelWorkflowScenario(workflow_ids=["checkout"], required_capabilities=["checkout"],
        evidence_ids=[anchor], trigger_evidence_id=anchor, trigger_quote="place online orders",
        scenario="A shopper submits the same order twice after a slow response.", missing_decision="Duplicate order handling",
        question="How should the store handle a duplicate order after a slow response?",
        applicability="The client explicitly requests online orders.", owner="client")
    proposals = [valid, valid.model_copy(update={"trigger_quote": "automatic subscriptions", "question": "Fabricated quotation?"}),
        valid.model_copy(update={"required_capabilities": ["subscriptions"], "question": "Subscription billing?"}),
        valid.model_copy(update={"workflow_ids": ["checkout", "appointment_booking"], "question": "Combined flow?"}),
        valid.model_copy(update={"evidence_ids": [uuid4()], "question": "Unknown evidence?"}),
        valid.model_copy(update={"decision_id": "payment_method", "question": "An already answered decision?"}), valid]

    class Provider:
        calls = 0

        def generate(self, prompt, schema, *, reasoning=False):
            self.calls += 1
            assert schema is NovelWorkflowProposal and reasoning
            return NovelWorkflowProposal(candidates=proposals)

    provider = Provider()
    reviewed = discover_novel_workflows(result, [checkout, booking], SimulationContext(), {"payment_method"}, provider)
    assert reviewed.candidates == [valid] and reviewed.rejected == 6 and provider.calls == 1
    assert result.findings == []
    assert discover_novel_workflows(result, [checkout, booking], SimulationContext(), {"payment_method"}, provider,
                                   previous=reviewed) == reviewed
    assert provider.calls == 1

    class Unavailable:
        def generate(self, *args, **kwargs):
            raise ModelUnavailableError("offline")

    assert discover_novel_workflows(result, [checkout, booking], SimulationContext(), set(), Unavailable()).status == "provider_error"


def test_risk_uses_the_five_factors_and_keeps_critical_precedence():
    cause = uuid4()
    evidence = uuid4()
    urgent = Finding(decision_id="critical", triggering_requirement_id=cause, scenario="failure", question="Refund timing?",
        owner="client", severity="high", rationale="Business decision", evidence_ids=[evidence],
        impact=DecisionImpact(business=1, answering_effort=5), critical=True)
    higher_score = Finding(decision_id="high_score", triggering_requirement_id=cause, scenario="happy", question="Repeat purchase?",
        owner="client", severity="medium", rationale="Business decision", evidence_ids=[evidence],
        impact=DecisionImpact(business=5, answering_effort=1), scenario_trace_id="checkout.submit_order")
    result = SimulationResult(modules=[], findings=[higher_score, urgent], model_used=False)
    rank_workflow_findings(result, RiskWeights())
    assert result.findings == [urgent, higher_score]
    assert urgent.priority == 0.175 and higher_score.priority == 0.8
