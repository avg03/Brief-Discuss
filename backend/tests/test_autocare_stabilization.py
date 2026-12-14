import json
from time import perf_counter

import pytest
import httpx
from fastapi import HTTPException
from sqlalchemy import create_engine, select

from briefready.api.briefs import FinalizeBriefRequest, ReviewBriefRequest, finalize_brief, get_brief_pdf, review_brief
from briefready.brief_store import project_brief_context
from briefready.brief_synthesis import DocumentIssue, DocumentVerdict
from briefready.db import Base, session_scope
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.freelancer_recognition import CapabilityProposals
from briefready.freelancer_v3 import TaskProposal
from briefready.models import ProjectRecord, QualityRunRecord, SourceRecord
from briefready.model_provider import AzureOpenAIProvider
from briefready.question_forms import QuestionFormSchema
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.review_service import generate_project_brief, run_freelancer_review
from briefready.security import issue_owner_token
from briefready.service import ProjectService
from briefready.simulation import SimulationResult
from briefready.workflow_compilation import ClauseDisposition, RuleProposal, RuleReview
from briefready.workflow_rules import Compare, FieldReference, GroundedRule, LiteralValue


SAVED_FEE = (
    "The inspection fee is non-refundable if the customer declines the quotation. "
    "If approved, the inspection fee is deducted from the total repair cost, "
    "and an online payment link is generated for the remaining amount."
)
SAVED_MECHANICS = (
    "If no qualified mechanic is available, customers should be offered alternative slots. "
    "If an assigned mechanic becomes unavailable, the manager should reassign another qualified mechanic "
    "or reschedule the customer's approval. Customers should be notified of any changes."
)
FEE_CONTRADICTION = "The inspection fee is refundable if the customer declines the quotation."


class FixtureCompiler:
    def generate(self, prompt, schema, *, reasoning=False):
        data = json.loads(prompt.rsplit("\n", 1)[1])
        if schema is RuleReview:
            return RuleReview(approved_rule_ids=[rule["id"] for rule in data["rules"]])
        assert schema is RuleProposal
        rules = []
        dispositions = []
        for clause in data["clauses"]:
            text = clause["parent_text"].lower()
            field = next((field for phrase, field in [
                ("non-refundable", "quotation.inspection_fee_refundable_on_decline"),
                ("fee is refundable", "quotation.inspection_fee_refundable_on_decline"),
                ("deduct the inspection fee", "quotation.inspection_fee_credited_on_approval"),
                ("payment link for the remaining amount", "quotation.balance_payment_link_on_approval"),
                ("prevent scheduling conflicts", "appointment_booking.prevent_scheduling_conflicts"),
                ("alternative slots", "appointment_booking.offer_alternatives_if_unstaffed"),
                ("reassign another qualified mechanic", "appointment_booking.allow_qualified_reassignment"),
                ("customer approval is required", "appointment_booking.require_customer_approval_to_reschedule"),
                ("driver availability", "delivery.require_driver_availability_to_confirm"),
            ] if phrase in text), None)
            if field is None:
                dispositions.append(ClauseDisposition(clause_id=clause["id"], status="unmapped"))
                continue
            rules.append(GroundedRule(
                id=clause["id"], workflow_id=field.split(".")[0], clause_ids=(clause["id"],),
                modality="mandatory", expression=Compare(
                    kind="compare", op="eq", left=FieldReference(kind="field", id=field),
                    right=LiteralValue(kind="literal", value="non-refundable" not in text),
                    evidence_ids=(clause["evidence_id"],))))
        return schema(rules=rules, dispositions=dispositions)


