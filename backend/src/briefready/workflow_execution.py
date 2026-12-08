"""Claim an automatic workflow step without keeping a transaction open during inference."""

from datetime import timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.engine import Engine

from briefready.brief_store import bound_audit
from briefready.db import session_scope
from briefready.errors import ModelUnavailableError
from briefready.models import BriefVersionRecord, ProjectRecord, SimulationRunRecord, WorkflowStageRecord, now_utc
from briefready.repository import ConflictError

LEASE_DURATION = timedelta(minutes=10)
ATTEMPT_LIMIT = 2


def claim_stage(engine: Engine, project_id: UUID, source_revision: int,
                stage: str, route: str) -> tuple[UUID, UUID] | None:
    input_key = sha256(f"{stage}:{source_revision}:{route}".encode()).hexdigest()
    with session_scope(engine) as session:
        revision = session.scalar(select(ProjectRecord.version).where(ProjectRecord.id == project_id).with_for_update())
        if revision != source_revision:
            raise ConflictError("Project changed before workflow advancement")
        row = session.scalar(select(WorkflowStageRecord).where(WorkflowStageRecord.project_id == project_id,
            WorkflowStageRecord.stage == stage, WorkflowStageRecord.source_revision == source_revision,
            WorkflowStageRecord.input_key == input_key))
        now = now_utc()
        lease = uuid4()
        if row is None:
            row = WorkflowStageRecord(project_id=project_id, stage=stage, source_revision=source_revision,
                                      input_key=input_key, attempts=0)
            session.add(row)
        else:
            if row.status in {"succeeded", "degraded"}:
                return None
            if row.status == "running" and row.lease_until.replace(tzinfo=timezone.utc) > now:
                raise ConflictError("This workflow step is already running; check its status before retrying")
            if row.status in {"failed_terminal", "stale"} or row.attempts >= ATTEMPT_LIMIT:
                raise ConflictError("This workflow step exhausted its retry budget")
        row.status = "running"
        row.error_code = None
        row.attempts += 1
        row.lease_id = lease
        row.lease_until = now + LEASE_DURATION
        session.flush()
        return row.id, lease


def finish_stage(engine: Engine, claim: tuple[UUID, UUID], *, result=None, error: Exception | None = None) -> None:
    row_id, lease_id = claim
    with session_scope(engine) as session:
        row = session.scalar(select(WorkflowStageRecord).where(WorkflowStageRecord.id == row_id).with_for_update())
        if row is None or row.lease_id != lease_id or row.status != "running":
            return
        if error is not None:
            row.status = ("failed_retryable" if isinstance(error, ModelUnavailableError) and error.retryable
                          else "stale" if isinstance(error, ConflictError) else "failed_terminal")
            row.error_code = type(error).__name__
            return
        row.status = "succeeded"
        row.result_id = getattr(result, "id", None)
        if row.stage == "compile_primary":
            project = session.get(ProjectRecord, row.project_id)
            if (project.primary_dialogue or {}).get("compilation", {}).get("status") == "failed":
                row.status = "degraded"
        elif isinstance(result, SimulationRunRecord) and result.result_json.get("discovery_status") == "degraded":
            row.status = "degraded"
        elif isinstance(result, BriefVersionRecord):
            audit = bound_audit(session, result)
            if audit is None or audit.result_json.get("document_audit_status") != "passed":
                row.status = "degraded"
