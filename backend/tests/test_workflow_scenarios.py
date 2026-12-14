import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from briefready import review_service, workflow_scenarios
from briefready.db import Base, session_scope
from briefready.extraction import ExtractedItem, ExtractionResult, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction
from briefready.contracts import RequirementStatus
from briefready.models import WorkflowDoubtRecord
from briefready.repository import add_source, create_project, submit_answer
from briefready.requirement_review import revise_requirement
from briefready.secondary_store import schedule_secondary
from briefready.simulation import NovelWorkflowScenario, SimulationResult
from briefready.simulation_store import confirmed_features
from briefready.workflow_clauses import inventory_clauses
from briefready.workflow_discovery import NovelWorkflowProposal
from briefready.workflow_rules import Compare, FieldReference, GroundedRule, LiteralValue
from briefready.workflow_scenarios import ExplorationLimits, ProbeCatalog, WorkflowLink, WorkflowProbe, explore_workflows
from briefready.workflow_templates import TemplateCatalog, Transition, load_workflow_templates
from briefready.working_memory import project_memory


def _refund_rule(value, *, modality="mandatory"):
    return _policy_rule("payment_refund", "refund_allowed", value, modality=modality)


def _policy_rule(workflow, slot, value, *, modality="mandatory"):
    evidence = uuid4()
    return GroundedRule(id=str(evidence), workflow_id=workflow, clause_ids=(f"{evidence}:0",), modality=modality,
        expression=Compare(kind="compare", op="eq", evidence_ids=(evidence,),
            left=FieldReference(kind="field", id=f"{workflow}.{slot}"),
            right=LiteralValue(kind="literal", value=value)))


def _traces(result, workflow):
    return {trace.scenario_id.rsplit(".", 1)[-1]: trace for trace in result.workflows[workflow].traces}


def test_preserves_traces_for_success_unavailable_and_unauthorized_actions():
    review = explore_workflows({"appointment_booking", "quotation"}, [])
    traces = _traces(review, "appointment_booking")
    canceled = traces["cancellation"]
    assert canceled.outcome == "executed"
    assert [step.next_state for step in canceled.steps] == ["reserved", "canceled"]
    assert traces["concurrent_booking"].outcome == "blocked"
    assert traces["concurrent_booking"].fields == ("appointment_booking.slot_available",)
    assert traces["resource_unavailable"].steps[-1].next_state == "unavailable"
    assert traces["unauthorized_action"].outcome == "denied"
    assert traces["unauthorized_action"].steps[-1].next_state is None
    assert _traces(review, "quotation")["modification_after_approval"].outcome == "unmodeled"
    assert review.coverage == "partial" and review.scenarios_evaluated == 7


def test_uses_reviewed_policy_distinguishes_unknown_conflict_and_explicit_prohibition():
    preferred = _refund_rule(True, modality="preference")
    allowed, prohibited = _refund_rule(True), _refund_rule(False)
    cases = [([], "missing_policy", set()), ([preferred], "missing_policy", set()),
             ([allowed], "executed", set(allowed.expression.evidence_ids)),
             ([prohibited], "blocked", set(prohibited.expression.evidence_ids)),
             ([allowed, prohibited], "conflicting_policy", {*allowed.expression.evidence_ids, *prohibited.expression.evidence_ids})]
    for rules, expected, evidence in cases:
        refund = _traces(explore_workflows({"payment_refund"}, rules), "payment_refund")["refund_after_payment"]
        assert refund.outcome == expected
        assert set(refund.policy_evidence_ids) == evidence
        assert refund.steps[0].next_state == "paid"
        assert refund.steps[-1].next_state == ("refunded" if expected == "executed" else None)


