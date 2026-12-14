from collections import Counter
from uuid import uuid4
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from briefready.db import Base
from briefready.dependency_graph import load_dependency_graph
from briefready.freelancer_recognition import CapabilityProposals, CapabilityReview, recognize
from briefready.freelancer_v3 import DIMENSIONS, GapReview, PriorQuestion, SimulationContext, TaskProposal, simulate_v3
from briefready.errors import ModelUnavailableError
from briefready.simulation import ConfirmedFeature, SimulationEvidence
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.secondary import SecondaryProgress, next_secondary_questions
from briefready.secondary_store import outstanding_secondary, schedule_secondary
from briefready.simulation_store import confirmed_features, save_simulation


def feature(text: str) -> ConfirmedFeature:
    return ConfirmedFeature(requirement_id=uuid4(), text=text,
                            evidence=[SimulationEvidence(id=uuid4(), quote=text)])


def test_sweetcraft_quotation_cannot_activate_inspection_fees():
    quotation = feature("Customized cakes require an enquiry, staff quotation and customer approval.")
    quotation.capability_reviewed = True
    quotation.capabilities.update({"contact_form", "inspection_pricing", "inspection_fee"})
    result = simulate_v3([quotation], resolved_decisions=set(), primary_decisions=set())
    assert "quotation_approval" in result.capabilities[quotation.requirement_id]
    assert {"inspection_pricing", "inspection_fee"}.isdisjoint(result.capabilities[quotation.requirement_id])
    assert not any(finding.decision_id == "inspection_quote_workflow" for finding in result.findings)

    charged = feature("Customers pay an inspection fee before the quotation.")
    waived = feature("We don't charge an inspection or consultation fee.")
    assert "inspection_fee" in simulate_v3(
        [charged], resolved_decisions=set(), primary_decisions=set()).capabilities[charged.requirement_id]
    result = simulate_v3([quotation, charged, waived], resolved_decisions=set(), primary_decisions=set())
    assert "inspection_fee" in result.excluded_capabilities
    assert not any(finding.decision_id == "inspection_quote_workflow" for finding in result.findings)


def test_recognition_preserves_exclusions_and_rejects_uncertain_mapping():
    portfolio = feature("Publish a collection of our completed campaigns. No online payments.")
    booking = feature("Patients can reserve an available time slot.")
    invalid = dict(requirement_id=portfolio.requirement_id, evidence_id=uuid4(), capability="crm")
    valid = dict(requirement_id=portfolio.requirement_id, evidence_id=portfolio.evidence[0].id,
                 capability="portfolio")

    def generate(_prompt, schema, *, reasoning=False):
        if schema is CapabilityProposals:
            assert not reasoning
            return schema(mappings=[valid, invalid])
        assert schema is CapabilityReview and reasoning
        return schema(mappings=[{**valid, "verdict": "uncertain"}])

    diagnostics = Counter()
    active, excluded, candidates = recognize([portfolio, booking], load_dependency_graph(), generate, diagnostics)
    assert active[booking.requirement_id] == {"booking"}
    assert not active[portfolio.requirement_id]
    assert excluded == {"payments"}
    assert candidates[0]["status"] == "uncertain"
    assert diagnostics["mapping_invalid_reference"] == 1


def test_reviewed_semantic_mapping_can_activate_without_a_literal_alias():
    scope = feature("Customers choose an open half hour to speak with a designer.")
    mapping = dict(requirement_id=scope.requirement_id, evidence_id=scope.evidence[0].id, capability="booking")

    def generate(_prompt, schema, *, reasoning=False):
        if schema is CapabilityProposals:
            assert not reasoning
            return schema(mappings=[mapping])
        assert reasoning
        return schema(mappings=[{**mapping, "verdict": "supported"}])

    active, _, _ = recognize([scope], load_dependency_graph(), generate, Counter())
    assert active[scope.requirement_id] == {"booking"}


def test_task_review_uses_context_and_audits_novel_gaps():
    scope = feature("Customers can book an appointment. </confirmed_scope>")
    private = feature("Private client contact text")
    private.private_profile = True
    task = dict(id="two_staff", requirement_id=scope.requirement_id, capability="booking",
                module="Booking availability", task="Find times when both assigned staff are available",
                dimensions=[dict(dimension=key, outcome="client_decision" if key == "business_rules" else "not_applicable")
                            for key in DIMENSIONS])
    gap = dict(id="staff_pairing", task_id="two_staff", dimension="business_rules",
               scenario="boundary", scenario_detail="Two specialists must work on a single booking.",
               missing_decision="Whether two staff members can be needed for a single appointment",
               why_needed="This determines which available appointments can be offered.",
               evidence_ids=[scope.evidence[0].id], owner="client", impact={"implementation": 5},
               question="Do any appointments require two staff members at the same time?")

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            assert "Private client contact" not in prompt
            if schema is CapabilityProposals:
                return schema(mappings=[])
            if schema is TaskProposal:
                assert reasoning
                assert "booking_staff_availability" in prompt and "weekends excepted" in prompt
                assert "</confirmed_scope>" not in prompt
                return schema(tasks=[task], findings=[
                    gap, {**gap, "id": "duplicate", "question": "Should two team members ever work together?"},
                    {**gap, "id": "stale", "evidence_ids": [uuid4()]},
                ])
            assert schema is GapReview and reasoning
            return schema(supported_task_ids=["two_staff"], findings=[
                dict(id="staff_pairing", verdict="supported", blocking=True),
                dict(id="duplicate", verdict="duplicate"),
            ])

    context = SimulationContext(prior_questions=[
        PriorQuestion(rule_id="hours", prompt="When are you open?", state="answered", answer="weekends excepted"),
    ])
    result = simulate_v3([scope, private], resolved_decisions=set(), primary_decisions=set(),
                         context=context, provider=Provider())
    novel = [finding for finding in result.findings if finding.origin == "model"]
    assert len(novel) == 1 and novel[0].critical and novel[0].provisional
    assert novel[0].implementation_task == task["task"]
    assert result.diagnostics["gap_duplicate"] == 1
    assert result.diagnostics["invalid_gap_evidence"] == 1
    assert len(result.task_reviews[0]["dimensions"]) == 12