@pytest.mark.parametrize("case", ["valid", "saved_ambiguous", "contradictory", "solver_blocks", "zero_rules"])
def test_autocare_text_replay(case, monkeypatch, caplog):
    pytest.importorskip("spacy")
    z3 = pytest.importorskip("z3")
    from briefready import review_service

    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "true")
    monkeypatch.setenv("BRIEFREADY_NOVEL_WORKFLOW_ENABLED", "false")
    monkeypatch.setenv("CAPABILITY_CLASSIFIER_MODE", "existing")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    owner = issue_owner_token()
    intake = [
        ("This is a booking website for a vehicle service workshop.", "metadata"),
        ("Our project budget is ₹85,000.", "constraint"),
        ("Increase monthly bookings by 30% within six months.", "objective"),
        ("Customers should book an appointment and the site must prevent scheduling conflicts.", "requirement"),
        ("Pickup and drop off booking should also require confirmation based on driver availability.", "requirement"),
        ("Customers can make online payments.", "requirement"),
    ]
    if case in {"contradictory", "solver_blocks"}:
        intake.append((FEE_CONTRADICTION, "policy"))
    raw = "\n".join(text for text, _ in intake)

    class IntakeReview:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is ExtractionProposal:
                return schema(items=[ProposedItem(text=text, quote=text, kind=kind, status="confirmed",
                                                fact_key="project_type" if kind == "metadata" else "",
                                                value="booking website for a vehicle service workshop" if kind == "metadata" else None,
                                                conditional="driver availability" in text) for text, kind in intake])
            assert schema is SupportReview
            return schema(verdicts=[SupportVerdict(item_index=i, outcome="supported", reason="Exact source policy")
                                    for i in range(len(intake))])

    class Verifier:
        def generate(self, prompt, schema, *, reasoning=False):
            assert schema is DocumentVerdict
            payload = json.loads(prompt.rsplit("\n", 1)[1])
            if case == "solver_blocks":
                return schema(status="passed")
            if case != "valid":
                description = ("Rescheduling approval is unclear in the source" if case == "saved_ambiguous"
                               else "Inspection-fee policies contradict each other")
                return schema(status="failed", issues=[DocumentIssue(kind="coverage", description=description)])
            for term in ("₹85,000", "30%", "six months", "prevent scheduling conflicts", "alternative slots",
                         "qualified mechanic", "customer approval", r"non\-refundable", "deduct the inspection fee",
                         "online payment link", "driver availability"):
                assert term in payload["canonical_markdown"]
            assert "Conditional preference" not in payload["canonical_markdown"]
            assert "should either reassign" in payload["canonical_markdown"]
            assert "customer approval is required" in payload["canonical_markdown"]
            assert payload["canonical_markdown"].splitlines()[2] == "Booking website for a vehicle service workshop"
            return schema(status="passed")

    class FixtureDiscovery:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is CapabilityProposals:
                return schema(mappings=[])
            assert schema is TaskProposal
            return schema(tasks=[], findings=[])

    def verifier_post(url, *, headers, json, timeout):
        attempt = json["messages"][-1]["content"]
        if "previous response failed the output contract" not in attempt:
            content = '{"status":"passed","issues":"private invalid sentinel"}'
        else:
            content = Verifier().generate(attempt, DocumentVerdict).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://fixture.example")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("AZURE_OPENAI_LIGHT_DEPLOYMENT", "fixture-model")
    monkeypatch.setattr(httpx, "post", verifier_post)
    azure_verifier = AzureOpenAIProvider(request_timeout=1)

    def provider_for(stage, **kwargs):
        verifier = azure_verifier if case == "valid" else Verifier()
        compiler = None if case == "zero_rules" else FixtureCompiler()
        return {"freelancer": FixtureDiscovery(), "workflow_compilation": compiler, "verification": verifier}.get(stage)

    solver_checks = 0
    check = z3.Solver.check

    def counted_check(solver, *assumptions):
        nonlocal solver_checks
        solver_checks += 1
        return check(solver, *assumptions)

    monkeypatch.setattr(z3.Solver, "check", counted_check)
    monkeypatch.setattr(review_service, "_post_primary_provider", provider_for)
    monkeypatch.setattr("briefready.model_provider.post_primary_provider", lambda *args, **kwargs: None)
    monkeypatch.setattr("briefready.api.briefs.engine", lambda: engine)
    with session_scope(engine) as session:
        project = create_project(session, owner.digest)
        project_id = project.id
        source = add_source(session, project_id, raw)
        apply_extraction(session, project_id, source.id, extract_requirements(raw, IntakeReview()),
                         expected_project_version=project.version)
        mechanics = SAVED_MECHANICS if case == "saved_ambiguous" else SAVED_MECHANICS.replace(
            "reschedule the customer's approval", "reschedule with customer approval")
        for decision, answer in [("technician_allocation", mechanics), ("inspection_quote_workflow", SAVED_FEE)]:
            question = add_question(session, project_id, decision, decision, phase="secondary", rule_id=decision,
                                    form=QuestionFormSchema(kind="long_text"))
            submit_answer(session, project_id, question.id, answer, decision, expected_project_version=project.version)
            assert question.state == ("deferred" if decision == "technician_allocation" and case == "saved_ambiguous"
                                      else "answered")
        context = project_brief_context(session, project_id)
        version = project.version
    started = perf_counter()
    with caplog.at_level("INFO", logger="uvicorn.error.workflow"):
        result = SimulationResult.model_validate(run_freelancer_review(engine, project_id, version).result_json)
    simulation_ms = round((perf_counter() - started) * 1000)
    write_ms = next(round(record.args[2]) for record in caplog.records
                    if record.msg.startswith("workflow_stage=") and record.args[0] == "simulation_db_write")
    if case == "zero_rules":
        assert result.workflow_compilation and not result.workflow_compilation.rules
        assert result.solver_execution.state == "skipped"
        assert result.solver_execution.reason == "no_grounded_rules" and solver_checks == 0
        return
    assert result.workflow_compilation.diagnostics["rules_saved"] >= 7
    assert {"appointment_booking", "delivery", "quotation", "payment_refund"} <= result.workflow_scenarios.workflows.keys()
    assert result.workflow_scenarios.scenarios_evaluated > 0
    assert solver_checks > 0
    assert result.solver_execution.state == "executed"
    assert result.solver_execution.checks == solver_checks and result.solver_execution.duration_ms > 0
    assert any(rule.modality == "mandatory" and rule.expression.left.id == "delivery.require_driver_availability_to_confirm"
               for rule in result.workflow_compilation.rules)
    assert result.workflow_consistency.status == ("unsat" if case in {"contradictory", "solver_blocks"} else "sat")
    if case in {"contradictory", "solver_blocks"}:
        conflict = {str(key) for key in result.workflow_consistency.evidence_ids}
        assert len(result.workflow_consistency.rule_ids) == 2
        assert {span["quote"] for fact in context.facts.values() for span in fact["evidence"] if span["id"] in conflict} == {
            SAVED_FEE.split(" If approved,")[0], FEE_CONTRADICTION}
    if case == "valid":
        # Model and solver results survive a new revision with the same inputs.
        with session_scope(engine) as session:
            session.get(ProjectRecord, project_id).version += 1
        version += 1
        prior_checks = solver_checks
        refreshed = SimulationResult.model_validate(run_freelancer_review(engine, project_id, version).result_json)
        assert refreshed.diagnostics["unchanged_inputs_reused"] == 1
        assert refreshed.workflow_scenarios.scenarios_rerun == refreshed.workflow_compilation.checked_groups == 0
        assert solver_checks == prior_checks
        assert refreshed.solver_execution.state == "reused" and refreshed.solver_execution.checks == 0
    started = perf_counter()
    generate_project_brief(engine, project_id, version)
    brief_ms = round((perf_counter() - started) * 1000)
    with session_scope(engine) as session:
        check = session.scalar(select(QualityRunRecord).where(QualityRunRecord.project_id == project_id)).result_json
        current_version = session.get(ProjectRecord, project_id).version
    verifier_passed = case in {"valid", "solver_blocks"}
    assert check["reliability"]["validated"] is verifier_passed
    assert bool(check["reliability"]["verified_content_digest"]) is verifier_passed
    headers = f"Bearer {owner.plaintext}"
    review_brief(project_id, ReviewBriefRequest(expected_project_version=current_version, confirm_review=True,
                                               allow_incomplete=True), headers)
    request = FinalizeBriefRequest(expected_project_version=current_version + 1,
                                   confirm_finalize=True, allow_incomplete=True, acknowledge_unknown_quality=True)
    if case != "valid":
        if case == "solver_blocks":
            assert "Some current project policies contradict each other." in check["reliability"]["publication_blockers"]
        else:
            assert check["reliability"]["attempts"][0]["verification_outcome"] == "semantic_failed"
        with pytest.raises(HTTPException) as blocked:
            finalize_brief(project_id, request, headers)
        assert blocked.value.status_code == 409 and "independently validated" in blocked.value.detail
        with pytest.raises(HTTPException) as blocked_export:
            get_brief_pdf(project_id, headers, mode="final")
        assert blocked_export.value.status_code == 409
    else:
        attempt = check["reliability"]["attempts"][0]
        assert attempt["verification_failures"] == [
            {"category": "output_contract", "reason": "schema_validation", "detail": "issues: list_type"}]
        assert "private invalid sentinel" not in str(check)
        assert "A critical project decision is still unresolved." in check["reliability"]["publication_blockers"]
        with pytest.raises(HTTPException) as blocked:
            finalize_brief(project_id, request, headers)
        assert blocked.value.status_code == 409
    print(case, simulation_ms, brief_ms, f"db_write_ms={write_ms}", result.timings_ms, result.workflow_compilation.diagnostics,
          result.workflow_scenarios.scenarios_evaluated, solver_checks)


def test_saved_intake_recognition_is_not_evidence():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    created = ProjectService(engine).create_user_project("The budget is ₹85,000.",
                                                         recognized_text="The budget is ₹5,000.")
    with session_scope(engine) as session:
        source = session.get(SourceRecord, created.source_id)
        assert source.recognized_text == "The budget is ₹5,000."
        context = project_brief_context(session, created.project_id)
        assert context.conversation[0]["text"] == "The budget is ₹85,000."
