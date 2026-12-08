import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from briefready.brief_store import current_brief_contents
from briefready.contracts import RequirementStatus
from briefready.decision_coverage import catalog_coverage
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.errors import ModelOutputError
from briefready.models import DecisionRecord, EvidenceRecord, ProjectRecord, RequirementRecord, SourceRecord
from briefready.question_service import explain_primary_questions, plan_primary_questions, preview_primary_questions
from briefready.repository import create_project, add_source, submit_answer
from briefready.repository import add_question
from briefready.requirement_review import revise_requirement
from briefready.simulation_store import prior_decision_ids, graph_decisions


@pytest.fixture
def session():
    from briefready.db import Base
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        yield session


def seed(session, text="A product catalog with WhatsApp only. I will supply product photos."):
    project = create_project(session, "test-hash")
    source = add_source(session, project.id, text)
    row = RequirementRecord(project_id=project.id, text=text, status="confirmed",
        origin="explicit_requirement", support_note="Labeled fixture", version=1)
    session.add(row)
    session.flush()
    session.add(EvidenceRecord(requirement_id=row.id, requirement_version=1, source_id=source.id,
        start_offset=0, end_offset=len(text), quote=text))
    session.flush()
    return project, source, row


def test_stated_photos_are_not_repeated_and_planning_is_read_only(session):
    project, source, row = seed(session)
    before = session.scalar(select(func.count(DecisionRecord.id)))
    plan = explain_primary_questions(session, project.id, expected_project_version=1)
    assert "product_photos" in plan.coverage.resolved
    assert next(item for item in plan.candidates if item.rule_id == "product_photos").eligibility == "resolved"
    assert next(item for item in plan.candidates if item.rule_id == "payment_method").eligibility in {"inactive_scope", "excluded_scope"}
    assert session.scalar(select(func.count(DecisionRecord.id))) == before
    assert project.version == 1


def test_partial_photo_answer_does_not_resolve_all_product_content(session):
    project, _, _ = seed(session)
    coverage = catalog_coverage(session, project.id)
    assert "product_photos" in coverage.resolved
    assert "product_content" not in coverage.resolved and "content_owner" not in coverage.resolved


def test_coverage_requires_current_project_evidence(session):
    project, source, row = seed(session)
    row.decision_coverage = {"requirement_version": 1, "links": {"target_audience": "resolved"}}
    assert "target_audience" in catalog_coverage(session, project.id).resolved
    row.version = 2
    session.flush()
    assert "target_audience" not in catalog_coverage(session, project.id).resolved
    row.version = 1
    source.raw_text = "Changed source"
    session.flush()
    assert "target_audience" not in catalog_coverage(session, project.id).resolved


def test_cross_project_evidence_cannot_resolve_a_decision(session):
    project, _, row = seed(session)
    other = create_project(session, "other-hash")
    foreign = add_source(session, other.id, row.text)
    span = session.scalar(select(EvidenceRecord).where(EvidenceRecord.requirement_id == row.id))
    span.source_id = foreign.id
    session.flush()
    assert not catalog_coverage(session, project.id).resolved


def test_uncertain_mapping_overrides_resolved_and_owner_edit_clears_mapping(session):
    project, _, row = seed(session)
    row.decision_coverage = {"requirement_version": 1, "links": {"target_audience": "resolved"}}
    uncertain = RequirementRecord(project_id=project.id, text="Maybe wholesalers", status="unclear",
        origin="explicit_requirement", version=1,
        decision_coverage={"requirement_version": 1, "links": {"target_audience": "uncertain"}})
    session.add(uncertain)
    session.flush()
    assert "target_audience" not in catalog_coverage(session, project.id).resolved
    revise_requirement(session, project.id, row.id, new_text="A catalog", new_status=RequirementStatus.CONFIRMED,
        expected_requirement_version=1, confirm_as_client=True)
    assert row.decision_coverage == {}


def test_twelve_question_budget_preserves_unasked_gaps_in_draft(session):
    project, _, _ = seed(session)
    asked = 0
    while True:
        questions = plan_primary_questions(session, project.id, expected_project_version=project.version)
        if not questions:
            break
        assert len(questions) <= 3
        assert preview_primary_questions(session, project.id, expected_project_version=project.version)[0] == []
        for question in questions:
            assert question.planning_metadata["catalog_version"] == 4
            assert "components" in question.planning_metadata["selection"]
            submit_answer(session, project.id, question.id, "Not sure", str(uuid4()),
                          expected_project_version=project.version)
            asked += 1
        assert asked <= 18
    assert asked == 18
    plan = explain_primary_questions(session, project.id, expected_project_version=project.version)
    assert plan.stop_reason == "question_budget_reached"
    assert plan.questions_asked == 12 and plan.profile_questions_asked == 6
    text, incomplete = current_brief_contents(session, project.id)
    assert incomplete and "## Items to Confirm" not in text and "## Open Decisions" not in text


