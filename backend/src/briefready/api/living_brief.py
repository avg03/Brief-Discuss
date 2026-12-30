"""Owner-only Living Brief proposal and preview routes."""

from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.common import engine, hidden_access_error, owner_token
from briefready.config import living_brief_enabled
from briefready.db import session_scope
from briefready.errors import ModelUnavailableError
from briefready.input_screening import screen_input
from briefready.living_brief import (
    AnalysePreviewRequest, AppliedProposal, ApplyProposal, BoundChange, CreateProposal, EditProposal, ImpactPreview,
    ProposalVersion, ProposalView, bind_changes, create_proposal,
    load_proposal, require_current_revision, require_draft, update_proposal, view,
)
from briefready.living_apply import apply_proposal
from briefready.living_impact import evaluate_preview, prepare_preview, preview_key
from briefready.living_interpretation import interpret_request, interpretation_candidates
from briefready.models import ChangeProposalRecord, ProjectRecord, WorkflowStageRecord
from briefready.project_context import load_project_context
from briefready.repository import ConflictError, NotFoundError
from briefready.review_service import _post_primary_provider
from briefready.security import ProjectAccessDenied, require_project_owner
from briefready.simulation_store import scope_fingerprint
from briefready.workflow_execution import claim_stage, finish_stage
from briefready.workflow_metrics import measure_stage
from briefready.working_memory import project_memory


router = APIRouter(prefix="/api/projects/{project_id}/change-proposals", tags=["living brief"])


@contextmanager
def _owner_project(project_id: UUID, authorization: str | None, *, lock: bool = False):
    if not living_brief_enabled():
        raise HTTPException(status_code=404, detail="Living Brief proposals are unavailable")
    try:
        with session_scope(engine()) as session:
            project = require_project_owner(session, project_id, owner_token(authorization))
            if lock:
                project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id)
                                         .with_for_update().execution_options(populate_existing=True))
                if project is None:
                    raise ProjectAccessDenied("Project not found")
            yield session, project
    except ProjectAccessDenied as exc:
        raise hidden_access_error() from exc
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc


@router.post("", response_model=ProposalView, status_code=201)
def create_change(project_id: UUID, request: CreateProposal,
                  key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"\S")],
                  authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization, lock=True) as (session, project):
        screen_input("What should change in the project?", request.raw_request, *(change.text for change in request.changes))
        return view(create_proposal(session, project, key, request), project.version)


@router.get("", response_model=list[ProposalView])
def list_changes(project_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token"),
                 limit: int = Query(default=20, ge=1, le=50), offset: int = Query(default=0, ge=0)):
    with _owner_project(project_id, authorization) as (session, project):
        rows = session.scalars(select(ChangeProposalRecord).where(ChangeProposalRecord.project_id == project_id)
                               .order_by(ChangeProposalRecord.created_at.desc(), ChangeProposalRecord.id.desc())
                               .limit(limit).offset(offset))
        return [view(row, project.version) for row in rows]


@router.get("/{proposal_id}", response_model=ProposalView)
def get_change(project_id: UUID, proposal_id: UUID, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization) as (session, project):
        return view(load_proposal(session, project_id, proposal_id), project.version)


@router.patch("/{proposal_id}", response_model=ProposalView)
def edit_change(project_id: UUID, proposal_id: UUID, request: EditProposal, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization, lock=True) as (session, project):
        row = load_proposal(session, project_id, proposal_id)
        screen_input("What should change in the project?", *(change.text for change in request.changes))
        return view(update_proposal(session, project, row, request), project.version)


@router.post("/{proposal_id}/discard", response_model=ProposalView)
def discard_change(project_id: UUID, proposal_id: UUID, request: ProposalVersion, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization, lock=True) as (session, project):
        row = load_proposal(session, project_id, proposal_id)
        if row.state == "discarded" and request.expected_proposal_version == row.version - 1:
            return view(row, project.version)
        require_draft(row, request.expected_proposal_version)
        row.state = "discarded"
        row.version += 1
        session.flush()
        return view(row, project.version)


@router.post("/{proposal_id}/apply", response_model=AppliedProposal)
def apply_change(project_id: UUID, proposal_id: UUID, request: ApplyProposal, authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization, lock=True) as (session, project):
        return apply_proposal(session, project, load_proposal(session, project_id, proposal_id), request)


