"""Deterministic, revision-fenced recommendations for unresolved website choices."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import derive_capabilities
from briefready.client_input import ClientText
from briefready.decision_coverage import catalog_coverage, refresh_recorded_decisions
from briefready.models import EvidenceRecord, ProjectRecord, RecommendationRecord, RequirementRecord, SimulationRunRecord
from briefready.project_context import ProjectContext, load_project_context
from briefready.repository import ConflictError, add_source
from briefready.scope_events import record_scope_change
from briefready.security import require_project_owner
from briefready.simulation_store import confirmed_features, current_findings
from briefready.workflow_doubts import synchronize_workflow_doubts


class RecommendationOffer(BaseModel):
    decision_id: str
    label: str
    wording: str
    rationale: str


class RecommendationChoice(BaseModel):
    decision_id: str
    action: Literal["accept", "edit", "reject", "defer"]
    wording: ClientText | None = Field(default=None, min_length=1, max_length=1000)


class RecommendationBatch(BaseModel):
    expected_project_version: int = Field(ge=1)
    choices: list[RecommendationChoice] = Field(default_factory=list, max_length=3)


def _join_page_names(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def _contextual_pages(scope_text: str, active_caps: set[str], excluded_text: str) -> str:
    pages = ["Home"]
    has_packages = "package" in scope_text
    has_events = any(word in scope_text for word in ("event", "wedding", "corporate", "festival", "conference"))
    has_catalogue = bool(active_caps & {"catalogue", "catalog"}) or any(
        word in scope_text for word in ("catalog", "products", "equipment listings", "inventory", "merchandise")
    )
    has_service_offer = bool(active_caps & {"booking", "appointments", "services"}) or any(
        word in scope_text for word in ("service", "appointment", "session", "workshop", "salon", "clinic", "rental")
    )
    has_custom_enquiry = any(word in scope_text for word in ("enquiry", "inquiry", "quote", "quotation", "custom"))

    if has_packages:
        pages.append("Event Packages" if has_events else "Packages")
    elif has_catalogue and not has_events:
        pages.append("Catalogue")
    elif has_service_offer and "no service" not in excluded_text:
        pages.append("Services")

    if has_custom_enquiry and "no enquiry" not in excluded_text:
        pages.append("Customized Enquiry")
    elif "booking" in active_caps and not any(item in {"Services", "Event Packages", "Packages"} for item in pages):
        pages.append("Booking")

    if len(pages) == 1:
        pages.append("Services")
    pages.append("Contact")
    return _join_page_names(list(dict.fromkeys(pages)))


def offers(session: Session, project_id: UUID, data: ProjectContext | None = None) -> list[RecommendationOffer]:
    data = data or load_project_context(session, project_id)
    if not any(not item.private_profile for item in confirmed_features(session, project_id, projection=data)):
        return []
    coverage = catalog_coverage(session, project_id, projection=data)
    recorded = {item.rule_id for item in data.decisions if item.state in {"answered", "deferred"}}
    handled = set(session.scalars(select(RecommendationRecord.decision_id)
                                  .where(RecommendationRecord.project_id == project_id)))
    confirmed_rows = [
        row for row in data.requirements
        if row.status == "confirmed" and not (row.decision_coverage or {}).get("superseded")
    ]
    scope_text = " ".join(row.text.casefold() for row in confirmed_rows)
    excluded_rows = [
        row for row in confirmed_rows
        if row.origin == "scope_exclusion" or (row.decision_coverage or {}).get("kind") == "scope_exclusion"
    ]
    excluded_text = " ".join(row.text.casefold() for row in excluded_rows)
    active_caps = derive_capabilities([row for row in confirmed_rows if row not in excluded_rows])
    latest_sim = session.scalar(
        select(SimulationRunRecord)
        .where(SimulationRunRecord.project_id == project_id)
        .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc())
        .limit(1)
    )
    excluded_caps: set[str] = set()
    if latest_sim and isinstance(latest_sim.result_json, dict):
        excluded_caps.update(latest_sim.result_json.get("excluded_capabilities") or ())
        for caps in (latest_sim.result_json.get("capabilities") or {}).values():
            active_caps.update(caps or ())
    active_caps -= excluded_caps

    candidates: list[RecommendationOffer] = []
    pages_already_confirmed = (
        ("website pages" in scope_text or ("home" in scope_text and "contact" in scope_text))
        and any(word in scope_text for word in ("packages", "catalogue", "services", "enquiry"))
    )
    if not pages_already_confirmed:
        pages = _contextual_pages(scope_text, active_caps, excluded_text)
        candidates.append(RecommendationOffer(
            decision_id="site_pages",
            label="Website pages",
            wording=f"Include {pages} pages.",
            rationale="This reflects the confirmed capabilities and gives visitors clear entry points.",
        ))

    responsive_confirmed = any(
        phrase in scope_text
        for phrase in ("mobile, tablet, and desktop", "mobile and desktop", "responsive layout", "responsive design")
    )
    if not responsive_confirmed and "no mobile" not in excluded_text:
        candidates.append(RecommendationOffer(
            decision_id="responsive_acceptance",
            label="Mobile layout",
            wording="Check that the main pages work on mobile, tablet, and desktop.",
            rationale="Visitors should be able to use the site across devices.",
        ))

    payment_excluded = "payment" in excluded_caps or "online_payment" in excluded_caps or "no online payment" in excluded_text
    payment_error_confirmed = any(
        phrase in scope_text for phrase in ("payment error", "failed payment", "retry payment")
    )
    if (not payment_excluded and not payment_error_confirmed
            and any(item.decision_id == "failed_payment" for item in current_findings(session, project_id, projection=data))):
        candidates.append(RecommendationOffer(
            decision_id="failed_payment",
            label="Payment errors",
            wording="Show a clear payment error and allow a retry without confirming an unpaid booking or order.",
            rationale="Customers can recover from a failed payment without creating an unpaid confirmation.",
        ))

    blocked = set(coverage.resolved) | set(coverage.uncertain) | recorded | handled
    return [item for item in candidates if item.decision_id not in blocked][:3]


def record_recommendations(session: Session, project_id: UUID, token: str, batch: RecommendationBatch) -> int:
    require_project_owner(session, project_id, token)
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id)
                             .with_for_update().execution_options(populate_existing=True))
    if project is None or project.version != batch.expected_project_version:
        raise ConflictError("The project changed. Refresh the recommendations.")
    from briefready.workflow_status import workflow_status

    status = workflow_status(session, project_id)
    if status.next_action != "review_recommendations":
        raise ConflictError("Recommendations are no longer available for this revision.")
    available = {item.decision_id: item for item in status.recommendations}
    selected = {item.decision_id: item for item in batch.choices}
    if len(selected) != len(batch.choices) or not selected.keys() <= available.keys():
        raise ConflictError("Review the current recommendations before saving.")
    if any((item.action == "edit") != bool(item.wording) for item in selected.values()):
        raise ValueError("Edited recommendations require wording. Other actions must use the offered wording.")
    rows, sources, decisions = [], [], set()
    for key, offer in available.items():
        choice = selected.get(key)
        action = choice.action if choice else "defer"
        answer = None
        if action in {"accept", "edit"}:
            answer = add_source(session, project_id, choice.wording.strip() if choice.wording else offer.wording,
                                kind="recommendation_approval")
            requirement = RequirementRecord(project_id=project_id, text=answer.raw_text, status="confirmed",
                origin="explicit_requirement", version=1,
                decision_coverage={"requirement_version": 1, "links": {key: "resolved"} if action == "accept" else {},
                                   "approval_revision": project.version, "kind": "requirement"})
            session.add(requirement)
            session.flush()
            session.add(EvidenceRecord(requirement_id=requirement.id, requirement_version=1, source_id=answer.id,
                                       start_offset=0, end_offset=len(answer.raw_text), quote=answer.raw_text))
            rows.append(requirement)
            sources.append(answer.id)
            decisions.add(key)
        session.add(RecommendationRecord(project_id=project_id, decision_id=key, source_revision=project.version,
                                        suggestion=offer.wording, state=action,
                                        answer_source_id=answer.id if answer else None))
    if rows:
        refresh_recorded_decisions(session, project_id, decisions)
        record_scope_change(session, project, "recommendations_approved", rows, decisions=decisions, origin_ids=sources)
        synchronize_workflow_doubts(session, project_id, invalidate_pending=True)
    return project.version