def test_answers_unlock_only_applicable_dependencies(session):
    project, _, _ = seed(session, "Customers use on-site checkout to place orders.")
    # Basic client details have their own allowance before scope clarification.
    for _ in range(2):
        basic = plan_primary_questions(session, project.id, expected_project_version=project.version)
        for question in basic:
            submit_answer(session, project.id, question.id, "Not sure", str(uuid4()), expected_project_version=project.version)
    questions = plan_primary_questions(session, project.id, expected_project_version=project.version)
    ids = set()
    for question in questions:
        decision = session.get(DecisionRecord, question.decision_id)
        ids.add(decision.rule_id)
        answer = {"fulfillment_method": "Home delivery", "payment_method": "Stripe"}.get(decision.rule_id, "Sell products")
        submit_answer(session, project.id, question.id, answer, str(uuid4()), expected_project_version=project.version)
    assert "fulfillment_method" in ids
    plan = explain_primary_questions(session, project.id, expected_project_version=project.version)
    assert next(row for row in plan.candidates if row.rule_id == "delivery_regions").eligibility == "eligible"
    assert next(row for row in plan.candidates if row.rule_id == "payment_method").eligibility == "resolved"


def test_client_answers_fill_header_without_entering_optional_wording_context(session):
    project, _, _ = seed(session)
    values = {"project_name": "Willow website", "business_name": "Willow & Thread", "client_name": "Avery",
              "client_role": "Owner", "client_contact": "avery@example.test", "delivery_contact": "Example Studio"}
    for _ in range(2):
        questions = plan_primary_questions(session, project.id, expected_project_version=project.version)
        for question in questions:
            decision = session.get(DecisionRecord, question.decision_id)
            submit_answer(session, project.id, question.id, values[decision.rule_id], str(uuid4()),
                expected_project_version=project.version)
    plan = explain_primary_questions(session, project.id, expected_project_version=project.version)
    assert plan.profile_questions_asked == 6 and plan.questions_asked == 0
    assert "avery@example.test" not in " ".join(plan.confirmed_scope)
    text, _ = current_brief_contents(session, project.id)
    assert "Contact: avery@example\\.test" in text
    assert "Client representative: Avery" in text
    assert "client_contact:" not in text and "client_name:" not in text


def test_existing_brief_can_request_new_client_details(session):
    from briefready.brief_store import create_initial_brief_snapshot
    from briefready.workflow_status import workflow_status
    project, _, _ = seed(session)
    create_initial_brief_snapshot(session, project.id, expected_project_version=1)
    assert workflow_status(session, project.id).client_details_ready_to_ask is False
    questions = plan_primary_questions(session, project.id, expected_project_version=project.version, mode="details")
    assert {session.get(DecisionRecord, row.decision_id).rule_id for row in questions} == {
        "project_name", "business_name", "client_name"}
    assert workflow_status(session, project.id).next_action == "answer_primary"


def test_mvp_shortens_initial_conversation_when_order_journey_is_known(session):
    minimal, _, _ = seed(session, "Customers can browse our collection and place orders online. We supply photos.")
    detailed, _, row = seed(session, "Customers use checkout and pay with UPI. Staff manage stock and orders.")
    detailed.draft_objective = "Sell clothes online"
    row.decision_coverage = {"requirement_version": 1, "links": {"ordering_method": "resolved"}}
    first = explain_primary_questions(session, minimal.id, expected_project_version=1, mode="initial")
    ready = explain_primary_questions(session, detailed.id, expected_project_version=1, mode="initial")
    assert [rule.id for rule in first.selected] == ["ordering_method"]
    assert ready.stop_reason == "simulation_ready" and not ready.selected


def test_mvp_compound_order_answer_preserves_atomic_coverage(session):
    project, _, _ = seed(session, "Customers can browse our collection and place orders online.")
    question, = plan_primary_questions(session, project.id, expected_project_version=1, mode="initial")
    answer = ("Customers should browse products, choose their size and colour, add multiple products to their cart, "
              "pay through UPI or cards and receive order tracking updates.")
    submit_answer(session, project.id, question.id, answer, "compound", expected_project_version=project.version)
    coverage = catalog_coverage(session, project.id)
    assert {"product_variants", "cart_behavior", "payment_method"} <= set(coverage.resolved)
    assert not {"ordering_method", "order_notifications"} & set(coverage.resolved)
    text, _ = current_brief_contents(session, project.id)
    assert all(fragment in text for fragment in ("UPI", "cart", "sizes and colours", "tracking"))


