from datetime import datetime, timezone
from uuid import uuid4

from brief_fixture import reference_brief
from briefready.brief import assemble_initial_brief
from briefready.contracts import (
    Decision,
    DecisionOwner,
    DecisionState,
    EvidenceSpan,
    Requirement,
    RequirementOrigin,
    RequirementStatus,
    Source,
)
from briefready.pdf_export import render_brief_html


def test_client_brief_keeps_scope_with_pending_decisions_internal() -> None:
    now = datetime.now(timezone.utc)
    project_id, source_id = uuid4(), uuid4()
    raw = "Customers should place orders online."
    source = Source(id=source_id, project_id=project_id, raw_text=raw, created_at=now)
    confirmed = Requirement(
        id=uuid4(), project_id=project_id, text="Customers place orders online",
        status=RequirementStatus.CONFIRMED, origin=RequirementOrigin.EXPLICIT, version=1,
        evidence=[EvidenceSpan(source_id=source_id, start=0, end=len(raw) - 1, quote=raw[:-1])],
        created_at=now, updated_at=now,
    )
    missing = Requirement(
        id=uuid4(), project_id=project_id, text="Payment method",
        status=RequirementStatus.MISSING, origin=RequirementOrigin.CANDIDATE_GAP, version=1,
        created_at=now, updated_at=now,
    )
    decision = Decision(
        id=uuid4(), project_id=project_id, topic="Payment method",
        owner=DecisionOwner.CLIENT, state=DecisionState.OPEN, version=1,
        created_at=now, updated_at=now,
    )
    brief, has_pending = assemble_initial_brief(source=source, requirements=[confirmed, missing], decisions=[decision])
    assert has_pending
    assert "Client evidence" not in brief
    assert "Payment method: To be confirmed." not in brief
    assert "Customers place orders online" in brief
    assert "- [ ] Payment method" not in brief


def test_brief_follows_reference_sections_without_exposing_internal_process() -> None:
    now = datetime.now(timezone.utc)
    project_id, source_id = uuid4(), uuid4()
    raw = "Customers can place orders online."
    source = Source(id=source_id, project_id=project_id, raw_text=raw, created_at=now)
    confirmed = Requirement(
        id=uuid4(), project_id=project_id, text="Customers can place orders online",
        status=RequirementStatus.CONFIRMED, origin=RequirementOrigin.EXPLICIT, version=1,
        evidence=[EvidenceSpan(source_id=source_id, start=0, end=len(raw) - 1, quote=raw[:-1])],
        created_at=now, updated_at=now,
    )
    answered = Decision(
        id=uuid4(), project_id=project_id, topic="Content responsibility",
        owner=DecisionOwner.CLIENT, state=DecisionState.ANSWERED, answer="Client supplies product copy",
        version=1, created_at=now, updated_at=now,
    )

    brief, _ = assemble_initial_brief(
        source=source,
        requirements=[confirmed],
        decisions=[answered],
        objective="Enable customers to order from the store online",
        domain="E-commerce",
    )

    for section in ["Project Overview", "Project Goals", "Audience and User Experience", "Project Scope",
                    "Core Functionality", "Visual and Content Direction", "Delivery and Handover", "Project Contacts"]:
        assert "## " + section in brief
    assert "Enable customers to order from the store online" not in brief
    assert "Client supplies product copy" not in brief  # An unbacked decision is not exported as scope.
    assert "Customers can place orders online" in brief
    assert "decision owner" not in brief and "unreviewed" not in brief
    assert "## 1." not in brief and "[ ]" not in brief
    assert raw not in brief
    assert "**" not in brief


def test_pdf_template_groups_consecutive_brief_items() -> None:
    brief = reference_brief()
    brief.content_markdown = "## Scope\n- Item one\n- Item two\n## Decisions\n- Item three"
    html = render_brief_html(brief)

    assert html.count("<ul>") == 2
    assert "<li>Item one</li>" in html
    assert "<li>Item two</li>" in html
    assert "<li>Item three</li>" in html

