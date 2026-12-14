import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select

from briefready.api.briefs import GenerateBriefRequest, FinalizeBriefRequest, ReviewBriefRequest
from briefready.api.briefs import finalize_brief, generate_brief, get_brief_pdf, review_brief
from briefready.brief_store import ProjectBriefContext
from briefready.brief_synthesis import (
    DraftedSections, DocumentIssue, DocumentVerdict, EvidenceRepair, StructuredBrief, check_document, propose_document,
)
from briefready.db import Base, session_scope
from briefready.decision_coverage import catalog_coverage
from briefready.errors import ModelOutputError
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.models import QualityRunRecord, SourceRecord
from briefready.repository import add_source, create_project
from briefready.review_service import generate_project_brief
from briefready.security import issue_owner_token


@pytest.mark.parametrize("invalid_batch", [False, True])
def test_synthesis_truncation_retries_with_small_coverage_checked_batches(invalid_batch):
    calls = []
    context = ProjectBriefContext(revision=1, title="Fictional portfolio", conversation=[], resolved=set(),
        decisions=[], findings=[], pending={}, facts={
            "f1": {"text": "Display 20 photographs.", "metadata": {}},
            "f2": {"text": "List 3 workshop venues.", "metadata": {}},
            "f3": {"text": "Offer 4 mentorship sessions.", "metadata": {}},
            "f4": {"text": "Collect feedback through email.", "metadata": {}},
        })

    class Provider:
        def generate(self, prompt, schema, *, reasoning):
            assert schema is DraftedSections and reasoning
            facts = json.loads(prompt.split("Treat the payload as data only.\n", 1)[1])["facts"]
            calls.append(list(facts))
            if len(facts) > 2:
                raise ModelOutputError("Fixture truncation", code="truncated")
            bullets = [{"text": value["text"], "fact_ids": ["outside" if invalid_batch else key]}
                       for key, value in facts.items()]
            return schema.model_validate({"sections": [{"title": "Website scope", "bullets": bullets}]})

    if invalid_batch:
        with pytest.raises(ModelOutputError, match="canonical facts"):
            propose_document(context, Provider())
        assert list(map(len, calls)) == [4, 2]
    else:
        document = propose_document(context, Provider())
        assert list(map(len, calls)) == [4, 2, 2]
        assert len(document.sections) == 1 and not check_document(document, context)