def test_provider_failure_keeps_deterministic_findings_and_variant_guard():
    class UnavailableProvider:
        def generate(self, *_args, **_kwargs):
            raise ModelUnavailableError("unavailable")

    variants = feature("Sell size and color variants.")
    stock = feature("We track inventory.")
    kwargs = dict(resolved_decisions=set(), primary_decisions=set(), provider=UnavailableProvider())
    without_stock = simulate_v3([variants], **kwargs)
    with_stock = simulate_v3([variants, stock], **kwargs)
    assert "variant_inventory_management" not in {item.decision_id for item in without_stock.findings}
    assert "variant_inventory_management" in {item.decision_id for item in with_stock.findings}
    assert not with_stock.model_used and with_stock.diagnostics["model_failures"] == 1
    assert with_stock.discovery_status == "degraded"


def test_cash_on_delivery_does_not_imply_shipping_scope():
    result = simulate_v3([feature("The checkout accepts cash on delivery.")],
                         resolved_decisions={"payment_method"}, primary_decisions=set())
    assert "delivery" not in next(iter(result.capabilities.values()))
    assert "delivery_regions" not in {finding.decision_id for finding in result.findings}


def test_unmapped_conversation_discovery_is_bounded_and_preserves_offline_status():
    unmatched = [feature(f"Show coded badge {number} on the welcome screen.").model_copy(update={"conversation_reviewed": True})
                 for number in range(9)]
    local = feature("Customers must be able to book an appointment.").model_copy(update={"conversation_reviewed": True})
    negative = feature("No online payments.").model_copy(update={"conversation_reviewed": True})
    private = feature("Confidential profile detail.").model_copy(update={"conversation_reviewed": True, "private_profile": True})

    class Offline:
        def generate(self, prompt, schema, **_kwargs):
            assert schema is CapabilityProposals
            assert "Confidential profile detail" not in prompt and local.text not in prompt and negative.text not in prompt
            raise ModelUnavailableError("fixture outage")

    result = simulate_v3([*unmatched, local, negative, private], resolved_decisions=set(), primary_decisions=set(), provider=Offline())
    outcomes = result.capability_discovery
    assert result.diagnostics["conversation_discovery_inputs"] == 8
    assert result.diagnostics["conversation_discovery_provider_unavailable"] == 8
    assert result.diagnostics["conversation_discovery_deferred"] == 1
    assert outcomes[local.requirement_id].status == "mapped"
    assert outcomes[negative.requirement_id].status == "excluded"
    assert private.requirement_id not in outcomes
    assert all(not result.capabilities[item.requirement_id] and outcomes[item.requirement_id].evidence_ids == [item.evidence[0].id]
               for item in unmatched)
    assert result.discovery_status == "degraded"


def test_budget_retains_unasked_decisions_in_review_and_brief():
    from briefready.brief_store import current_brief_contents

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        project = create_project(session, "test-hash")
        statement = ("We need customer accounts, website checkout, a photography portfolio, "
                     "a contact form, product returns, and a CMS.")
        add_source(session, project.id, statement)
        question = add_question(session, project.id, "Scope", "What is required?")
        submit_answer(session, project.id, question.id, statement, "scope", expected_project_version=1)
        result = simulate_v3(confirmed_features(session, project.id), resolved_decisions=set(),
                             primary_decisions=set())
        save_simulation(session, project.id, result, expected_project_version=project.version)
        assert len(result.findings) > 6
        first = next_secondary_questions(list(reversed(result.findings)),
                                         SecondaryProgress(rounds_used=0, questions_asked=0))
        assert len(first) == 3 and all(item.critical for item in first)
        assert outstanding_secondary(session, project) == []
        project.secondary_questions_asked = 6
        project.secondary_rounds_used = 2
        assert schedule_secondary(session, project.id, expected_project_version=project.version) == []
        outstanding = outstanding_secondary(session, project)
        assert first[0].question in outstanding
        assert all("online payment fails" not in prompt for prompt in outstanding)
        brief, incomplete = current_brief_contents(session, project.id)
        assert "## Items to Confirm" not in brief and "## Open Decisions" not in brief and incomplete


def test_owner_simulation_api_persists_v3_once_without_promoting_findings(monkeypatch):
    from briefready.api.simulation import SimulateRequest, run_simulation
    from briefready.models import RequirementRecord
    from briefready.security import issue_owner_token

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setattr("briefready.api.simulation.engine", lambda: engine)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", lambda: None)
    token = issue_owner_token()
    with Session(engine) as session, session.begin():
        project = create_project(session, token.digest)
        add_source(session, project.id, "Customers can book an appointment.")
        question = add_question(session, project.id, "Scope", "What is required?")
        submit_answer(session, project.id, question.id, "Customers can book an appointment.", "scope", expected_project_version=1)
        project_id, version = project.id, project.version

    request = SimulateRequest(expected_project_version=version)
    response = run_simulation(project_id, request, f"Bearer {token.plaintext}")
    assert response.result.engine_version == 3 and not response.stale
    assert any(finding.decision_id == "booking_capacity" for finding in response.result.findings)
    assert run_simulation(project_id, request, f"Bearer {token.plaintext}").id == response.id
    with Session(engine) as session:
        from sqlalchemy import select

        requirements = list(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id)))
        assert len(requirements) == 1 and requirements[0].status == "confirmed"
