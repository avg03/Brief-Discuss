import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from briefready import review_service
from briefready.contracts import RequirementStatus
from briefready.db import Base, session_scope
from briefready.extraction import ExtractedItem, ExtractionResult, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction
from briefready.model_provider import output_schema
from briefready.models import EvidenceRecord, RequirementRecord
from briefready.repository import add_source, create_project
from briefready.requirement_review import revise_requirement
from briefready.simulation import ConfirmedFeature, SimulationEvidence, SimulationResult
from briefready.workflow_clauses import WorkflowClause, inventory_clauses
from briefready.workflow_compilation import RuleProposal, RuleReview, compile_changed_workflows, compile_workflow_batch
from briefready.workflow_rules import (
    Compare, FieldReference, GroundedRule, Junction, LiteralValue, Negation, Truth, evaluate, validate_rule,
)
from briefready.workflow_solver import verify_constraints
from briefready.workflow_templates import load_workflow_templates


def _capacity_rule(id_, clause_id, evidence_id, op, value):
    return GroundedRule(id=id_, workflow_id="appointment_booking", clause_ids=(clause_id,), modality="mandatory",
                        expression=Compare(kind="compare", op=op, evidence_ids=(evidence_id,),
                            left=FieldReference(kind="field", id="appointment_booking.capacity"),
                            right=LiteralValue(kind="literal", value=value, unit="bookings")))


def _fields():
    return {spec.id: spec for template in load_workflow_templates().templates for spec in template.fields}


def test_template_catalog_and_three_valued_guard():
    assert {template.id for template in load_workflow_templates().templates} == {
        "quotation", "payment_refund", "appointment_booking", "checkout", "inventory", "delivery",
        "subscription", "equipment_rental", "production_management",
    }
    evidence = uuid4()
    rule = _capacity_rule("minimum", "c1", evidence, "ge", 2)
    validate_rule(rule, _fields(), {evidence})
    with pytest.raises(ValueError, match="evidence"):
        validate_rule(rule, _fields(), {uuid4()})
    field = "appointment_booking.capacity"
    assert evaluate(rule.expression, {}) == Truth.UNKNOWN
    assert evaluate(rule.expression, {field: True}) == Truth.UNKNOWN
    assert evaluate(rule.expression, {field: 2}) == Truth.TRUE
    unknown = Compare(kind="compare", op="eq", left=FieldReference(kind="field", id="unknown"),
                      right=LiteralValue(kind="literal", value=True), evidence_ids=(evidence,))
    assert evaluate(Junction(kind="and", operands=(unknown, rule.expression)), {field: 1}) == Truth.FALSE
    assert evaluate(Junction(kind="or", operands=(unknown, rule.expression)), {field: 2}) == Truth.TRUE
    assert evaluate(Negation(kind="not", operand=unknown), {}) == Truth.UNKNOWN


def test_solver_reports_only_conflicting_evidence():
    pytest.importorskip("z3")
    first, second = uuid4(), uuid4()
    minimum = _capacity_rule("minimum", "c1", first, "ge", 10)
    maximum = _capacity_rule("maximum", "c2", second, "le", 5)
    assert verify_constraints([minimum], _fields(), {first}).status == "sat"
    contradiction = verify_constraints([minimum, maximum], _fields(), {first, second})
    assert contradiction.status == "unsat"
    assert contradiction.rule_ids == ("minimum", "maximum")
    assert set(contradiction.evidence_ids) == {first, second}
    assert verify_constraints([minimum], _fields(), {first}, timeout_ms=0).status == "unknown"


def test_solver_checks_conflicts_hidden_inside_feasible_scopes():
    pytest.importorskip("z3")
    first, second = uuid4(), uuid4()
    condition = Compare(kind="compare", op="eq", evidence_ids=(first,),
        left=FieldReference(kind="field", id="appointment_booking.slot_available"),
        right=LiteralValue(kind="literal", value=True))
    minimum = _capacity_rule("minimum", "c1", first, "ge", 10).model_copy(update={"scope": condition})
    maximum = _capacity_rule("maximum", "c2", second, "le", 5).model_copy(update={"scope": condition})
    result = verify_constraints([minimum, maximum], _fields(), {first, second})
    assert result.status == "unsat" and result.conflict_kind == "scope_overlap"
    assert result.rule_ids == ("minimum", "maximum")
    assert set(result.evidence_ids) == {first, second}
    assert result.scope_conditions[0].applies

    complementary = maximum.model_copy(update={"scope": Negation(kind="not", operand=condition)})
    result = verify_constraints([minimum, complementary], _fields(), {first, second})
    assert result.status == "sat" and result.checked_regions == 2
    limited = verify_constraints([minimum, complementary], _fields(), {first, second}, max_scope_regions=1)
    assert limited.status == "unknown" and limited.reason == "scope_region_budget"

    impossible = Junction(kind="and", operands=(condition, Negation(kind="not", operand=condition)))
    disabled = maximum.model_copy(update={"scope": impossible})
    assert verify_constraints([minimum, disabled], _fields(), {first, second}).status == "sat"