def test_limits_and_reuses_only_unchanged_workflows():
    active = {"appointment_booking", "payment_refund"}
    before = explore_workflows(active, [])
    rule = _refund_rule(False)
    current = explore_workflows(active, [rule], previous=before)
    fresh = explore_workflows(active, [rule])
    assert current.workflows == fresh.workflows
    assert current.reused_workflows == 1 and current.scenarios_rerun < current.scenarios_evaluated
    assert current.workflows["appointment_booking"] == before.workflows["appointment_booking"]
    for limits, expected in [(ExplorationLimits(depth=1), "depth"), (ExplorationLimits(states=1), "states"),
                             (ExplorationLimits(scenarios=1), "scenarios"), (ExplorationLimits(milliseconds=0), "time")]:
        limited = explore_workflows({"payment_refund"}, [rule], limits=limits)
        assert limited.coverage == "partial"
        assert expected in limited.workflows["payment_refund"].stop_reasons


def test_same_state_with_different_runtime_values_remains_reachable(monkeypatch):
    catalog = load_workflow_templates()
    quote = next(template for template in catalog.templates if template.id == "quotation")
    incomplete = Transition(from_state="requested", to_state="issued", actor="staff", event="issue_draft",
                            effects={"quotation.quote_ready": False})
    changed = quote.model_copy(update={"transitions": (incomplete, *quote.transitions)})
    monkeypatch.setattr(workflow_scenarios, "load_workflow_templates",
                        lambda: TemplateCatalog.model_construct(version=1, templates=(changed,)))
    monkeypatch.setattr(workflow_scenarios, "load_workflow_probes", lambda: ProbeCatalog(
        version=1, workflows={"quotation": (WorkflowProbe(id="approve_quote", state="issued", event="approve_quote"),)}))
    trace = _traces(explore_workflows({"quotation"}, []), "quotation")["approve_quote"]
    assert trace.outcome == "executed" and trace.steps[0].event == "issue_quote"


def test_joint_trace_proves_required_order_and_excludes_inactive_dependencies():
    active = {"checkout", "inventory", "delivery"}
    report = explore_workflows(active, []).cross_workflow
    assert report.candidate_cycles == ()
    assert all(outcome.outcome == "reachable" for outcome in report.links)
    steps = [step.event for step in report.links[-1].steps]
    assert steps.index("reserve_stock") < steps.index("submit_order") < steps.index("schedule_delivery")
    shipping_without_checkout = explore_workflows({"delivery"}, [])
    assert shipping_without_checkout.cross_workflow is None


def test_paid_subscription_uses_reviewed_renewal_and_pause_policies():
    active = {"subscription"}
    unknown = _traces(explore_workflows(active, []), "subscription")
    assert unknown["automatic_renewal"].outcome == "missing_policy"
    assert unknown["pause_plan"].outcome == "missing_policy"

    auto = _policy_rule("subscription", "auto_renew", True)
    pause = _policy_rule("subscription", "pause_allowed", True)
    traces = _traces(explore_workflows(active, [auto, pause]), "subscription")
    assert traces["automatic_renewal"].policy_evidence_ids == auto.expression.evidence_ids
    assert traces["manual_renewal"].outcome == "blocked"
    assert traces["renewal_success"].steps[-1].next_state == "active"
    assert [step.next_state for step in traces["renewal_payment_failure"].steps] == [
        "active", "renewal_pending", "delinquent",
    ]
    assert [step.next_state for step in traces["resume_plan"].steps] == ["active", "paused", "active"]
    assert traces["cancellation"].steps[-1].next_state == "canceled"

    manual = _policy_rule("subscription", "auto_renew", False)
    traces = _traces(explore_workflows(active, [manual]), "subscription")
    assert traces["automatic_renewal"].outcome == "blocked"
    assert traces["manual_renewal"].steps[-1].next_state == "renewal_pending"


def test_rental_overlap_and_overdue_closeout():
    active = {"equipment_rental"}
    traces = _traces(explore_workflows(active, []), "equipment_rental")
    assert traces["reservation_success"].steps[-1].next_state == "reserved"
    assert traces["reservation_overlap"].outcome == "blocked"
    assert traces["overlap_declined"].steps[-1].next_state == "unavailable"
    assert traces["return_on_time"].steps[-1].next_state == "returned"
    late = traces["late_return"]
    assert late.outcome == "missing_policy"
    assert [step.next_state for step in late.steps[:-1]] == ["reserved", "checked_out", "overdue", "late_returned"]

    no_fee = _policy_rule("equipment_rental", "late_fee_applies", False)
    traces = _traces(explore_workflows(active, [no_fee]), "equipment_rental")
    assert traces["late_return"].outcome == "blocked"
    assert traces["late_return_without_fee"].steps[-1].next_state == "returned"
    assert traces["late_return_without_fee"].policy_evidence_ids == no_fee.expression.evidence_ids


