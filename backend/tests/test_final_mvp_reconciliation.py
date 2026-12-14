"""Synthetic regressions for the audited post-primary failure shapes."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from briefready.api import projects
from briefready.answer_facts import extract_answer_facts
from briefready.brief_synthesis import EvidenceRepair, fallback_document, render_document
from briefready.brief_store import current_brief_contents, project_brief_context
from briefready.db import Base, session_scope
from briefready.decision_coverage import catalog_coverage, refresh_recorded_decisions
from briefready.extraction_store import apply_review_repairs
from briefready.models import DecisionRecord, EvidenceRecord, RequirementRecord, RequirementRevisionRecord
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.question_forms import QuestionFormSchema
from briefready.security import hash_token
from briefready.primary_state import empty_dialogue
from briefready.workflow_status import workflow_status
from briefready.review_service import run_freelancer_review
from briefready.errors import ModelUnavailableError
from briefready.repository import ConflictError
from briefready.workflow_execution import claim_stage, finish_stage
from briefready.dependency_graph import load_dependency_graph, traverse
from briefready.dependency_graph import DecisionImpact
from briefready.freelancer_v3 import priority_score


@pytest.fixture
def project_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        yield session, create_project(session, "owner-hash")


def add_fact(session, project, source, quote, *, status="confirmed", **metadata):
    fact = RequirementRecord(project_id=project.id, text=quote, status=status, origin="explicit_requirement",
                             version=1, decision_coverage={"requirement_version": 1, **metadata})
    session.add(fact)
    session.flush()
    start = source.raw_text.index(quote)
    session.add(EvidenceRecord(requirement_id=fact.id, requirement_version=1, source_id=source.id,
                               start_offset=start, end_offset=start + len(quote), quote=quote))
    return fact


@pytest.mark.parametrize("conflicts", [0, 1, 2])
def test_workflow_status_endpoint_retries_revision_conflict(monkeypatch, conflicts):
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    with session_scope(db) as session:
        project = create_project(session, hash_token("test-owner"))
        project_id = project.id
        version = project.version

    sessions = []

    def read_status(session, current_id):
        sessions.append(session)
        if len(sessions) <= conflicts:
            raise ConflictError("Project changed while loading evidence; refresh and retry")
        return workflow_status(session, current_id)

    monkeypatch.setattr(projects, "engine", lambda: db)
    monkeypatch.setattr(projects, "workflow_status", read_status)
    if conflicts == 2:
        with pytest.raises(HTTPException) as error:
            projects.read_workflow_status(project_id, "Bearer test-owner")
        assert error.value.status_code == 409
    else:
        result = projects.read_workflow_status(project_id, "Bearer test-owner")
        assert result.project_id == project_id
        assert result.project_version == version
    assert len(sessions) == len(set(sessions)) == min(conflicts + 1, 2)


def test_reviewed_aspects_collectively_resolve_a_parent(project_session):
    session, project = project_session
    parent = "primary_slot:catalogue"
    question = add_question(session, project.id, "Catalogue", "How will the catalogue work?", rule_id=parent)
    question.state = "answered"
    decision = session.get(DecisionRecord, question.decision_id)
    decision.state = "deferred"
    facts = {"offerings": "Offer prints and frames.", "options": "Prints come in two sizes.",
             "maintenance": "The owner updates stock weekly."}
    source = add_source(session, project.id, " ".join(facts.values()))
    for aspect, quote in facts.items():
        add_fact(session, project, source, quote, conditional=aspect == "maintenance",
                 reviewed_aspects=[{"decision_id": parent, "aspect_id": aspect}])
    refresh_recorded_decisions(session, project.id, {parent})
    assert decision.state == "deferred"
    assert len(catalog_coverage(session, project.id).unresolved_aspects[parent]) == 1

    final = add_fact(session, project, source, facts["maintenance"],
                     reviewed_aspects=[{"decision_id": parent, "aspect_id": "maintenance"}])
    refresh_recorded_decisions(session, project.id, {parent})
    assert decision.state == "answered"
    assert len(catalog_coverage(session, project.id).resolved[parent]) == 3
    final.decision_coverage = {**final.decision_coverage, "superseded": True}
    refresh_recorded_decisions(session, project.id, {parent})
    assert decision.state == "deferred"
    assert question.state == "answered"


def test_review_repairs_retire_only_fully_replaced_source_evidence(project_session):
    session, project = project_session
    rule = "shipping_exceptions"
    question = add_question(session, project.id, "Shipping policy", "Any delivery exceptions?", rule_id=rule)
    question.state = "deferred"
    decision = session.get(DecisionRecord, question.decision_id)
    decision.state = "deferred"
    source = add_source(session, project.id, "Courier orders cost £8. Rural delivery needs a second address check.")
    price = add_fact(session, project, source, "Courier orders cost £8.", status="unclear",
                     review_pending=True, links={rule: "uncertain"})
    address = add_fact(session, project, source, "Rural delivery needs a second address check.", status="unclear",
                       review_pending=True, links={rule: "uncertain"})
    context = SimpleNamespace(conversation=[{"id": str(source.id), "type": "source", "text": source.raw_text}],
                              decisions=[{"id": rule}], findings=[], resolved=set())
    repair = EvidenceRepair(message_id=str(source.id), quote=price.text, statement="Charge £8 for courier orders.",
                            decision_ids=[rule])
    version = apply_review_repairs(session, project.id, project.version, [repair], context)
    assert price.decision_coverage["superseded"] and price.version == 2
    assert address.version == 1 and decision.state == "deferred"
    assert apply_review_repairs(session, project.id, version, [repair], context) == version
    second = EvidenceRepair(message_id=str(source.id), quote=address.text, statement=address.text,
                            decision_ids=[rule])
    apply_review_repairs(session, project.id, version, [second], context)
    assert decision.state == "answered" and address.version == 2
    assert len(session.scalars(select(RequirementRevisionRecord)).all()) == 2
    assert len(session.scalars(select(EvidenceRecord)).all()) == 4


def test_outstanding_decisions_label_only_the_unresolved_aspect(project_session):
    session, project = project_session
    project.primary_dialogue = empty_dialogue()
    parent = "primary_slot:scope_boundaries"
    question = add_question(session, project.id, parent, "What is available at launch?", rule_id=parent)
    decision = session.get(DecisionRecord, question.decision_id)
    decision.state = "deferred"
    question.state = "answered"
    source = add_source(session, project.id, "Publish the portfolio at launch. Handle orders manually until phase two.")
    add_fact(session, project, source, "Publish the portfolio at launch.",
             reviewed_aspects=[{"decision_id": parent, "aspect_id": "launch"}])
    pending = project_brief_context(session, project.id).pending
    assert parent in pending and "manual, deferred, excluded" in pending[parent]
    assert "primary_slot" not in current_brief_contents(session, project.id)[0]
    add_fact(session, project, source, "Handle orders manually until phase two.",
             reviewed_aspects=[{"decision_id": parent, "aspect_id": "outside_launch"}])
    assert parent not in project_brief_context(session, project.id).pending


def test_evidence_read_queries_do_not_scale_with_fact_count(project_session):
    session, project = project_session
    source = add_source(session, project.id, "Show case studies and team biographies.")
    add_fact(session, project, source, "Show case studies and team biographies.")
    operations = (catalog_coverage, project_brief_context, workflow_status)

    def count_reads(operation):
        statements = []

        def record(*_):
            statements.append(1)

        event.listen(session.bind, "before_cursor_execute", record)
        try:
            operation(session, project.id)
            return len(statements)
        finally:
            event.remove(session.bind, "before_cursor_execute", record)

    session.flush()
    first = [count_reads(operation) for operation in operations]
    for _ in range(79):
        add_fact(session, project, source, "Show case studies and team biographies.")
    session.flush()
    enlarged = [count_reads(operation) for operation in operations]
    assert first == enlarged == [8, 9, 9]


def test_exhausted_adaptive_round_refreshes_without_repeat_model_discovery(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("BRIEFREADY_NOVEL_WORKFLOW_ENABLED", "false")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    model_requests = []

    def unavailable(**kwargs):
        model_requests.append("model")
        raise ModelUnavailableError("fixture outage")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", unavailable)
    with Session(engine) as session, session.begin():
        project = create_project(session, "hash")
        project.primary_dialogue = {**empty_dialogue(), "compilation": {"status": "complete"}}
        source = add_source(session, project.id, "Customers must be able to book an appointment.")
        add_fact(session, project, source, source.raw_text)
        project_id = project.id
    first = run_freelancer_review(engine, project_id, 1)
    with Session(engine) as session, session.begin():
        project = session.get(type(project), project_id)
        project.secondary_rounds_used = 1
        project.version += 1
    updated = run_freelancer_review(engine, project_id, 2)
    assert updated.id != first.id and model_requests == ["model"]
    assert updated.result_json["diagnostics"]["unchanged_inputs_reused"] == 1
    with Session(engine) as session, session.begin():
        project = session.get(type(project), project_id)
        source = add_source(session, project.id, "Customers must also be able to check out on the site.")
        add_fact(session, project, source, source.raw_text)
        project.version += 1
    changed = run_freelancer_review(engine, project_id, 3)
    assert "incremental_refresh" not in changed.result_json["diagnostics"]
    assert model_requests == ["model", "model"]


def test_stage_lease_blocks_duplicate_work_and_allows_bounded_recovery():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        project_id = create_project(session, "hash").id
    lease = claim_stage(engine, project_id, 1, "run_simulation", "a")
    with pytest.raises(ConflictError, match="already running"):
        claim_stage(engine, project_id, 1, "run_simulation", "a")
    finish_stage(engine, lease, error=ModelUnavailableError("fixture timeout"))
    retry = claim_stage(engine, project_id, 1, "run_simulation", "a")
    assert retry != lease
    finish_stage(engine, lease)
    finish_stage(engine, retry)
    assert claim_stage(engine, project_id, 1, "run_simulation", "a") is None


def test_paid_plan_lifecycle_and_prepaid_pause_have_distinct_prerequisites():
    def paths(capabilities):
        return {visit.node.id for visit in traverse(capabilities, {})}

    assert load_dependency_graph().version == 4
    assert "subscription_lifecycle" in paths({"subscriptions"})
    assert "paid_plan_reversal" not in paths({"subscriptions"})
    assert "pause_entitlement" not in paths({"paid_subscription", "subscription_pause"})
    prepaid = paths({"paid_subscription", "subscription_pause", "prepaid_entitlement", "capacity_reservation"})
    assert {"pause_entitlement", "pause_cutoff", "prepaid_usage", "capacity_exhaustion"} <= prepaid
    assert "recurring_charge_failure" not in prepaid
    assert "recurring_charge_failure" in paths({"paid_subscription", "recurring_billing"})


def test_operational_impact_changes_rank():
    assert priority_score(DecisionImpact(operational=5), 1) > priority_score(DecisionImpact(operational=1), 1)


def test_evidenced_business_identity_supplies_title_without_decision_link(project_session):
    session, project = project_session
    source = add_source(session, project.id, "The business is Red Door Studio. The business is also called Green Door.")
    add_fact(session, project, source, "The business is Red Door Studio.",
             kind="metadata", fact_key="business_name", value="Red Door Studio")
    assert project_brief_context(session, project.id).title == "Red Door Studio Website"
    add_fact(session, project, source, "The business is also called Green Door.",
             kind="metadata", fact_key="business_name", value="Green Door")
    assert project_brief_context(session, project.id).title == "Website Project"


def test_fallback_groups_typed_constraints_and_preserves_condition(project_session):
    session, project = project_session
    source = add_source(session, project.id, "Budget is 400. Delivery covers Riverside. Evening appointments depend on staffing.")
    add_fact(session, project, source, "Budget is 400.", kind="constraint", fact_key="budget")
    add_fact(session, project, source, "Delivery covers Riverside.", kind="constraint", fact_key="delivery_regions")
    add_fact(session, project, source, "Evening appointments depend on staffing.", kind="preference", conditional=True)
    context = project_brief_context(session, project.id)
    draft = fallback_document(context)
    assert [section.title for section in draft.sections] == ["Order Fulfilment", "Operational Constraints", "Budget and Timeline"]
    assert "Evening appointments depend on staffing" in render_document(draft)
    assert "Conditional preference:" not in render_document(draft)


@pytest.mark.parametrize(("alternative", "decision_state"), [
    ("reschedule the customer's approval", "deferred"),
    ("reschedule the booking with customer approval", "answered"),
])
def test_mechanic_answer_preserves_clear_options_and_requires_clear_customer_approval(project_session, alternative, decision_state):
    session, project = project_session
    question = add_question(session, project.id, "Technician allocation", "What happens if a technician cannot attend?",
                            phase="secondary", rule_id="technician_allocation", form=QuestionFormSchema(kind="long_text"))
    answer = ("If no qualified technician is available, customers must be offered alternative time slots. "
              f"If an assigned technician becomes unavailable, the manager should reassign another qualified technician or {alternative}.")
    submit_answer(session, project.id, question.id, answer, "mechanic-answer", expected_project_version=project.version)
    assert question.state == decision_state
    context = project_brief_context(session, project.id)
    markdown = render_document(fallback_document(context))
    assert "offered alternative time slots" in markdown
    if decision_state == "deferred":
        assert "may reassign another qualified technician" in markdown
        assert "customer approval is required" not in markdown
        assert any(alternative in row["text"] for row in context.unconfirmed)
        assert "technician_allocation" in context.pending
    else:
        assert "should either reassign another qualified technician or use the rescheduling option" in markdown
        assert "customer approval is required if the manager chooses to reschedule" in markdown


def test_inspection_fee_rules_remain_atomic_evidenced_and_reach_brief(project_session):
    session, project = project_session
    question = add_question(session, project.id, "Inspection quote", "How is the inspection fee handled?",
                            phase="secondary", rule_id="inspection_quote_workflow", form=QuestionFormSchema(kind="long_text"))
    decline = "The inspection fee is non-refundable if the customer declines the quote."
    approval = ("If approved, the inspection fee is deducted from the total repair cost, "
                "and an online payment link is generated for the remaining amount.")
    assert not any(fact.key for fact in extract_answer_facts(approval))
    raw = f"{decline} {approval}"
    submit_answer(session, project.id, question.id, raw, "inspection-answer", expected_project_version=project.version)
    assert question.state == "answered"
    context = project_brief_context(session, project.id)
    assert len(context.facts) == 3
    assert {fact["metadata"]["fact_key"] for fact in context.facts.values()} == {
        "inspection_fee_declined", "inspection_fee_credit", "inspection_fee_balance_link",
    }
    assert all(raw[span["start"]:span["end"]] == span["quote"]
               for fact in context.facts.values() for span in fact["evidence"])
    markdown = render_document(fallback_document(context))
    assert r"non\-refundable" in markdown
    assert "deduct the inspection fee from the total repair cost" in markdown
    assert "generate an online payment link for the remaining amount" in markdown


def test_fallback_keeps_mandatory_availability_gate_out_of_preference_label(project_session):
    session, project = project_session
    rule = "Pickup bookings require confirmation based on driver availability."
    source = add_source(session, project.id, rule)
    add_fact(session, project, source, rule, kind="requirement", conditional=True)
    markdown = render_document(fallback_document(project_brief_context(session, project.id)))
    assert "Pickup bookings require confirmation based on driver availability" in markdown
    assert "Conditional preference" not in markdown