def test_workflow_schema_retains_discriminated_expression_variants():
    json_schema = output_schema(RuleProposal.model_json_schema())
    assert json_schema["$defs"]["GroundedRule"]["properties"]["expression"]["anyOf"]
    assert json_schema["$defs"]["Compare"]["properties"]["kind"]["enum"] == ["compare"]


def test_reviewed_capability_routes_only_the_cited_evidence_to_its_workflow():
    pytest.importorskip("spacy")
    first, second = uuid4(), uuid4()
    quote = "Customers can choose an open half hour to speak with a designer."
    feature = ConfirmedFeature(requirement_id=uuid4(), text=quote, conversation_reviewed=True,
        evidence=[SimulationEvidence(id=first, quote=quote), SimulationEvidence(id=second, quote="Use a blue logo.")])
    clauses = inventory_clauses([feature], verified_capabilities={first: {"booking"}})
    assert clauses[0].candidates == ("appointment_booking",)
    assert clauses[1].candidates == ()
    assert clauses[0].evidence_id == first


def test_workflow_compiler_preserves_offsets_and_requires_review():
    pytest.importorskip("spacy")
    text = "Online appointment booking must allow at least two bookings. Use a blue logo."
    evidence = uuid4()
    feature = ConfirmedFeature(requirement_id=uuid4(), text=text, evidence=[SimulationEvidence(id=evidence, quote=text)])
    first, second = inventory_clauses([feature])
    assert first.text == text[first.start:first.end]
    assert "must" in first.signals
    assert "appointment_booking" in first.candidates
    assert second.candidates == ()
    rule = _capacity_rule("minimum", first.id, evidence, "ge", 2)
    ungrounded = _capacity_rule("invented", first.id, uuid4(), "le", 1)

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is RuleProposal:
                assert not reasoning
                return RuleProposal(rules=[rule, ungrounded], dispositions=[])
            assert reasoning and "invented" not in prompt
            return RuleReview(approved_rule_ids=[rule.id])

    result = compile_workflow_batch([first, second], Provider())
    assert result.rules == [rule]
    assert result.clause_states == {first.id: "awaiting_review", second.id: "unmapped"}
    assert result.evidence_ids == [evidence]
    assert result.diagnostics["rejected_grounding_evidence"] == 1

    class CompleteProvider(Provider):
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is RuleProposal:
                return RuleProposal(rules=[rule], dispositions=[])
            return super().generate(prompt, schema, reasoning=reasoning)

    complete = compile_workflow_batch([first, second], CompleteProvider())
    assert complete.clause_states[first.id] == "grounded"
    assert compile_workflow_batch([first, second], None, previous=complete) == complete
    assert not compile_workflow_batch([first, second], None, previous=complete, configuration="changed").rules


def test_recompile_only_changed_workflow_groups_and_drop_removed_artifacts():
    def clause(id_, candidates):
        return WorkflowClause(id=id_, requirement_id=uuid4(), evidence_id=uuid4(), start=0, end=6,
                              text="policy", parent_text="policy", candidates=candidates, signals=())

    booking = clause("booking", ("appointment_booking",))
    payment = clause("payment", ("payment_refund",))
    revised = clause("revised", ("appointment_booking",))
    bridge = clause("bridge", ("appointment_booking", "payment_refund"))

    class Provider:
        def __init__(self):
            self.submissions = []

        def generate(self, prompt, schema, *, reasoning=False):
            if schema is RuleReview:
                return RuleReview(approved_rule_ids=[rule["id"] for rule in json.loads(prompt.rsplit("\n", 1)[1])["rules"]])
            parsed = json.loads(prompt.rsplit("\n", 1)[1])["clauses"]
            self.submissions.append({item["id"] for item in parsed})
            rules = []
            for item in parsed:
                rule = _capacity_rule(item["id"], item["id"], item["evidence_id"], "ge", 2)
                if item["id"] == "payment":
                    rule = GroundedRule(id=item["id"], workflow_id="payment_refund", clause_ids=(item["id"],),
                        modality="mandatory", expression=Compare(kind="compare", op="eq", evidence_ids=(item["evidence_id"],),
                            left=FieldReference(kind="field", id="payment_refund.refund_allowed"),
                            right=LiteralValue(kind="literal", value=True)))
                rules.append(rule)
            return RuleProposal(rules=rules, dispositions=[])

    provider = Provider()
    initial = compile_changed_workflows([booking, payment], provider)
    assert provider.submissions == [{"booking", "payment"}]
    assert set(initial.artifacts) == {"appointment_booking", "payment_refund"}
    changed = compile_changed_workflows([revised, payment], provider, previous=initial)
    assert provider.submissions[-1] == {"revised"}
    assert changed.artifacts["payment_refund"] == initial.artifacts["payment_refund"]
    assert changed.reused_groups == 1 and changed.checked_groups == 1
    assert booking.evidence_id not in changed.evidence_ids
    rebuilt = compile_changed_workflows([revised, payment], Provider())
    assert (changed.rules, changed.clause_states, changed.evidence_ids) == (
        rebuilt.rules, rebuilt.clause_states, rebuilt.evidence_ids,
    )
    removed = compile_changed_workflows([payment], provider, previous=changed)
    assert set(removed.artifacts) == {"payment_refund"}
    assert len(provider.submissions) == 2
    joined = compile_changed_workflows([revised, payment, bridge], provider, previous=changed)
    assert provider.submissions[-1] == {"revised", "payment", "bridge"}
    assert set(joined.artifacts) == {"appointment_booking+payment_refund"}