def test_mvp_primary_budget_excludes_profile_and_ends_with_incomplete_draft(session):
    project, _, _ = seed(session, "Customers can browse our collection and place orders online.")
    selected_ids = set()
    while True:
        questions = plan_primary_questions(session, project.id, expected_project_version=project.version, mode="initial")
        if not questions:
            break
        question, = questions
        rule_id = session.get(DecisionRecord, question.decision_id).rule_id
        assert rule_id not in selected_ids
        selected_ids.add(rule_id)
        assert len(selected_ids) <= 5
        submit_answer(session, project.id, question.id, "Not sure", str(uuid4()), expected_project_version=project.version)
    plan = explain_primary_questions(session, project.id, expected_project_version=project.version, mode="initial")
    assert plan.questions_asked == 5 and plan.profile_questions_asked == 0
    assert plan.stop_reason == "question_budget_reached"
    assert current_brief_contents(session, project.id)[1]


class Provider:
    def __init__(self, decision_ids, approved_ids):
        self.responses = iter([
            ExtractionProposal(items=[ProposedItem(text="The client supplies photos", status="confirmed",
                quote="I will supply product photos.", decision_ids=decision_ids)]),
            SupportReview(verdicts=[SupportVerdict(item_index=0, outcome="supported", reason="Explicit owner",
                resolved_decision_ids=approved_ids)])])
    def generate(self, *args, **kwargs):
        return next(self.responses)


def test_model_mapping_is_separately_reviewed_and_shared_with_simulation(session):
    project = create_project(session, "hash")
    source = add_source(session, project.id, "I will supply product photos.")
    result = extract_requirements(source.raw_text, Provider(["product_photos"], ["product_photos"]))
    apply_extraction(session, project.id, source.id, result, expected_project_version=1)
    assert "product_photos" in catalog_coverage(session, project.id).resolved
    assert "product_photos" in prior_decision_ids(session, project.id)[0]


def test_related_model_mapping_without_support_does_not_suppress(session):
    project = create_project(session, "hash")
    source = add_source(session, project.id, "I will supply product photos.")
    result = extract_requirements(source.raw_text, Provider(["product_content"], []))
    apply_extraction(session, project.id, source.id, result, expected_project_version=1)
    coverage = catalog_coverage(session, project.id)
    assert "product_content" not in coverage.resolved
    assert "product_content" in coverage.uncertain


def test_explicit_source_payment_coverage_opens_graph_branch(session):
    project, _, row = seed(session, "Customers use on-site checkout. Accept Stripe.")
    row.decision_coverage = {"requirement_version": 1, "links": {"payment_method": "resolved"}}
    decision = graph_decisions(session, project.id)["payment_method"]
    assert decision.state == "answered" and decision.value == "online"


def test_answer_resolves_discovered_gap_without_promoting_gap_to_fact(session):
    project, _, _ = seed(session, "Customers use on-site checkout.")
    gap = RequirementRecord(project_id=project.id, text="Decide payment method", status="missing",
        origin="candidate_gap", version=1, decision_coverage={"requirement_version": 1,
        "links": {"payment_method": "uncertain"}})
    session.add(gap)
    session.flush()
    question = add_question(session, project.id, "payment_method", "How should customers pay?", rule_id="payment_method")
    submit_answer(session, project.id, question.id, "Stripe", "stripe-answer", expected_project_version=1)
    coverage = catalog_coverage(session, project.id)
    assert "payment_method" in coverage.resolved and "payment_method" not in coverage.uncertain
    assert gap.id in coverage.resolved_gap_ids
    assert gap.status == "missing"  # Historical discovery remains unchanged.
    assert graph_decisions(session, project.id)["payment_method"].value == "online"
    assert "Decide payment method" not in current_brief_contents(session, project.id)[0]
    from briefready.quality_store import semantic_inputs
    assert gap.id not in {item.requirement_id for item in semantic_inputs(session, project.id)}


@pytest.mark.parametrize("nominations,approved,expected", [
    (["unknown_id"], [], []),
    (["product_photos"], ["budget"], []),
    (["product_photos", "unknown_id", "product_photos"],
     ["product_photos", "budget", "unknown_id", "product_photos"], ["product_photos"]),
])
def test_invalid_model_links_preserve_evidenced_facts(session, nominations, approved, expected):
    project = create_project(session, "hash")
    source = add_source(session, project.id, "I will supply product photos.")
    result = extract_requirements(source.raw_text, Provider(nominations, approved))
    item = result.items[0]
    assert item.status == "confirmed"
    assert item.evidence.quote == source.raw_text
    assert item.resolved_decision_ids == expected
    rows = apply_extraction(session, project.id, source.id, result, expected_project_version=1)
    assert rows[0].status == "confirmed"
    resolved = catalog_coverage(session, project.id).resolved
    assert "budget" not in resolved and "unknown_id" not in resolved