def test_production_requires_materials_and_honors_handoff_policy():
    active = {"production_management"}
    traces = _traces(explore_workflows(active, []), "production_management")
    assert traces["prerequisites_missing"].outcome == "blocked"
    assert traces["cancellation"].steps[-1].next_state == "canceled"
    assert traces["cancellation_after_start"].steps[-1].next_state == "canceled"
    assert traces["handoff_with_signoff"].outcome == "missing_policy"

    signoff = _policy_rule("production_management", "handoff_signoff_required", True)
    traces = _traces(explore_workflows(active, [signoff]), "production_management")
    assert traces["handoff_without_signoff"].outcome == "blocked"
    assert [step.next_state for step in traces["signed_handoff"].steps] == [
        "queued", "in_production", "completed", "awaiting_signoff", "approved", "handed_off",
    ]
    assert traces["handoff_with_signoff"].policy_evidence_ids == signoff.expression.evidence_ids


@pytest.mark.parametrize(("workflow", "dependency", "required_event", "dependent_event"), [
    ("subscription", "payment_refund", "capture_payment", "activate_plan"),
    ("equipment_rental", "inventory", "reserve_stock", "reserve_equipment"),
    ("production_management", "checkout", "submit_order", "queue_job"),
])
def test_follow_on_workflow_prerequisite_witnesses(workflow, dependency, required_event, dependent_event):
    assert explore_workflows({workflow}, []).cross_workflow is None
    all_workflows = {template.id for template in load_workflow_templates().templates}
    cross = explore_workflows(all_workflows, []).cross_workflow
    assert cross is not None and not cross.stop_reasons
    link = next(result for result in cross.links if result.link.workflow_id == workflow)
    assert link.outcome == "reachable" and link.link.requires_workflow == dependency
    assert (dependency, required_event) in [(step.workflow_id, step.event) for step in link.steps[:-1]]
    assert (link.steps[-1].workflow_id, link.steps[-1].event) == (workflow, dependent_event)


@pytest.mark.parametrize(("text", "workflow", "decision_id", "scenario", "answer"), [
    ("Customers can buy paid subscriptions.", "subscription", "paid_plan_validity", "automatic_renewal",
     "Renew each plan monthly until the customer cancels."),
    ("Customers can book equipment rentals.", "equipment_rental", "rental_late_return", "late_return",
     "Charge customers a fee for overdue returns."),
    ("Staff need production tracking.", "production_management", "production_handoff", "handoff_with_signoff",
     "Require the client's sign-off before handoff."),
])
def test_follow_on_templates_activate_from_confirmed_evidence_and_queue_doubts(
    monkeypatch, text, workflow, decision_id, scenario, answer,
):
    pytest.importorskip("spacy")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    monkeypatch.setattr(review_service, "_post_primary_provider", lambda *args, **kwargs: None)
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    engine = create_engine(url or "sqlite://")
    if not url:
        Base.metadata.create_all(engine)
    with session_scope(engine) as session:
        project = create_project(session, "test-owner")
        source = add_source(session, project.id, text)
        apply_extraction(session, project.id, source.id, ExtractionResult(objective=None, domain=None, items=[
            ExtractedItem(text=text, status=ProposedStatus.CONFIRMED,
                          evidence=TextEvidence(start=0, end=len(text), quote=text), support_note="Explicit client scope"),
        ]), expected_project_version=1)

    run = review_service.run_freelancer_review(engine, project.id, 2)
    saved = SimulationResult.model_validate(run.result_json)
    finding = next(finding for finding in saved.findings if finding.decision_id == decision_id)
    assert finding.scenario_trace_id == f"{workflow}.{scenario}"
    assert set(finding.evidence_ids) == set(saved.workflow_scenarios.workflows[workflow].scope_evidence_ids)

    with session_scope(engine) as session:
        questions = schedule_secondary(session, project.id, expected_project_version=2)
        question = next(q for q in questions if q.planning_metadata.get("scenario_trace_id") == finding.scenario_trace_id)
        assert len(questions) <= 3
        submit_answer(session, project.id, question.id, answer, "answer-follow-on", expected_project_version=3)
        clauses = inventory_clauses(confirmed_features(session, project.id))
        clause = next(clause for clause in clauses if clause.text == answer)
        assert workflow in clause.candidates


