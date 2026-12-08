import re

import pytest

from brief_fixture import reference_brief
from briefready.pdf_export import pdf_content_disposition, plain_brief_text, render_brief_html, render_brief_pdf
from briefready.planner import load_domain_rules
from briefready.question_scoring import score_questions


def test_reference_metadata_and_clean_handoff_content():
    brief = reference_brief()
    text = plain_brief_text(brief.content_markdown)
    assert "Client: Willow & Thread (sample business)" in text
    assert "Contact: avery@example.test" in text
    assert "Prepared for: Example Studio" in text
    assert "Client representative: Avery Willow" in text
    assert "Client role: Business owner" in text
    assert "Target launch date: To be confirmed." not in text
    for internal in ["unreviewed", "finalized_draft", "Client evidence", "decision owner", "project_goal:", "accepted", "declined"]:
        assert internal not in text
    assert not re.search(r"^\d+\.", text, re.M)
    assert "[ ]" not in text


def test_pdf_has_single_title_and_semantic_metadata_without_status_banner():
    html = render_brief_html(reference_brief())
    assert html.count("<h1>") == 1
    assert "<h1>Willow &amp; Thread Online Store</h1>" in html
    assert "<title>Willow &amp; Thread Online Store</title>" in html
    assert '<dl class="client-details">' in html
    assert "Willow &amp; Thread" in html
    assert "unreviewed" not in html and "Version 1" not in html
    assert 'counter(page)' not in html
    assert "<h2>Core Functionality</h2>" in html


@pytest.mark.parametrize(("markdown", "title", "filename"), [
    ("# Project Brief\n\nPhotography Booking Website\n\n## Scope", "Photography Booking Website",
     "Photography Booking Website - Project Brief.pdf"),
    ("# Project Brief\n\n## Scope", "Project Brief", "Project Brief.pdf"),
    ("# Atelier Élan / Online Store\n\n## Scope", "Atelier Élan / Online Store",
     "Atelier Elan Online Store - Project Brief.pdf"),
])
def test_pdf_title_and_filename_come_from_snapshot(markdown, title, filename):
    brief = reference_brief()
    brief.content_markdown = markdown
    html = render_brief_html(brief)
    assert f"<h1>{title}</h1>" in html
    disposition = pdf_content_disposition(markdown)
    assert f'filename="{filename}"' in disposition
    if "Élan" in title:
        assert "Atelier%20%C3%89lan%20Online%20Store" in disposition
    assert brief.content_markdown == markdown


def test_existing_brief_pdf_cleans_workflow_wording_but_keeps_scope():
    brief = reference_brief()
    markdown = """# Unvalidated Project Brief Draft

Willow & Thread Online Store
Draft status: Unvalidated
Contact: To be confirmed.

## Scope
- AI states that customers can pay by card.
- Add an AI assistant to help customers search the catalogue.
- Budget: To be confirmed.

## Project Contacts
Client role: To be confirmed.

## Items to Confirm
- Which locations are eligible for delivery?: To be confirmed.

### Delivery exceptions
- Internal exception.

## Delivery and Handover
- Provide an administrator guide.

Items marked To be confirmed remain open for discussion.
"""
    brief.content_markdown = markdown
    html = render_brief_html(brief)
    assert "<h1>Willow &amp; Thread Online Store</h1>" in html
    assert "<li>Customers can pay by card.</li>" in html
    assert "<li>Add an AI assistant to help customers search the catalogue.</li>" in html
    assert "<h2>Open Decisions</h2>" not in html
    assert all(text not in html for text in ("Which locations", "Delivery exceptions", "Internal exception"))
    assert "Provide an administrator guide." in html
    assert "Which locations" not in plain_brief_text(markdown)
    assert all(text not in html for text in ("Unvalidated", "AI states", "To be confirmed", "Project Contacts", "Budget"))
    assert brief.content_markdown == markdown


def test_untrusted_owner_edit_is_text_not_remote_html():
    brief = reference_brief()
    brief.content_markdown = '# Project Brief\n\n<script>alert(1)</script>\n\nClient: <img src="https://example.test/secret">\n\n## Scope\n- <b>Literal text</b>'
    html = render_brief_html(brief)
    assert "<script>" not in html and "<img src=" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html
    assert "&lt;b&gt;Literal text&lt;/b&gt;" in html


def test_client_basics_are_first_and_do_not_use_scope_allowance():
    rules = load_domain_rules()
    profiles = {rule.id for rule in rules.decisions if rule.profile}
    selected, _ = score_questions(rules, capabilities={"checkout"}, answered=set(), deferred=set(),
        already_open=set(), intent_text="checkout")
    assert [rule.id for rule in selected] == ["project_name", "business_name", "client_name"]
    selected, _ = score_questions(rules, capabilities=set(), answered=set(), deferred=set(), already_open=set(),
        intent_text="", asked_count=12)
    assert all(rule.id in profiles for rule in selected)
    selected, _ = score_questions(rules, capabilities={"checkout"}, answered=profiles, deferred=set(),
        already_open=set(), intent_text="checkout", profile_asked_count=6)
    assert selected and all(not rule.profile for rule in selected)


def test_pdf_renderer_produces_a_real_pdf_when_runtime_available():
    try:
        data = render_brief_pdf(reference_brief())
    except (ImportError, OSError) as exc:
        pytest.skip(f"Native PDF runtime unavailable: {type(exc).__name__}")
    assert data.startswith(b"%PDF-") and len(data) > 10000
