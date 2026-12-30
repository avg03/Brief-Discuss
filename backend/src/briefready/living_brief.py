"""Revision-bound Living Brief draft changes and stored preview contracts."""

from datetime import datetime, timezone
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import simulation_capabilities
from briefready.client_input import ClientText
from briefready.dependency_graph import load_dependency_graph
from briefready.models import ChangeProposalRecord, ProjectRecord
from briefready.planner import load_domain_rules
from briefready.project_context import ProjectContext, load_project_context
from briefready.prompt_data import data_json
from briefready.repository import ConflictError, NotFoundError
from briefready.scope_events import requirement_keys
from briefready.simulation import Finding
from briefready.simulation_store import private_profile_requirement
from briefready.workflow_solver import SolverResult


ChangeKind = Literal["add", "modify", "remove", "exclude", "correct_evidence", "change_policy",
                     "introduce_capability", "change_scope"]


class ChangeEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: ChangeKind
    requirement_id: UUID | None = None
    expected_requirement_version: int | None = Field(default=None, ge=1)
    text: ClientText | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_operation(self):
        if self.kind in {"add", "introduce_capability"}:
            if self.requirement_id is not None or self.expected_requirement_version is not None:
                raise ValueError("An addition cannot replace an existing requirement")
        elif self.requirement_id is None or self.expected_requirement_version is None:
            raise ValueError("Select an existing requirement and its current version for this change")
        if (self.kind == "remove") != (self.text is None):
            raise ValueError("Removal has no replacement text. Other changes require the proposed wording")
        return self


class CreateProposal(BaseModel):
    expected_project_version: int = Field(ge=1)
    raw_request: ClientText = Field(min_length=1, max_length=6000)
    changes: list[ChangeEdit] = Field(default_factory=list, max_length=8)


class ProposalVersion(BaseModel):
    expected_proposal_version: int = Field(ge=1)


class PreviewRequest(ProposalVersion):
    expected_project_version: int = Field(ge=1)


class AnalysePreviewRequest(PreviewRequest):
    interpret: bool = False
    clarification: ClientText | Literal[""] = Field(default="", max_length=4000)


class EditProposal(PreviewRequest):
    changes: list[ChangeEdit] = Field(max_length=8)


class ApplyProposal(PreviewRequest):
    confirm_apply: Literal[True]
    preview_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class AppliedProposal(BaseModel):
    proposal_id: UUID
    base_revision: int
    applied_revision: int
    proposal_version: int
    requirement_ids: list[UUID]
    question_ids: list[UUID]


class PriorRequirement(BaseModel):
    text: str
    status: str
    version: int
    evidence_ids: list[UUID]


class BoundChange(BaseModel):
    edit: ChangeEdit
    result_requirement_id: UUID
    prior: PriorRequirement | None
    old_keys: list[str]
    proposed_keys: list[str]
    excluded_capabilities: list[str]
    private_profile: bool = False


def reviewed_metadata(change: BoundChange, version: int, previous: dict | None = None) -> dict:
    metadata = {key: value for key, value in (previous or {}).items() if key in {"kind", "fact_key"}}
    if change.edit.kind == "exclude":
        metadata["kind"] = "exclusion"
    return {**metadata, "requirement_version": version, "private_profile": change.private_profile,
            "reviewed_capabilities": [f"exclude:{item}" for item in change.excluded_capabilities]}


class ImpactPath(BaseModel):
    key: str
    path: list[str]
    change_indexes: list[int]


class PreviewFinding(BaseModel):
    decision_id: str
    question: str
    requirement_id: UUID
    evidence_ids: list[UUID]
    critical: bool
    scenario_trace_id: str | None = None


class RequirementImpact(BaseModel):
    requirement_id: UUID
    text: str
    evidence_ids: list[UUID]
    dependency_keys: list[str]


class ProposedEvidence(BaseModel):
    id: UUID
    change_index: int
    quote: str


class RequestEvidence(BaseModel):
    source: Literal["request", "clarification"]
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    quote: str = Field(min_length=1, max_length=6000)


class ChangeAnalysis(BaseModel):
    status: Literal["interpreted", "needs_clarification", "unavailable"]
    summary: str = ""
    clarification: str = ""
    questions: list[str] = Field(default_factory=list)
    evidence: list[RequestEvidence] = Field(default_factory=list)


class ImpactPreview(BaseModel):
    status: Literal["ready", "needs_mapping"]
    base_revision: int
    proposal_version: int
    preview_token: str | None = None
    direct_changes: list[BoundChange] = Field(default_factory=list)
    analysis: ChangeAnalysis | None = None
    proposed_evidence: list[ProposedEvidence] = Field(default_factory=list)
    dependency_impacts: list[ImpactPath] = Field(default_factory=list)
    introduced_capabilities: list[str] = Field(default_factory=list)
    removed_capabilities: list[str] = Field(default_factory=list)
    affected_workflows: list[str] = Field(default_factory=list)
    introduced_workflows: list[str] = Field(default_factory=list)
    removed_workflows: list[str] = Field(default_factory=list)
    affected_requirements: list[RequirementImpact] = Field(default_factory=list)
    unaffected_requirement_ids: list[UUID] = Field(default_factory=list)
    unmapped_change_indexes: list[int] = Field(default_factory=list)
    reconsider_decisions: list[str] = Field(default_factory=list)
    new_findings: list[PreviewFinding] = Field(default_factory=list)
    targeted_findings: list[Finding] = Field(default_factory=list)
    resolved_finding_ids: list[str] = Field(default_factory=list)
    retired_finding_ids: list[str] = Field(default_factory=list)
    mapping_suggestions: list[RequirementImpact] = Field(default_factory=list)
    suggested_workflows: list[str] = Field(default_factory=list)
    symbolic_coverage: str = "not_run"
    grounded_rule_count: int = 0
    compiler_status: str | None = None
    recompiled_groups: int = 0
    reused_groups: int = 0
    scenarios_rerun: int = 0
    reused_workflows: int = 0
    consistency: SolverResult | None = None


