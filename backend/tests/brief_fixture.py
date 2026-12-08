"""Fictional, explicitly labeled input for document layout regression checks."""

from datetime import datetime, timezone
from uuid import uuid4

from briefready.brief import assemble_initial_brief
from briefready.contracts import EvidenceSpan, Requirement, Source
from briefready.models import BriefVersionRecord


def reference_brief() -> BriefVersionRecord:
    now = datetime.now(timezone.utc)
    project_id, source_id = uuid4(), uuid4()
    statements = [
        "project_name: Willow & Thread Online Store",
        "business_name: Willow & Thread (sample business)",
        "client_name: Avery Willow", "client_role: Business owner",
        "client_contact: avery@example.test", "delivery_contact: Example Studio",
        "Build a dedicated online storefront for Willow & Thread's clothing collections.",
        "project_goal: Establish an online storefront for the clothing collections and support direct customer sales.",
        "target_audience: Customers shopping for everyday clothing on mobile and desktop.",
        "primary_action: Browse collections, review product details and place orders online.",
        "site_pages: Home, collections, product details, cart, checkout, About, contact and store policies.",
        "catalog_navigation: Browse by collection and use category filters to narrow down products.",
        "product_variants: Select the available size and colour before adding a product to the cart.",
        "Display product images, prices and descriptions on individual product pages.",
        "cart_behavior: Review product quantities and order totals before checkout.",
        "ordering_method: On-site checkout with a clear confirmation after an order is submitted.",
        "payment_method: Use Stripe for online payments.",
        "catalog_updates: Authorized staff can update product details, prices and availability.",
        "Staff can review incoming orders and the delivery information supplied by customers.",
        "visual_references: Contemporary, minimal and product-focused, with clear typography and uncluttered layouts.",
        "brand_assets: The client will supply the logo and existing brand colours.",
        "product_photos: The client will supply product photography.",
        "product_content: The client will supply names, descriptions, prices and size information.",
        "content_owner: The client will supply general website copy and store policy content.",
        "handover: Deliver the deployed website, administrator access and concise update instructions.",
        "launch_criteria: Test the main shopping journey on mobile and desktop before launch.",
        "hosting_owner: The client will retain ownership of the domain, hosting and payment accounts.",
        "maintenance_owner: The client will maintain product content after handover.",
    ]
    raw = "\n".join(statements)
    source = Source(id=source_id, project_id=project_id, raw_text=raw, created_at=now)
    requirements = []
    offset = 0
    for text in statements:
        requirements.append(Requirement(id=uuid4(), project_id=project_id, text=text, status="confirmed",
            origin="explicit_requirement", version=1, evidence=[EvidenceSpan(source_id=source_id,
                start=offset, end=offset + len(text), quote=text)], created_at=now, updated_at=now))
        offset += len(text) + 1
    content, _ = assemble_initial_brief(source=source, requirements=requirements, decisions=[],
        prepared_date=now.date().isoformat(), unasked_decisions=["Target launch date", "Delivery locations"])
    return BriefVersionRecord(id=uuid4(), project_id=project_id, version=1, source_project_version=1,
        content_markdown=content, incomplete=True, origin="generated", review_status="unreviewed", created_at=now)
