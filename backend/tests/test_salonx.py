import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from briefready.brief_store import (
    create_initial_brief_snapshot, current_atomic_statements, finalize_reviewed_draft, review_generated_brief,
)
from briefready.brief_synthesis import BriefArrangement, brief_matches, synthesize_brief, uncovered_facts
from briefready.answer_extraction import enrich_answer
from briefready.db import Base
from briefready.decision_coverage import catalog_coverage
from briefready.errors import ModelUnavailableError
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.freelancer_v3 import simulate_v3
from briefready.models import DecisionRecord, EvidenceRecord, RequirementRecord, RequirementRevisionRecord
from briefready.quality_store import build_quality_report, save_quality_report
from briefready.repository import ConflictError, add_question, add_source, create_project, submit_answer
from briefready.secondary import SecondaryProgress, next_secondary_questions
from briefready.simulation_store import confirmed_features, prior_decision_ids, save_simulation


@pytest.fixture
def project():
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    with Session(db) as session, session.begin():
        yield session, create_project(session, "test")


def send(session, project, key, text, *, topic=None):
    question = add_question(session, project.id, topic or key, "Client question?", rule_id=key)
    version = project.version
    idem = str(uuid4())
    saved = submit_answer(session, project.id, question.id, text, idem, expected_project_version=version)
    assert submit_answer(session, project.id, question.id, text, idem,
                         expected_project_version=version).duplicate
    assert saved.answer.raw_text == text
    return saved


def test_salonx_preserves_facts_and_validates_fallback_before_finalization(project, monkeypatch):
    session, record = project
    fixture = json.loads((Path(__file__).parents[2] / "benchmarks/salonx.json").read_text())
    source = add_source(session, record.id, fixture["request"])

    class IntakeProvider:
        def generate(self, _prompt, _schema, *, reasoning=False):
            if not reasoning:
                return ExtractionProposal(items=[
                    ProposedItem(text="The salon has two branches and eight employees.", status="confirmed",
                                 quote="I run a salon with two branches and eight employees."),
                    ProposedItem(text="Customers can book appointments.", status="confirmed",
                                 quote="book appointments"),
                ])
            return SupportReview(verdicts=[
                SupportVerdict(item_index=index, outcome="supported", reason="Explicit client source")
                for index in range(2)
            ])

    apply_extraction(session, record.id, source.id, extract_requirements(source.raw_text, IntakeProvider()),
                     expected_project_version=record.version)
    overlapping = add_question(session, record.id, "primary_action", "What can visitors do?", rule_id="primary_action")
    for item in fixture["answers"]:
        saved = send(session, record, item["rule_id"], item["answer"])
        spans = list(session.scalars(select(EvidenceRecord).where(EvidenceRecord.answer_id == saved.answer.id)))
        rows = [session.get(RequirementRecord, span.requirement_id) for span in spans]
        assert {row.decision_coverage["fact_key"] for row in rows} == set(item["facts"])
        assert all(row.status == "confirmed" for row in rows)
        assert all(saved.answer.raw_text[span.start_offset:span.end_offset] == span.quote for span in spans)
    assert overlapping.state == "answered"
    assert {"data_retention", "launch_criteria", "primary_action", "booking_staff_availability"} <= set(
        catalog_coverage(session, record.id).resolved)
    resolved, prior = prior_decision_ids(session, record.id)
    result = simulate_v3(confirmed_features(session, record.id), resolved_decisions=resolved, primary_decisions=prior)
    pending = {item.decision_id for item in result.findings}
    assert "booking_confirmation_channel" in pending
    assert not pending.intersection({"booking_staff_availability", "payment_method", "account_access"})
    assert {"payments", "accounts", "online_ordering", "loyalty", "mobile_app"} <= set(result.excluded_capabilities)
    assert not next_secondary_questions(result.findings, SecondaryProgress(rounds_used=2, questions_asked=6))

    record.secondary_stopped = True
    save_simulation(session, record.id, result, expected_project_version=record.version)
    brief = create_initial_brief_snapshot(session, record.id, expected_project_version=record.version)
    assert not uncovered_facts(brief.content_markdown, current_atomic_statements(session, record.id))
    assert "## Privacy and Data Retention" in brief.content_markdown
    assert "## Staff Permissions and Scheduling" in brief.content_markdown
    assert "## Scope Exclusions" in brief.content_markdown
    assert "two branches and eight employees" in brief.content_markdown
    assert "## Items to Confirm" not in brief.content_markdown
    quality = build_quality_report(session, record.id)
    assert not quality.document_issues
    assert any("booking confirmations" in blocker for blocker in quality.summary.blockers)

    def unavailable():
        raise ModelUnavailableError("test")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", unavailable)
    assert synthesize_brief(brief.content_markdown) == brief.content_markdown
    reviewed = review_generated_brief(session, record.id, expected_project_version=record.version, allow_incomplete=True)
    with pytest.raises(ConflictError, match="independently validated"):
        finalize_reviewed_draft(session, record.id, expected_project_version=record.version,
                                allow_incomplete=True, acknowledge_unknown_quality=True)
    save_quality_report(session, record.id, expected_project_version=record.version)
    with pytest.raises(ConflictError, match="independently validated"):
        finalize_reviewed_draft(session, record.id, expected_project_version=record.version,
                                allow_incomplete=True, acknowledge_unknown_quality=True)
    assert reviewed.review_status == "reviewed_draft" and reviewed.content_markdown == brief.content_markdown


