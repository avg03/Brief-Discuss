"""Apply one explicitly reviewed proposal under the caller's project lock."""

from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from briefready.contracts import RequirementStatus
from briefready.decision_coverage import catalog_coverage, refresh_recorded_decisions
from briefready.living_brief import (
    AppliedProposal, ApplyProposal, BoundChange, ImpactPreview, bind_changes, require_current_revision,
    require_draft, reviewed_metadata,
)
from briefready.living_impact import preview_key
from briefready.models import ChangeProposalRecord, EvidenceRecord, ProjectRecord, RequirementRecord
from briefready.project_context import load_project_context
from briefready.repository import ConflictError, add_source
from briefready.requirement_review import apply_requirement_revision
from briefready.scope_events import record_scope_change
from briefready.secondary_store import schedule_living_followups
from briefready.simulation_store import confirmed_features, graph_resolution_ids, scope_fingerprint


def apply_proposal(session: Session, project: ProjectRecord, proposal: ChangeProposalRecord,
                   request: ApplyProposal) -> AppliedProposal:
    if proposal.state == "applied" and proposal.apply_receipt is not None:
        receipt = AppliedProposal.model_validate(proposal.apply_receipt)
        if (request.expected_project_version != receipt.base_revision or
                request.expected_proposal_version != receipt.proposal_version - 1 or
                request.preview_token != proposal.preview_key):
            raise ConflictError("This proposal was already applied with a different preview")
        return receipt
    require_draft(proposal, request.expected_proposal_version)
    require_current_revision(project, proposal.base_revision)
    require_current_revision(project, request.expected_project_version)
    data = load_project_context(session, project.id)
    fingerprint = scope_fingerprint(session, project.id, projection=data)
    if proposal.preview is None:
        raise ConflictError("Review a current impact preview before applying this proposal")
    preview = ImpactPreview.model_validate(proposal.preview)
    token = preview_key(proposal.id, proposal.version, fingerprint, preview.analysis.clarification if preview.analysis else None)
    if token != request.preview_token or token != proposal.preview_key:
        raise ConflictError("Review a current impact preview before applying this proposal")
    if (preview.status != "ready" or not preview.direct_changes or preview.preview_token != token or
            preview.base_revision != proposal.base_revision or preview.proposal_version != proposal.version):
        raise ConflictError("Map the proposed edits and review their impact before applying")
    rebound = bind_changes(data, proposal.id, [change.edit for change in preview.direct_changes])
    expected = proposal.changes
    if preview.analysis is not None:
        analysed = preview.analysis
        if (proposal.changes or analysed.status != "interpreted" or
                len(analysed.evidence) != len(preview.direct_changes)):
            raise ConflictError("Review the interpretation of this request before applying")
        for span in analysed.evidence:
            source = proposal.raw_request if span.source == "request" else analysed.clarification
            if source[span.start:span.end] != span.quote:
                raise ConflictError("The interpreted change no longer matches its source wording")
        expected = [change.model_dump(mode="json") for change in preview.direct_changes]
    if expected != rebound:
        raise ConflictError("The reviewed requirements have changed. Rebase and preview again.")

    before = catalog_coverage(session, project.id, projection=data)
    reopenable = {row.rule_id for row in data.decisions if row.rule_id in preview.reconsider_decisions and row.state == "answered"}
    existing = {row.id: row for row in data.requirements}
    updated_rows = []
    source_ids: list[UUID] = []
    previous_keys = set()
    for index, change in enumerate(preview.direct_changes):
        row = _apply_edit(session, project.id, proposal.id, index, change, existing.get(change.result_requirement_id), source_ids)
        if preview.analysis is not None:
            row.decision_coverage = {**row.decision_coverage,
                                     "living_request_evidence": preview.analysis.evidence[index].model_dump(mode="json")}
        updated_rows.append(row)
        previous_keys.update(change.old_keys)
    session.flush()

    current = load_project_context(session, project.id)
    coverage = catalog_coverage(session, project.id, projection=current)
    conditional = {row.id for row in current.requirements if row.decision_coverage.get("conditional")
                   and row.decision_coverage.get("kind") == "preference"}
    features = [item for item in confirmed_features(session, project.id, projection=current)
                if item.requirement_id not in conditional]
    runtime_resolved = graph_resolution_ids(features)
    affected = set(preview.reconsider_decisions)
    affected.update(key for key in before.statements.keys() | coverage.statements.keys()
                    if set(before.statements.get(key, ())) != set(coverage.statements.get(key, ())))
    refresh_recorded_decisions(session, project.id, affected - (runtime_resolved - set(coverage.resolved)))
    event = record_scope_change(session, project, "living_brief_apply", updated_rows, decisions=affected,
                                previous_keys=previous_keys, origin_ids=[proposal.id, *source_ids],
                                retired_capabilities=preview.removed_capabilities)
    project.living_revision = event.revision
    evidence = {feature.requirement_id: {span.id for span in feature.evidence}
                for feature in features if not feature.private_profile}
    current_evidence = set().union(*evidence.values())
    eligible = [finding for finding in preview.targeted_findings
                if finding.origin == "graph" and set(finding.evidence_ids) <= current_evidence
                and set(finding.evidence_ids) & evidence.get(finding.triggering_requirement_id, set())]
    questions = schedule_living_followups(session, project, proposal.id, eligible, reopenable,
                                          set(coverage.resolved) | runtime_resolved)
    if not any(row.phase == "primary" and row.state == "open" for row in current.questions):
        project.status = "clarifying_secondary" if questions else "review"
    from briefready.incremental_quality import run_incremental_quality

    run_incremental_quality(session, project.id, checkpoint="after_living_brief_change")
    receipt = AppliedProposal(proposal_id=proposal.id, base_revision=proposal.base_revision,
                              applied_revision=event.revision, proposal_version=proposal.version + 1,
                              requirement_ids=[row.id for row in updated_rows], question_ids=[row.id for row in questions])
    proposal.state = "applied"
    proposal.version = receipt.proposal_version
    proposal.apply_receipt = receipt.model_dump(mode="json")
    session.flush()
    return receipt