def test_dependency_cycle_needs_a_reachability_witness(monkeypatch):
    template = load_workflow_templates().templates[0]
    base_edges = (Transition(from_state="new", to_state="ready", actor="staff", event="start"),
                  Transition(from_state="ready", to_state="done", actor="staff", event="finish"))
    templates = tuple(template.model_copy(update={"id": key, "initial": "new", "terminal": ("done",), "fields": (),
                                                   "transitions": base_edges}) for key in ("first", "second"))
    monkeypatch.setattr(workflow_scenarios, "load_workflow_templates",
                        lambda: TemplateCatalog.model_construct(version=1, templates=templates))

    def probe(states):
        catalog = ProbeCatalog(version=1, workflows={key: () for key in ("first", "second")}, links=(
            WorkflowLink(workflow_id="first", event="finish", requires_workflow="second", states=states),
            WorkflowLink(workflow_id="second", event="finish", requires_workflow="first", states=states),
        ))
        monkeypatch.setattr(workflow_scenarios, "load_workflow_probes", lambda: catalog)
        return explore_workflows({"first", "second"}, []).cross_workflow

    harmless = probe(("ready", "done"))
    assert harmless.candidate_cycles == (("first", "second"),)
    assert all(link.outcome == "reachable" for link in harmless.links)
    blocked = probe(("done",))
    assert blocked.candidate_cycles == harmless.candidate_cycles
    assert all(link.outcome == "blocked_in_probe" for link in blocked.links)


