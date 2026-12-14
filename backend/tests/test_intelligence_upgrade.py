import pytest
from sqlalchemy import create_engine, select

from briefready.answer_facts import answered_by_facts, extract_answer_facts
from briefready.brief_store import project_brief_context, publication_blockers
from briefready.config import intelligence_upgrade_enabled
from briefready.db import Base, session_scope
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.models import EvidenceRecord, RecommendationRecord, RequirementRecord, WorkflowDoubtRecord
from briefready.primary_state import empty_dialogue
from briefready.recommendations import RecommendationBatch, RecommendationChoice, record_recommendations
from briefready.repository import ConflictError, add_source, create_project
from briefready.secondary_store import schedule_secondary
from briefready.security import hash_token
from briefready.simulation import Finding, SimulationResult
from briefready.simulation_store import save_simulation
from briefready.workflow_solver import SolverResult
from briefready.workflow_status import workflow_status


@pytest.fixture
def project_setup(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "false")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with session_scope(engine) as session:
        project = create_project(session, hash_token("owner"))
        project.primary_dialogue = {**empty_dialogue(), "compilation": {"status": "complete"}}
        source = add_source(session, project.id, "The website must let customers book a workshop appointment.")
        requirement = RequirementRecord(project_id=project.id, text=source.raw_text,
                                        status="confirmed", origin="explicit_requirement")
        session.add(requirement)
        session.flush()
        evidence = EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=source.id,
                                  quote=source.raw_text, start_offset=0, end_offset=len(source.raw_text))
        session.add(evidence)
        session.flush()
    return engine, project.id, requirement.id, evidence.id


def test_intelligence_upgrade_ignores_retired_environment_switch(monkeypatch):
    monkeypatch.setenv("BRIEFREADY_INTELLIGENCE_UPGRADE_ENABLED", "false")
    assert intelligence_upgrade_enabled()


@pytest.mark.parametrize("approve", [True, False])
def test_recommendations_apply_only_exact_approved_wording_and_can_skip(project_setup, approve):
    engine, project_id, _, _ = project_setup
    with session_scope(engine) as session:
        save_simulation(session, project_id, SimulationResult(modules=[], findings=[], model_used=False),
                        expected_project_version=1)
        status = workflow_status(session, project_id)
        assert status.next_action == "review_recommendations"
        assert 1 <= len(status.recommendations) <= 3
        offer = status.recommendations[0]
        wording = "Include a workshop location page."
        choices = [RecommendationChoice(decision_id=offer.decision_id, action="edit", wording=wording)] if approve else []
        batch = RecommendationBatch(expected_project_version=1, choices=choices)
        assert record_recommendations(session, project_id, "owner", batch) == 1 + int(approve)
        receipts = list(session.scalars(select(RecommendationRecord)))
        assert len(receipts) == len(status.recommendations)
        assert all(row.state == "defer" for row in receipts if row.decision_id != offer.decision_id or not approve)
        requirements = list(session.scalars(select(RequirementRecord)))
        assert len(requirements) == 1 + int(approve)
        assert (wording in {row.text for row in requirements}) is approve
        if approve:
            receipt = next(row for row in receipts if row.decision_id == offer.decision_id)
            assert receipt.suggestion == offer.wording and receipt.state == "edit"
            evidence = session.scalar(select(EvidenceRecord).where(EvidenceRecord.source_id == receipt.answer_source_id))
            assert evidence.quote == wording
        with pytest.raises(ConflictError):
            record_recommendations(session, project_id, "owner", batch)


def test_partial_quality_finding_is_claimed_once_and_conflict_blocks_publication(project_setup):
    engine, project_id, requirement_id, evidence_id = project_setup
    with session_scope(engine) as session:
        requirement = session.get(RequirementRecord, requirement_id)
        requirement.decision_coverage = {"requirement_version": 1, "links": {"booking_capacity": "partial"}}
        finding = Finding(decision_id="booking_capacity", triggering_requirement_id=requirement_id,
                          scenario="operational", question="Can simultaneous appointments be booked?",
                          owner="client", severity="high", rationale="Capacity missing", origin="graph",
                          evidence_ids=[evidence_id], critical=True)
        save_simulation(session, project_id, SimulationResult(modules=[], findings=[finding], model_used=False,
                        workflow_consistency=SolverResult(status="unsat", evidence_ids=(evidence_id,))),
                        expected_project_version=1)
        context = project_brief_context(session, project_id)
        assert len(publication_blockers(session, project_id, context)) == 2
        questions = schedule_secondary(session, project_id, expected_project_version=1)
        assert len(questions) == 1
        doubt = session.scalar(select(WorkflowDoubtRecord))
        assert doubt.context == {"origin": "incremental_quality"}
        assert doubt.state == "claimed" and doubt.question_id == questions[0].id
        assert questions[0].planning_metadata["workflow_doubt_id"] == str(doubt.id)
        with pytest.raises(ConflictError):
            schedule_secondary(session, project_id, expected_project_version=1)


def test_partial_inspection_fee_does_not_resolve_the_composite_decision():
    raw = ("The inspection fee is non-refundable if the customer declines the quotation. "
           "If approved, the inspection fee is deducted from the repair cost, and an online payment link is maybe generated.")
    facts = extract_answer_facts(raw)
    assert {item.key for item in facts if not item.uncertain} == {"inspection_fee_declined", "inspection_fee_credit"}
    assert any(item.uncertain for item in facts)
    assert "inspection_quote_workflow" not in answered_by_facts(facts)


@pytest.mark.parametrize("supported", [True, False])
def test_primary_review_checks_separate_delivery_and_pickup_candidates(supported):
    import json
    from uuid import uuid4

    clauses = ["We deliver only within Bengaluru, up to 15 km from our bakery.",
               "Delivery charges depend on the distance.",
               "Customers outside the delivery area can collect their orders from the bakery."]
    request = " ".join(clauses)
    source_id = str(uuid4())

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            if schema is ExtractionProposal:
                return schema(items=[ProposedItem(text="Customers can request a quotation for a customized cake.",
                    quote=request, message_id=source_id, status="confirmed")])
            assert schema is SupportReview and reasoning
            payload = json.loads(prompt.split("<support_review_json>\n", 1)[1].split("\n</support_review_json>", 1)[0])
            assert {item["quote"] for item in payload["proposals"]} >= set(clauses)
            return schema(reviewed_message_ids=[source_id], verdicts=[
                SupportVerdict(item_index=item["item_index"],
                    outcome="supported" if supported and item["quote"] in clauses else "unsupported",
                    reason="Fixture independently evaluated each policy")
                for item in payload["proposals"]
            ])

    result = extract_requirements(request, Provider(), conversation=[{"id": source_id, "text": request}])
    assert {item.evidence.quote for item in result.items if item.status == "confirmed"} == (set(clauses) if supported else set())
