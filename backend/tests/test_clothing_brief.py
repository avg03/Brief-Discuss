import json
from pathlib import Path

from sqlalchemy import create_engine, select

from briefready.brief_store import brief_validation_status, project_brief_context
from briefready.brief_synthesis import DraftedSections, DocumentVerdict, fallback_document
from briefready.db import Base, session_scope
from briefready.decision_coverage import catalog_coverage
from briefready.errors import ModelUnavailableError
from briefready.extraction import ExtractionProposal, ProposedItem, SupportReview, SupportVerdict, extract_requirements
from briefready.extraction_store import apply_extraction
from briefready.models import AnswerRecord, EvidenceRecord
from briefready.pdf_export import plain_brief_text, render_brief_html
from briefready.models import QualityRunRecord
from briefready.repository import add_question, add_source, create_project, submit_answer
from briefready.review_service import generate_project_brief


def test_clothing_store_brief_and_fallback(monkeypatch):
    fixture = json.loads((Path(__file__).parents[2] / "benchmarks/clothing-store.json").read_text(encoding="utf-8"))
    db = create_engine("sqlite://")
    Base.metadata.create_all(db)

    class Intake:
        def generate(self, prompt, schema, *, reasoning=False):
            if not reasoning:
                assert "uncertain origin" in prompt
                return ExtractionProposal(items=[
                    ProposedItem(text="The website will showcase affordable, handmade cultural clothing for women.",
                                 status="confirmed", quote=fixture["request"], decision_ids=["target_audience"]),
                    ProposedItem(text="The clothes are not Eastern in origin.", status="confirmed",
                                 quote="not Eastern culture"),
                ])
            assert schema is SupportReview and "cultural origin separately" in prompt
            return SupportReview(verdicts=[
                SupportVerdict(item_index=0, outcome="supported", reason="Clear product and audience",
                               resolved_decision_ids=["target_audience"]),
                SupportVerdict(item_index=1, outcome="uncertain", reason="Ambiguous origin wording"),
            ])

    with session_scope(db) as session:
        project = create_project(session, "fixture")
        project_id = project.id
        source = add_source(session, project_id, fixture["request"])
        apply_extraction(session, project_id, source.id, extract_requirements(source.raw_text, Intake()),
                         expected_project_version=project.version)
        for index, item in enumerate(fixture["answers"]):
            q = add_question(session, project_id, item["rule_id"], "Client question?", rule_id=item["rule_id"])
            submit_answer(session, project_id, q.id, item["answer"], str(index),
                          expected_project_version=project.version)
        version = project.version
        coverage = catalog_coverage(session, project_id)
        assert {"ordering_method", "primary_action", "payment_method", "return_eligibility",
                "refund_policy", "variant_inventory_management"} <= set(coverage.resolved)
        assert {"cart_behavior", "delivery_regions", "cod_confirmation"}.isdisjoint(coverage.resolved)
        spans = session.execute(select(EvidenceRecord, AnswerRecord).join(
            AnswerRecord, EvidenceRecord.answer_id == AnswerRecord.id,
        ))
        assert all(answer.raw_text[span.start_offset:span.end_offset] == span.quote for span, answer in spans)
        context = project_brief_context(session, project_id)

    class Organizer:
        def generate(self, prompt, schema, *, reasoning=False):
            assert reasoning
            if schema is DocumentVerdict:
                assert fixture["request"] in json.loads(prompt.splitlines()[-1])["conversation"][0]["text"]
                return DocumentVerdict(status="passed")
            assert schema is DraftedSections
            document = fallback_document(context)
            section = next(item for item in document.sections if item.title == "Inventory Management")
            section.title = "Stock and Inventory"
            return schema(sections=document.sections)

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", Organizer)
    arranged = generate_project_brief(db, project_id, version)
    assert "## Stock and Inventory" in arranged.content_markdown
    with session_scope(db) as session:
        assert brief_validation_status(session, arranged) == "unvalidated_draft"

    def unavailable():
        raise ModelUnavailableError("fixture timeout")

    monkeypatch.setattr("briefready.model_provider.model_provider_from_env", unavailable)
    fallback = generate_project_brief(db, project_id, version + 1)
    with session_scope(db) as session:
        markdown = fallback.content_markdown
        content = plain_brief_text(markdown)
        assert "Provide a shopping cart." in content and "Open Decisions" not in content
        assert "Confirm cash on delivery eligibility and feasibility" not in content
        assert "UPI, debit or credit cards, and net banking" in content
        assert "not Eastern in origin" not in content
        assert "Cancellation and Return Policies" in content
        for phrase in ("before dispatch", "Refund eligible", "once production begins", "7 days",
                       "unused items in their original condition", "exclude customised",
                       "defective customised items", "made an error with the order"):
            assert phrase in content
        assert "before order confirmation" in render_brief_html(fallback)
        assert brief_validation_status(session, fallback) == "unvalidated_draft"
        report = session.scalar(select(QualityRunRecord).where(QualityRunRecord.project_version == version + 2))
        assert report.result_json["reliability"]["fallback_reason"] == "provider_unavailable"
        pending = report.result_json["reliability"]["outstanding_decisions"]
        assert "Confirm cash on delivery eligibility and feasibility" in pending.values()
        assert {"return_eligibility", "target_audience", "primary_action"}.isdisjoint(pending)
        row = session.get(type(fallback), fallback.id)
        row.content_markdown = markdown + "\n## Open Decisions\n\n- Shopping cart\n"
        assert brief_validation_status(session, row) == "stale"
