"""Validate and apply extraction proposals to authoritative records."""

from collections import defaultdict
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.extraction import ExtractionResult, FactAttributes, ProposedStatus, decision_definitions
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.errors import ModelOutputError
from briefready.models import AnswerRecord, EvidenceRecord, ProjectRecord, RequirementRecord, RequirementRevisionRecord, SourceRecord
from briefready.repository import ConflictError, NotFoundError
from briefready.scope_events import record_scope_change, requirement_keys


def apply_extraction(
    session: Session,
    project_id: UUID,
    source_id: UUID,
    result: ExtractionResult,
    *,
    expected_project_version: int,
) -> list[RequirementRecord]:
    """Call inside one transaction; do not commit partial model patches."""
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before applying extraction")
    source = session.scalar(
        select(SourceRecord).where(SourceRecord.id == source_id, SourceRecord.project_id == project_id)
    )
    if source is None:
        raise NotFoundError("Source not found in project")
    if session.scalar(select(RequirementRecord.id).where(RequirementRecord.project_id == project_id).limit(1)) is not None:
        raise ConflictError("Project already has extracted requirements; use a revision flow")

    if not result.items:
        raise ModelOutputError("Extraction did not identify any requirements or decisions")
    project.draft_objective = result.objective.strip() if result.objective and result.objective.strip() else None
    project.draft_domain = result.domain.strip() if result.domain and result.domain.strip() else None
    normalized_texts: set[str] = set()
    known_ids = {definition["id"] for definition in decision_definitions()}
    for item in result.items:
        if (not set(item.decision_ids) <= known_ids
            or not set(item.resolved_decision_ids) <= set(item.decision_ids)
            or (item.resolved_decision_ids and item.status != ProposedStatus.CONFIRMED)):
            raise ModelOutputError("Invalid extracted decision coverage")
        normalized = " ".join(item.text.lower().split())
        if not normalized:
            raise ModelOutputError("Extraction contains a blank requirement")
        if normalized in normalized_texts:
            raise ModelOutputError("Extraction contains a duplicate requirement")
        normalized_texts.add(normalized)
        if item.status == ProposedStatus.CONFIRMED and (item.evidence is None or not item.support_note):
            raise ModelOutputError("Confirmed requirement lacks evidence or semantic review")
        if item.status == ProposedStatus.MISSING and item.evidence is not None:
            raise ModelOutputError("Missing decision cannot cite client wording")
        if item.evidence is not None:
            span = item.evidence
            if span.start < 0 or span.end <= span.start or source.raw_text[span.start:span.end] != span.quote:
                raise ModelOutputError("Evidence does not match the stored source")

    created: list[RequirementRecord] = []
    for item in result.items:
        requirement = RequirementRecord(
            project_id=project_id,
            text=item.text,
            status=item.status.value,
            origin="candidate_gap" if item.status == ProposedStatus.MISSING else "explicit_requirement",
            support_note=item.support_note,
            decision_coverage={**item.model_dump(include=set(FactAttributes.model_fields)),
                "requirement_version": 1, "links": {
                rule_id: "resolved" if rule_id in item.resolved_decision_ids else
                "conditional" if item.conditional else "partial" if item.remaining_aspects else "uncertain"
                for rule_id in item.decision_ids}},
            version=1,
        )
        session.add(requirement)
        session.flush()
        if item.evidence is not None:
            session.add(
                EvidenceRecord(
                    requirement_id=requirement.id,
                    requirement_version=1,
                    source_id=source_id,
                    start_offset=item.evidence.start,
                    end_offset=item.evidence.end,
                    quote=item.evidence.quote,
                )
            )
        created.append(requirement)
    project.status = "clarifying_primary"
    record_scope_change(session, project, "intake_extraction", created, origin_ids=[source.id])
    session.flush()
    from briefready.incremental_quality import run_incremental_quality

    run_incremental_quality(session, project_id, checkpoint="after_intake_extraction")
    return created