def test_retention_conflict_and_explicit_correction(project):
    session, record = project
    add_source(session, record.id, "A site collects customer enquiries.")
    send(session, record, "data_retention", "Retain customer data for 12 months.")
    send(session, record, "notes", "Retain customer data for 24 months.")
    assert "data_retention" not in catalog_coverage(session, record.id).resolved
    assert len(list(session.scalars(select(RequirementRecord).where(RequirementRecord.status == "unclear")))) == 2
    send(session, record, "correction", "Correction: retain customer data for 18 months.")
    assert "data_retention" in catalog_coverage(session, record.id).resolved
    assert current_atomic_statements(session, record.id) == ["Retain customer information for 18 months."]


def test_explicit_correction_versions_fact_and_preserves_prior_span(project):
    session, record = project
    add_source(session, record.id, "A site collects customer enquiries.")
    send(session, record, "data_retention", "Retain customer data for 12 months.")
    send(session, record, "notes", "Correction: retain customer data for 24 months.")
    row = session.scalar(select(RequirementRecord).where(RequirementRecord.status == "confirmed"))
    assert row.version == 2 and "24 months" in row.text
    assert session.scalar(select(RequirementRevisionRecord)).old_status == "confirmed"
    assert {span.requirement_version for span in session.scalars(select(EvidenceRecord))} == {1, 2}


def test_partial_retention_answer_stays_open(project):
    session, record = project
    add_source(session, record.id, "A site collects customer enquiries.")
    send(session, record, "data_retention", "Cancelled appointments should be retained for 30 days.")
    decision = session.scalar(select(DecisionRecord))
    assert decision.state == "deferred"
    assert "data_retention" not in catalog_coverage(session, record.id).resolved


def test_retention_uses_current_evidence_across_answers(project):
    session, record = project
    add_source(session, record.id, "A salon collects customer data.")
    question = add_question(session, record.id, "data_retention", "What are the retention rules?", rule_id="data_retention")
    replies = [
        "Customer contact details and appointment history should be retained for 12 months after their last appointment.",
        "Cancelled appointments should be retained for 30 days.",
        "General enquiries for 90 days.",
    ]
    for index, text in enumerate(replies):
        send(session, record, f"related_{index}", text)
        if index < 2:
            assert "data_retention" not in catalog_coverage(session, record.id).resolved
            assert question.state == "open"
    coverage = catalog_coverage(session, record.id)
    assert len(set(coverage.resolved["data_retention"])) == 3
    assert set(replies) == set(coverage.statements["data_retention"])
    assert question.state == "answered"
    send(session, record, "conflict", "Cancelled appointments should be retained for 60 days.")
    assert "data_retention" not in catalog_coverage(session, record.id).resolved
    send(session, record, "correction", "Correction: cancelled appointments should be retained for 30 days.")
    assert "data_retention" in catalog_coverage(session, record.id).resolved


def test_audit_rejects_unsupported_claims_and_missing_numbers(monkeypatch):
    base = "## Privacy\n\n- Retain for 30 days.\n- Accept deletion requests.\n"

    class Provider:
        def generate(self, *_args, reasoning=False):
            assert reasoning
            return BriefArrangement(order=[3, 2])

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", Provider)
    arranged = synthesize_brief(base)
    assert arranged != base and brief_matches(arranged, base)
    assert not brief_matches(arranged.replace("30 days", "90 days"), base)
    assert not brief_matches(arranged + "- Collect passport numbers.\n", base)
    assert uncovered_facts(arranged.replace("30 days", "90 days"), ["Retain for 30 days."])


@pytest.mark.parametrize("captured", ["90 days", "99 days"])
def test_semantic_answer_batch_retains_original_if_numbers_are_changed(monkeypatch, captured):
    raw = "Staff publish announcements and customers can retrieve their receipts for 90 days."

    class Provider:
        def generate(self, _prompt, _schema, *, reasoning=False):
            if not reasoning:
                return ExtractionProposal(items=[
                    ProposedItem(text="Staff publish announcements.", status="confirmed", quote="Staff publish announcements"),
                    ProposedItem(text=f"Customers can retrieve receipts for {captured}.", status="confirmed",
                                 quote="customers can retrieve their receipts for 90 days."),
                ])
            return SupportReview(verdicts=[SupportVerdict(item_index=index, outcome="supported", reason="Stub")
                                           for index in range(2)])

    def provider_from_env(*, request_timeout):
        assert request_timeout == 3.0
        return Provider()

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", provider_from_env)
    facts = enrich_answer(raw)
    if captured == "90 days":
        assert len(facts) == 2 and all(fact.end > fact.start for fact in facts)
    else:
        assert [(fact.text, fact.uncertain) for fact in facts] == [("Staff publish announcements.", False), (raw, True)]


def test_optional_answer_review_timeout_preserves_literal_answer(monkeypatch):
    from briefready.errors import ModelUnavailableError

    raw = "Staff publish announcements and customers can retrieve their receipts for 90 days."

    class SlowProvider:
        def generate(self, *_args, **_kwargs):
            raise ModelUnavailableError("fixture timeout")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env",
                        lambda **_kwargs: SlowProvider())
    facts = enrich_answer(raw)
    assert [fact.text for fact in facts] == [raw]
    assert raw[facts[0].start:facts[0].end] == raw