def test_freelancer_review_stores_opt_in_compiler_result(monkeypatch):
    pytest.importorskip("spacy")
    pytest.importorskip("z3")
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    booking = "Online appointment booking must allow at most two bookings per time slot."
    delivery = "Website delivery must ship only to Bengaluru."
    text = f"{booking}\n{delivery}"
    with session_scope(engine) as session:
        project_id = create_project(session, "test-owner").id
        source = add_source(session, project_id, text)
        booking_row, delivery_row = apply_extraction(session, project_id, source.id, ExtractionResult(
            objective=None, domain=None, items=[ExtractedItem(
                text=statement, status=ProposedStatus.CONFIRMED,
                evidence=TextEvidence(start=start, end=start + len(statement), quote=statement),
                support_note="Exact reviewed client policy",
            ) for start, statement in [(0, booking), (len(booking) + 1, delivery)]]), expected_project_version=1)
        evidence = {row.requirement_id: row.id for row in session.scalars(select(EvidenceRecord))}
    booking_id = evidence[booking_row.id]
    delivery_id = evidence[delivery_row.id]
    rule = _capacity_rule("limit", f"{booking_id}:0", booking_id, "le", 2)
    service_area = GroundedRule(id="area", workflow_id="delivery", clause_ids=(f"{delivery_id}:0",), modality="mandatory",
        expression=Compare(kind="compare", op="eq", evidence_ids=(delivery_id,),
            left=FieldReference(kind="field", id="delivery.service_area"),
            right=LiteralValue(kind="literal", value="Bengaluru")))
    submitted = []

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            assert reasoning
            if schema is RuleProposal:
                candidates = json.loads(prompt.rsplit("\n", 1)[1])["clauses"]
                submitted.append({item["id"] for item in candidates})
                rules = []
                for item in candidates:
                    if item["id"] == f"{delivery_id}:0":
                        rules.append(service_area)
                    else:
                        maximum = 3 if "three" in item["text"] else 2
                        rules.append(_capacity_rule("limit", item["id"], item["evidence_id"], "le", maximum))
                return RuleProposal(rules=rules, dispositions=[])
            reviewed = json.loads(prompt.rsplit("\n", 1)[1])["rules"]
            return RuleReview(approved_rule_ids=[item["id"] for item in reviewed])

    def provider_for(stage, *, request_timeout=None):
        return Provider() if stage == "workflow_compilation" else None

    monkeypatch.setattr(review_service, "_post_primary_provider", provider_for)
    run = review_service.run_freelancer_review(engine, project_id, 2)
    result = SimulationResult.model_validate(run.result_json)
    assert result.workflow_compilation.rules == [rule.model_copy(update={"id": "appointment_booking:limit"}),
                                                  service_area.model_copy(update={"id": "delivery:area"})]
    assert result.workflow_consistency.status == "sat"
    with session_scope(engine) as session:
        requirement = session.get(RequirementRecord, booking_row.id)
        assert requirement.text == booking and requirement.version == 1
        revise_requirement(session, project_id, booking_row.id, new_text=booking.replace("two", "three"),
                           new_status=RequirementStatus.CONFIRMED, expected_requirement_version=1, confirm_as_client=True)
        revised_evidence = session.scalar(select(EvidenceRecord.id).where(
            EvidenceRecord.requirement_id == booking_row.id, EvidenceRecord.requirement_version == 2))
    changed = SimulationResult.model_validate(review_service.run_freelancer_review(engine, project_id, 3).result_json)
    assert submitted == [{f"{booking_id}:0", f"{delivery_id}:0"}, {f"{revised_evidence}:0"}]
    assert changed.workflow_compilation.reused_groups == 1
    assert changed.workflow_compilation.artifacts["delivery"] == result.workflow_compilation.artifacts["delivery"]
    assert booking_id not in changed.workflow_compilation.evidence_ids