def _apply_edit(session: Session, project_id: UUID, proposal_id: UUID, index: int,
                change: BoundChange, row: RequirementRecord | None, source_ids: list[UUID]) -> RequirementRecord:
    text = change.edit.text
    prior_metadata = row.decision_coverage if row is not None else None
    if text is None:
        if row is None:
            raise ConflictError("The requirement to remove is unavailable")
        apply_requirement_revision(session, row, row.text, RequirementStatus.UNCLEAR, None)
        row.decision_coverage = {"superseded": True, "private_profile": change.private_profile,
                                 "living_proposal_id": str(proposal_id)}
        return row
    source_id = uuid5(proposal_id, f"source:{index}")
    add_source(session, project_id, text, kind="living_brief_review", source_id=source_id)
    source_ids.append(source_id)
    span = EvidenceRecord(id=uuid5(proposal_id, f"evidence:{index}"), source_id=source_id,
                          start_offset=0, end_offset=len(text), quote=text)
    if row is None:
        if change.prior is not None:
            raise ConflictError("The requirement to revise is unavailable")
        row = RequirementRecord(id=change.result_requirement_id, project_id=project_id, version=1, text=text,
                                status="confirmed", origin="explicit_requirement", support_note="Explicit owner confirmation")
        session.add(row)
        session.flush()
        span.requirement_id, span.requirement_version = row.id, row.version
        session.add(span)
    else:
        if change.prior is None:
            raise ConflictError("The proposal's new requirement ID is already in use")
        apply_requirement_revision(session, row, text, RequirementStatus.CONFIRMED, span)
    row.decision_coverage = {**reviewed_metadata(change, row.version, prior_metadata), "living_proposal_id": str(proposal_id)}
    return row