def test_virtual_freelancer_links_refund_trace_to_existing_secondary_question(monkeypatch):
    pytest.importorskip("spacy")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_WORKING_MEMORY_URL", os.getenv("BRIEFREADY_TEST_REDIS_URL", ""))
    monkeypatch.setattr(review_service, "_post_primary_provider", lambda *args, **kwargs: None)
    url = os.getenv("BRIEFREADY_TEST_POSTGRES_URL")
    engine = create_engine(url or "sqlite://")
    if not url:
        Base.metadata.create_all(engine)
    text = "Customers must use online payment at checkout."
    with session_scope(engine) as session:
        project = create_project(session, "test-owner")
        source = add_source(session, project.id, text)
        requirement, = apply_extraction(session, project.id, source.id, ExtractionResult(objective=None, domain=None, items=[ExtractedItem(
            text=text, status=ProposedStatus.CONFIRMED, evidence=TextEvidence(start=0, end=len(text), quote=text),
            support_note="Client specified online payment", decision_ids=["payment_method"],
            resolved_decision_ids=["payment_method"],
        )]), expected_project_version=1)
    run = review_service.run_freelancer_review(engine, project.id, 2)
    saved = SimulationResult.model_validate(run.result_json)
    refund = next(finding for finding in saved.findings if finding.decision_id == "refund_policy")
    assert refund.scenario_trace_id == "payment_refund.refund_after_payment"
    assert saved.workflow_scenarios.workflows["payment_refund"].scope_evidence_ids
    memory_pending = project_memory(engine, project.id, 2)
    with session_scope(engine) as session:
        doubt = session.scalar(select(WorkflowDoubtRecord).where(
            WorkflowDoubtRecord.project_id == project.id, WorkflowDoubtRecord.decision_id == "refund_policy",
        ))
        assert doubt.state == "pending" and doubt.source_revision == 2 and doubt.simulation_id == run.id
        original_doubt_id = doubt.id
        assert any(candidate.id == doubt.id and candidate.question_id is None for candidate in memory_pending.doubts)
        revise_requirement(session, project.id, requirement.id, new_text=text,
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
        assert doubt.state == "stale"
    revised = review_service.run_freelancer_review(engine, project.id, 3)
    with session_scope(engine) as session:
        doubt = session.get(WorkflowDoubtRecord, original_doubt_id)
        assert doubt.state == "pending" and doubt.source_revision == 3 and doubt.simulation_id == revised.id
    with pytest.raises(RuntimeError, match="rollback claim"):
        with session_scope(engine) as session:
            schedule_secondary(session, project.id, expected_project_version=3)
            raise RuntimeError("rollback claim")
    with session_scope(engine) as session:
        assert session.get(WorkflowDoubtRecord, original_doubt_id).state == "pending"
        questions = schedule_secondary(session, project.id, expected_project_version=3)
        assert len(questions) <= 3
        question = next(q for q in questions if q.planning_metadata.get("scenario_trace_id") == refund.scenario_trace_id)
        assert question.planning_metadata["workflow_doubt_id"] == str(original_doubt_id)
        doubt = session.get(WorkflowDoubtRecord, original_doubt_id)
        assert doubt.state == "claimed" and doubt.question_id == question.id
    memory_claim = project_memory(engine, project.id, 4)
    assert any(candidate.id == original_doubt_id and candidate.question_id == question.id for candidate in memory_claim.doubts)
    assert project_memory(engine, project.id, 4) == memory_claim
    with session_scope(engine) as session:
        submit_answer(session, project.id, question.id, "Refund within 14 days.", "confirm-refund", expected_project_version=4)
        doubt = session.get(WorkflowDoubtRecord, original_doubt_id)
        assert doubt.state == "resolved"
    assert all(candidate.id != original_doubt_id for candidate in project_memory(engine, project.id, 5).doubts)


def test_opt_in_novel_workflow_review_is_saved_without_scheduling_its_question(monkeypatch):
    pytest.importorskip("spacy")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_NOVEL_WORKFLOW_ENABLED", "true")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    text = "Customers must use online payment at checkout."
    question = "Should the store combine identical orders placed within one minute?"

    class NovelProvider:
        calls = 0

        def generate(self, prompt, schema, *, reasoning=False):
            self.calls += 1
            assert schema is NovelWorkflowProposal and reasoning
            context = json.loads(prompt.rsplit("\n", 1)[1])
            evidence, = context["workflows"]["checkout"]["evidence_ids"]
            return NovelWorkflowProposal(candidates=[NovelWorkflowScenario(
                workflow_ids=["checkout"], required_capabilities=["checkout"], evidence_ids=[evidence],
                trigger_evidence_id=evidence, trigger_quote="online payment at checkout", owner="client",
                scenario="A shopper places two identical orders after a delay in the original response.",
                missing_decision="Reconcile duplicate orders", question=question,
                applicability="The confirmed order flow includes checkout with online payment.",
            )])

    provider = NovelProvider()
    monkeypatch.setattr(review_service, "_post_primary_provider", lambda stage, **kwargs:
                        provider if stage == "novel_workflow_discovery" else None)
    with session_scope(engine) as session:
        project_id = create_project(session, "test-owner").id
        source = add_source(session, project_id, text)
        apply_extraction(session, project_id, source.id, ExtractionResult(objective=None, domain=None, items=[ExtractedItem(
            text=text, status=ProposedStatus.CONFIRMED, evidence=TextEvidence(start=0, end=len(text), quote=text),
            support_note="Client specified online payment", decision_ids=["payment_method"],
            resolved_decision_ids=["payment_method"],
        )]), expected_project_version=1)
    saved = review_service.run_freelancer_review(engine, project_id, 2)
    result = SimulationResult.model_validate(saved.result_json)
    assert [candidate.question for candidate in result.novel_workflow_review.candidates] == [question]
    assert all(finding.question != question for finding in result.findings)
    assert review_service.run_freelancer_review(engine, project_id, 2).id == saved.id
    assert provider.calls == 1
    with session_scope(engine) as session:
        assert all(row.prompt != question for row in schedule_secondary(session, project_id, expected_project_version=2))