@router.post("/{proposal_id}/preview", response_model=ImpactPreview)
def preview_change(project_id: UUID, proposal_id: UUID, request: AnalysePreviewRequest,
                   authorization: str | None = Header(default=None, alias="X-Project-Token")):
    with _owner_project(project_id, authorization) as (session, project):
        row = load_proposal(session, project_id, proposal_id)
        require_draft(row, request.expected_proposal_version)
        require_current_revision(project, row.base_revision)
        require_current_revision(project, request.expected_project_version)
        data = load_project_context(session, project_id)
        require_current_revision(data.project, request.expected_project_version)
        fingerprint = scope_fingerprint(session, project_id, projection=data)
        clarification = request.clarification.strip() if request.interpret and not row.changes else None
        key = preview_key(row.id, row.version, fingerprint, clarification)
        observed_preview_key = row.preview_key
        if row.preview_key == key and row.preview is not None:
            prior = ImpactPreview.model_validate(row.preview)
            if prior.analysis is None or prior.analysis.status != "unavailable":
                return prior
        if clarification is None:
            inputs = prepare_preview(session, data, row, fingerprint)
        else:
            raw_request = row.raw_request
            screen_input("What should change in the project?", raw_request, clarification or None)
            candidates = interpretation_candidates(session, data, raw_request + "\n" + clarification)

    db = engine()
    try:
        claim = claim_stage(db, project_id, request.expected_project_version, "living_preview",
                            f"{key}:{observed_preview_key if observed_preview_key != key else None}")
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Project database is unavailable") from exc
    if claim is None:
        with _owner_project(project_id, authorization) as (session, project):
            row = load_proposal(session, project_id, proposal_id)
            require_draft(row, request.expected_proposal_version)
            require_current_revision(project, request.expected_project_version)
            if row.preview_key == key and row.preview is not None:
                return ImpactPreview.model_validate(row.preview)
            raise ConflictError("The completed preview is unavailable. Refresh the proposal.")

    try:
        if clarification is not None:
            with measure_stage("living_change_interpretation", project_id):
                try:
                    memory = project_memory(db, project_id, request.expected_project_version)
                except ConflictError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                memory_keys = {(fact.id, fact.version): fact.keys for fact in memory.facts}
                candidates = [candidate.model_copy(update={"context_keys": sorted(set(candidate.context_keys) |
                              set(memory_keys.get((candidate.id, candidate.version), [])))[:20]})
                              for candidate in candidates]
                edits, analysis = interpret_request(raw_request, clarification, candidates,
                    _post_primary_provider("living_interpretation", request_timeout=15))
            with _owner_project(project_id, authorization) as (session, project):
                row = load_proposal(session, project_id, proposal_id)
                require_draft(row, request.expected_proposal_version)
                require_current_revision(project, request.expected_project_version)
                data = load_project_context(session, project_id)
                if scope_fingerprint(session, project_id, projection=data) != fingerprint:
                    raise ConflictError("Project changed during analysis. Retry the preview.")
                bound = [BoundChange.model_validate(item) for item in bind_changes(data, row.id, edits)]
                inputs = prepare_preview(session, data, row, fingerprint, interpreted=bound, analysis=analysis)
        result = inputs if isinstance(inputs, ImpactPreview) else evaluate_preview(inputs)
        proposed_evidence = {item.id for item in result.proposed_evidence}
        if (result.analysis and result.consistency and result.consistency.status == "unsat"
                and proposed_evidence.intersection(result.consistency.evidence_ids)):
            result.status = "needs_mapping"
            result.analysis.status = "needs_clarification"
            result.analysis.questions.append("Some proposed workflow rules conflict. Which policy should take precedence?")
        result.preview_token = key
        with _owner_project(project_id, authorization, lock=True) as (session, project):
            row = load_proposal(session, project_id, proposal_id)
            require_draft(row, request.expected_proposal_version)
            require_current_revision(project, request.expected_project_version)
            lease = session.scalar(select(WorkflowStageRecord).where(WorkflowStageRecord.id == claim[0]).with_for_update())
            if lease is None or lease.lease_id != claim[1] or lease.status != "running":
                raise ConflictError("Preview was superseded. Refresh before retrying.")
            if scope_fingerprint(session, project_id) != fingerprint:
                raise ConflictError("Project or review configuration changed during preview. Retry the preview.")
            if row.preview_key != observed_preview_key:
                raise ConflictError("Another preview was saved while this one was running. Reload the proposal.")
            row.preview = result.model_dump(mode="json")
            row.preview_key = key
    except Exception as exc:
        error = ConflictError(str(exc.detail)) if isinstance(exc, HTTPException) and exc.status_code == 409 else exc
        finish_stage(db, claim, error=error)
        raise
    if result.analysis and result.analysis.status == "unavailable":
        finish_stage(db, claim, error=ModelUnavailableError("Change interpretation unavailable"))
    else:
        finish_stage(db, claim)
    return result