def apply_review_repairs(session: Session, project_id: UUID, version: int, repairs, context) -> int:
    """Apply independently reviewed omissions through the same evidence records."""
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None or project.version != version:
        raise ConflictError("Project changed before evidence correction")
    messages = {message["id"]: message for message in context.conversation}
    known = {entry["id"] for entry in decision_definitions()}
    known.update(row["id"] for row in context.decisions)
    known.update(row["decision_id"] for row in context.findings)
    affected: set[str] = set()
    replacements: set[str] = set()
    reviewed_spans: list[EvidenceRecord] = []
    changed: list[RequirementRecord] = []
    for repair in repairs:
        message = messages.get(repair.message_id)
        if message is None or not set(repair.decision_ids) <= known or not repair.quote.strip():
            continue
        offset = message["text"].find(repair.quote)
        if offset < 0 or not repair.statement.strip():
            continue
        from briefready.numeric_normalization import numbers_supported

        if not numbers_supported(repair.statement, repair.quote):
            continue
        if not repair.conditional and re.search(r"\b(?:if possible|maybe|might|unsure|depending on)\b", repair.quote, re.I):
            continue
        origin_id = UUID(repair.message_id)
        origin = session.get(SourceRecord if message["type"] == "source" else AnswerRecord, origin_id)
        if origin is None or origin.project_id != project_id:
            continue
        attributes = repair.model_dump(include=set(FactAttributes.model_fields))
        attributes["correction"] = False  # An omission repair cannot override a confirmed commitment.
        state = "conditional" if repair.conditional else "partial" if repair.remaining_aspects else "resolved"
        links = {key: state for key in repair.decision_ids if key not in context.resolved}
        start, end = offset, offset + len(repair.quote)
        origin_filter = EvidenceRecord.source_id == origin_id if message["type"] == "source" else EvidenceRecord.answer_id == origin_id
        existing = session.scalar(select(RequirementRecord.id).join(
            EvidenceRecord, EvidenceRecord.requirement_id == RequirementRecord.id).where(
                RequirementRecord.project_id == project_id, RequirementRecord.status == "confirmed",
                RequirementRecord.text == repair.statement.strip(),
                EvidenceRecord.requirement_version == RequirementRecord.version,
                EvidenceRecord.start_offset == start, EvidenceRecord.end_offset == end, origin_filter).limit(1))
        if existing is not None:
            continue
        row = RequirementRecord(project_id=project_id, text=repair.statement.strip(), status="confirmed",
                                origin="explicit_requirement", support_note="Independent evidence correction",
                                version=1, decision_coverage={**attributes, "requirement_version": 1, "links": links})
        session.add(row)
        session.flush()
        span = EvidenceRecord(requirement_id=row.id, requirement_version=1,
                                   source_id=origin_id if message["type"] == "source" else None,
                                   answer_id=origin_id if message["type"] == "answer" else None,
                                   start_offset=start, end_offset=end, quote=repair.quote)
        session.add(span)
        affected.update(links)
        affected.update(proof.decision_id for proof in repair.reviewed_aspects)
        if not repair.conditional and not repair.remaining_aspects:
            reviewed_spans.append(span)
            replacements.update(repair.replace_unclear_fact_ids)
        changed.append(row)
    if changed:
        retired, previous_keys = _retire_review_placeholders(session, project_id, reviewed_spans, replacements)
        affected.update(key.removeprefix("decision:") for key in previous_keys if key.startswith("decision:"))
        refresh_recorded_decisions(session, project_id, affected)
        record_scope_change(session, project, "evidence_repair", [*changed, *retired], previous_keys=previous_keys)
        session.flush()
    return project.version


def _retire_review_placeholders(session: Session, project_id: UUID, replacements: list[EvidenceRecord],
                                reviewed_ids: set[str]) -> tuple[list[RequirementRecord], set[str]]:
    if not replacements:
        return [], set()
    spans = defaultdict(list)
    windows = defaultdict(list)
    for span in replacements:
        windows[span.source_id, span.answer_id].append((span.start_offset, span.end_offset))
    pairs = session.execute(select(RequirementRecord, EvidenceRecord).join(
        EvidenceRecord, EvidenceRecord.requirement_id == RequirementRecord.id).where(
            RequirementRecord.project_id == project_id, RequirementRecord.status == "unclear",
            EvidenceRecord.requirement_version == RequirementRecord.version))
    for row, span in pairs:
        spans[row].append(span)
    previous_keys: set[str] = set()
    retired: list[RequirementRecord] = []
    for row, evidence in spans.items():
        data = row.decision_coverage or {}
        if data.get("superseded") or data.get("conditional") or data.get("remaining_aspects"):
            continue
        if not data.get("review_pending") and str(row.id) not in reviewed_ids:
            continue
        # All material portions of every old span must be represented by reviewed repairs.
        for span in evidence:
            uncovered = list(span.quote)
            for start, end in windows[span.source_id, span.answer_id]:
                left, right = max(start - span.start_offset, 0), min(end - span.start_offset, len(uncovered))
                if left < right:
                    uncovered[left:right] = " " * (right - left)
            if re.search(r"\w", "".join(uncovered)):
                break
        else:
            previous_keys.update(requirement_keys(row))
            retired.append(row)
            session.add(RequirementRevisionRecord(requirement_id=row.id, from_version=row.version,
                to_version=row.version + 1, old_text=row.text, new_text=row.text, old_status=row.status,
                new_status=row.status, editor="evidence_repair"))
            row.version += 1
            row.decision_coverage = {**data, "superseded": True, "links": {}, "requirement_version": row.version}
    return retired, previous_keys