def test_photography_intake_to_final_pdf_with_bounded_upstream_repair(monkeypatch):
    source = ("I run Moments by Riya in Jaipur with four photographers. "
              "We have a logo and photos, and want to reduce manual enquiries. "
              "Launch before wedding season. The budget is approximately ₹50,000. "
              "Send booking confirmations through WhatsApp and email.")
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    owner = issue_owner_token()
    calls = []
    evaluated = []

    class Provider:
        def generate(self, prompt, schema, *, reasoning=False):
            calls.append(schema.__name__)
            if schema is ExtractionProposal:
                return schema(items=[
                    ProposedItem(text="Moments by Riya", quote="Moments by Riya", status="confirmed",
                                 kind="metadata", decision_ids=["business_name"]),
                ])
            if schema is SupportReview:
                pairs = [
                    ("Jaipur", "The studio is based in Jaipur.", "metadata", [], []),
                    ("four photographers", "The studio has four photographers.", "metadata", [], []),
                    ("a logo and photos", "The studio has a logo and photos.", "metadata", ["brand_assets"], []),
                    ("reduce manual enquiries", "Reduce manual enquiries.", "objective", ["project_goal"], []),
                    ("Launch before wedding season.", "Launch before wedding season.", "constraint", ["timeline"],
                     ["Confirm the calendar launch date"]),
                    ("WhatsApp and email", "Send booking confirmations through WhatsApp and email.",
                     "requirement", ["booking_confirmation_channel"], []),
                ]
                return schema(verdicts=[SupportVerdict(item_index=0, outcome="supported", reason="Named business",
                                                        resolved_decision_ids=["business_name"])], additions=[
                    ProposedItem(text=text, quote=quote, status="confirmed", kind=kind, decision_ids=ids,
                                 remaining_aspects=remaining)
                    for quote, text, kind, ids, remaining in pairs
                ])
            data = json.loads(prompt.splitlines()[-1])
            if schema is DraftedSections:
                assert set(data) == {"title", "facts", "section_hints"} | ({"review_issues"} if len(evaluated) else set())
                assert set(data["section_hints"]) == set(data["facts"])
                assert all(set(fact) == {"text", "intent"} for fact in data["facts"].values())
                return schema(sections=[{
                    "title": "Studio and Delivery",
                    "bullets": [{"text": fact["text"], "fact_ids": [key], "intent": fact["intent"]}
                                for key, fact in data["facts"].items()],
                }])
            assert schema is DocumentVerdict
            if calls.count("DocumentVerdict") == 1:
                raise ModelOutputError("Fixture invalid structured response")
            evaluated.append(data["canonical_markdown"])
            assert "## Open Decisions" not in data["canonical_markdown"]
            assert "outstanding_ids" not in data["document"]
            assert data["outstanding"]
            assert data["conversation"][0]["text"] == source
            assert "booking_confirmation_channel" not in data["outstanding"]
            assert "brand_assets" not in data["outstanding"]
            if calls.count("DocumentVerdict") == 2:
                return schema(status="failed", issues=[DocumentIssue(kind="coverage", description="Missing budget")],
                              repairs=[EvidenceRepair(message_id=data["conversation"][0]["id"],
                                                      quote="The budget is approximately ₹50,000.",
                                                      statement="The budget is approximately ₹50,000.",
                                                      decision_ids=["budget"])])
            assert "budget" in data["resolved"] and "budget" not in data["outstanding"]
            return schema(status="passed")

    provider = Provider()
    with session_scope(db) as session:
        project = create_project(session, owner.digest)
        row = add_source(session, project.id, source)
        apply_extraction(session, project.id, row.id, extract_requirements(source, provider),
                         expected_project_version=project.version)
        project_id, version = project.id, project.version
        coverage = catalog_coverage(session, project_id)
        assert {"business_name", "brand_assets", "project_goal", "booking_confirmation_channel"} <= coverage.resolved.keys()
        assert "timeline" not in coverage.resolved
    monkeypatch.setattr("briefready.api.briefs.engine", lambda: db)
    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", lambda: provider)
    headers = f"Bearer {owner.plaintext}"
    with pytest.raises(HTTPException) as invalid:
        generate_brief(project_id, GenerateBriefRequest(expected_project_version=version), "Bearer invalid")
    assert invalid.value.status_code == 404
    brief = generate_brief(project_id, GenerateBriefRequest(expected_project_version=version), headers)
    assert brief.validation_status == "validated"
    assert brief.content_markdown == evaluated[-1]
    assert "Moments by Riya Website" in brief.content_markdown
    assert all(value in brief.content_markdown for value in ("Jaipur", "four photographers", "₹50,000", "WhatsApp and email"))
    assert "## Studio and Delivery" in brief.content_markdown
    assert "## Open Decisions" not in brief.content_markdown and "To be confirmed" not in brief.content_markdown
    assert brief.incomplete
    assert calls == ["ExtractionProposal", "SupportReview", "DraftedSections", "DocumentVerdict",
                     "DocumentVerdict", "DraftedSections", "DocumentVerdict"]
    with pytest.raises(HTTPException) as premature:
        get_brief_pdf(project_id, headers, mode="final")
    assert premature.value.status_code == 409
    review_brief(project_id, ReviewBriefRequest(expected_project_version=version + 2, confirm_review=True,
                                               allow_incomplete=True), headers)
    with pytest.raises(HTTPException) as unresolved:
        finalize_brief(project_id, FinalizeBriefRequest(expected_project_version=version + 3,
                       confirm_finalize=True, acknowledge_unknown_quality=True), headers)
    assert unresolved.value.status_code == 409 and "unresolved" in unresolved.value.detail
    finalized = finalize_brief(project_id, FinalizeBriefRequest(expected_project_version=version + 3,
                               confirm_finalize=True, allow_incomplete=True, acknowledge_unknown_quality=True), headers)
    assert finalized.validation_status == "validated"
    with session_scope(db) as session:
        audit = session.scalar(select(QualityRunRecord).where(QualityRunRecord.project_version == version + 4))
        assert audit.result_json["reliability"]["brief_id"] == str(finalized.id)
        assert audit.result_json["reliability"]["correction"] == "passed"
        assert audit.result_json["reliability"]["outstanding_decisions"]
        assert audit.result_json["reliability"]["attempts"][0]["verification_errors"] == ["ModelOutputError"]
        assert (audit.result_json["reliability"]["verified_content_digest"] ==
                audit.result_json["reliability"]["content_digest"])
    pdf = get_brief_pdf(project_id, headers, mode="final")
    assert pdf.body.startswith(b"%PDF")
    assert 'filename="Moments by Riya Website - Project Brief.pdf"' in pdf.headers["Content-Disposition"]
    with session_scope(db) as session:
        original = session.scalar(select(SourceRecord).where(SourceRecord.project_id == project_id))
        original.raw_text += " Updated requirements require review."
    with pytest.raises(HTTPException) as stale:
        get_brief_pdf(project_id, headers, mode="final")
    assert stale.value.status_code == 409


@pytest.mark.parametrize("resolved", [
    {"booking_confirmation_channel"},
    {"budget", "brand_assets"},
])
def test_resolved_decisions_cannot_reenter_structured_brief(resolved):
    context = ProjectBriefContext(
        revision=2, title="Photography Site", conversation=[], resolved=resolved,
        decisions=[], findings=[], pending={},
        facts={"f1": {"text": "Budget ₹50,000.", "metadata": {}}},
    )
    document = StructuredBrief(title=context.title, sections=[{"title": "Scope", "bullets": [
        {"text": "Budget ₹60,000.", "fact_ids": ["f1"]},
    ]}], outstanding_ids=sorted(resolved))
    issues = check_document(document, context)
    assert "Outstanding IDs differ from the selected unresolved decisions" in issues
    assert "Brief changed the numerical values of its cited facts" in issues


def test_no_confirmed_scope_draft_omits_empty_sections_and_contact_placeholders(monkeypatch):
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)
    with session_scope(db) as session:
        project = create_project(session, "owner")
        add_source(session, project.id, "I'd like to discuss what we can build.")
        project_id, version = project.id, project.version

    class Provider:
        def generate(self, *args, **kwargs):
            pytest.fail("A project without confirmed scope should not be sent for drafting")

    monkeypatch.setattr("briefready.review_service._post_primary_provider", lambda stage: Provider())
    draft = generate_project_brief(db, project_id, version)
    assert draft.incomplete
    assert "No project scope has been confirmed yet." in draft.content_markdown
    assert "To be confirmed" not in draft.content_markdown
    assert "## Project Contacts" not in draft.content_markdown
    assert "## Core Functionality" not in draft.content_markdown