class ProposalView(BaseModel):
    id: UUID
    project_version: int
    base_revision: int
    version: int
    state: Literal["draft", "discarded", "applied"]
    stale: bool
    raw_request: str
    changes: list[BoundChange]
    preview: ImpactPreview | None
    application: AppliedProposal | None
    created_at: datetime
    updated_at: datetime


def view(proposal: ChangeProposalRecord, project_version: int) -> ProposalView:
    created = proposal.created_at
    updated = proposal.updated_at
    return ProposalView(id=proposal.id, project_version=project_version, base_revision=proposal.base_revision,
                        version=proposal.version, state=proposal.state,
                        stale=proposal.state == "draft" and proposal.base_revision != project_version,
                        raw_request=proposal.raw_request, changes=proposal.changes, preview=proposal.preview,
                        application=proposal.apply_receipt,
                        created_at=created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created,
                        updated_at=updated.replace(tzinfo=timezone.utc) if updated.tzinfo is None else updated)


def load_proposal(session: Session, project_id: UUID, proposal_id: UUID) -> ChangeProposalRecord:
    row = session.get(ChangeProposalRecord, proposal_id)
    if row is None or row.project_id != project_id:
        raise NotFoundError("Change proposal not found")
    return row


def require_draft(proposal: ChangeProposalRecord, expected_version: int) -> None:
    if proposal.version != expected_version or proposal.state != "draft":
        raise ConflictError("Change proposal has changed or was closed. Refresh before editing.")


def require_current_revision(project: ProjectRecord, expected_revision: int) -> None:
    if project.version != expected_revision:
        raise ConflictError("Project changed. Review the current requirements before retrying the proposal.")


def bind_changes(data: ProjectContext, proposal_id: UUID, edits: list[ChangeEdit]) -> list[dict]:
    requirements = {row.id: row for row in data.requirements if not row.decision_coverage.get("superseded")}
    targets = [edit.requirement_id for edit in edits if edit.requirement_id]
    if len(targets) != len(set(targets)):
        raise ConflictError("A proposal can change each existing requirement once")
    graph = load_dependency_graph()
    profile_ids = {rule.id for rule in load_domain_rules().decisions if rule.profile}
    changes = []
    for index, edit in enumerate(edits):
        prior = None
        old_keys: set[str] = set()
        private = False
        result_id = uuid5(proposal_id, f"requirement:{index}")
        if edit.requirement_id:
            current = requirements.get(edit.requirement_id)
            if current is None or current.version != edit.expected_requirement_version:
                raise ConflictError("A selected requirement changed or is unavailable in this project")
            result_id = current.id
            private = private_profile_requirement(data, current, profile_ids)
            if not private:
                old_keys = requirement_keys(current)
            prior = PriorRequirement(text=current.text, status=current.status, version=current.version,
                                     evidence_ids=[item.id for item in data.evidence.get((current.id, current.version), [])])
        active, excluded = simulation_capabilities(edit.text, [edit.text], graph) if edit.text and not private else (set(), set())
        changes.append(BoundChange(edit=edit, result_requirement_id=result_id, prior=prior, old_keys=sorted(old_keys),
                                  proposed_keys=sorted(f"capability:{key}" for key in active | excluded),
                                  excluded_capabilities=sorted(excluded), private_profile=private).model_dump(mode="json"))
    return changes


def create_proposal(session: Session, project: ProjectRecord, key: str, request: CreateProposal) -> ChangeProposalRecord:
    digest = sha256(data_json(request.model_dump(mode="json")).encode()).hexdigest()
    current = session.scalar(select(ChangeProposalRecord).where(ChangeProposalRecord.project_id == project.id,
                                                                ChangeProposalRecord.idempotency_key == key))
    if current is not None:
        if current.initial_digest != digest:
            raise ConflictError("This idempotency key is already used for a different proposal")
        return current
    require_current_revision(project, request.expected_project_version)
    proposal_id = uuid4()
    changes = bind_changes(load_project_context(session, project.id), proposal_id, request.changes)
    row = ChangeProposalRecord(id=proposal_id, project_id=project.id, idempotency_key=key, initial_digest=digest,
                               raw_request=request.raw_request, base_revision=project.version, changes=changes)
    session.add(row)
    session.flush()
    return row


def update_proposal(session: Session, project: ProjectRecord, row: ChangeProposalRecord,
                    request: EditProposal) -> ChangeProposalRecord:
    require_draft(row, request.expected_proposal_version)
    require_current_revision(project, request.expected_project_version)
    changes = bind_changes(load_project_context(session, project.id), row.id, request.changes)
    if row.base_revision != project.version or row.changes != changes:
        row.changes = changes
        row.base_revision = project.version
        row.version += 1
        row.preview = row.preview_key = None
        session.flush()
    return row