def test_unsupported_verdict_cannot_approve_a_nominated_decision():
    provider = Provider(["product_photos"], [])
    proposal = next(provider.responses)
    provider.responses = iter([proposal, SupportReview(verdicts=[
        SupportVerdict(item_index=0, outcome="uncertain", reason="Unclear scope",
                       resolved_decision_ids=["product_photos"]),
    ])])
    item = extract_requirements("I will supply product photos.", provider).items[0]
    assert item.status == "unclear"
    assert item.resolved_decision_ids == []


def test_intake_saves_explicit_values_even_when_lite_omits_them(session):
    source_text = (
        "Project title: Northstar Store\nBusiness name: Northstar Goods\n"
        "Client representative: Morgan Bell\nClient role: Owner\n"
        "Brief contact: morgan@example.test\nPrepared for: Cedar Studio\n"
        "Target audience: local families\nBudget: USD 5,000\n"
        "Customers can check out on the website. We will supply product photos."
    )

    class PartialLiteProvider:
        def generate(self, prompt, schema, *, reasoning=False):
            if not reasoning:
                assert "Capture every distinct" in prompt
                return ExtractionProposal(items=[
                    ProposedItem(text="Provide on-site checkout", status="confirmed",
                                 quote="Customers can check out on the website.", decision_ids=["ordering_method"]),
                    ProposedItem(text="Client supplies product photos", status="confirmed",
                                 quote="We will supply product photos.", decision_ids=["product_photos"]),
                ])
            context = json.loads(prompt.split("<support_review_json>\n")[1].split("\n</support_review_json>")[0])
            return SupportReview(verdicts=[
                SupportVerdict(item_index=item["item_index"], outcome="supported", reason="Explicit source",
                               resolved_decision_ids=["ordering_method"] if "ordering_method" in item["decision_ids"] else [])
                for item in context["proposals"]
            ])

    project = create_project(session, "hash")
    source = add_source(session, project.id, source_text)
    result = extract_requirements(source.raw_text, PartialLiteProvider())
    apply_extraction(session, project.id, source.id, result, expected_project_version=1)
    covered = {"project_name", "business_name", "client_name", "client_role", "client_contact",
               "delivery_contact", "target_audience", "budget", "ordering_method", "product_photos"}
    plan = explain_primary_questions(session, project.id, expected_project_version=project.version)
    assert covered <= set(plan.coverage.resolved)
    assert covered.isdisjoint({rule.id for rule in plan.selected})
    assert next(item for item in plan.candidates if item.rule_id == "payment_method").eligibility == "eligible"
    assert "morgan@example.test" not in " ".join(plan.confirmed_scope)
    assert "client_contact" in prior_decision_ids(session, project.id)[0]
    assert source.raw_text == source_text
    brief, _ = current_brief_contents(session, project.id)
    assert "Northstar Store" in brief and "Northstar Goods" in brief


def test_a_related_confirmed_fact_does_not_cancel_an_answer(session):
    project, _, row = seed(session, "The main audience is local families.")
    row.decision_coverage = {"requirement_version": 1, "links": {"target_audience": "resolved"}}
    mention = add_source(session, project.id, "Other visitors may browse without an account.")
    related = RequirementRecord(project_id=project.id, text=mention.raw_text, status="confirmed",
                                support_note="Explicit feature", origin="explicit_requirement",
                                decision_coverage={"requirement_version": 1, "links": {"target_audience": "uncertain"}})
    session.add(related)
    session.flush()
    session.add(EvidenceRecord(requirement_id=related.id, requirement_version=1, source_id=mention.id,
                               start_offset=0, end_offset=len(mention.raw_text), quote=mention.raw_text))
    session.flush()
    assert catalog_coverage(session, project.id).resolved["target_audience"] == [row.id]


def test_conflicting_and_conditional_intake_labels_remain_unresolved(session):
    class NoFactsProvider:
        def generate(self, prompt, schema, *, reasoning=False):
            assert not reasoning
            return ExtractionProposal(items=[])

    project = create_project(session, "hash")
    source = add_source(session, project.id, "Budget: USD 5,000 if approved\nLaunch date: 15 May\nLaunch date: 20 June")
    result = extract_requirements(source.raw_text, NoFactsProvider())
    assert len(result.items) == 3 and all(item.status == "unclear" for item in result.items)
    apply_extraction(session, project.id, source.id, result, expected_project_version=1)
    coverage = catalog_coverage(session, project.id)
    assert {"budget", "timeline"} <= set(coverage.uncertain)
    assert {"budget", "timeline"}.isdisjoint(coverage.resolved)
