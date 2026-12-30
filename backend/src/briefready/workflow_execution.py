"""Claim an automatic workflow step without keeping a transaction open during inference."""

from datetime import timedelta, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError, TimeoutError
from sqlalchemy.orm import Session

from briefready.db import session_scope
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.models import BriefVersionRecord, ProjectRecord, SimulationRunRecord, WorkflowStageRecord, now_utc
from briefready.public_trial import TrialUnavailable
from briefready.repository import ConflictError
from briefready.workflow_metrics import logger

LEASE_DURATION = timedelta(minutes=10)
ATTEMPT_LIMIT = 2
_active_lease: ContextVar[tuple[UUID, UUID] | None] = ContextVar("workflow_lease", default=None)


@contextmanager
def stage_lease(claim: tuple[UUID, UUID]):
    token = _active_lease.set(claim)
    try:
        yield
    finally:
        _active_lease.reset(token)


def assert_stage_lease(session: Session, project_id: UUID) -> None:
    """Fence result writes inside the transaction that owns the project row lock."""
    claim = _active_lease.get()
    if claim is None:
        return
    row = session.get(WorkflowStageRecord, claim[0], with_for_update=True)
    if (row is None or row.project_id != project_id or row.lease_id != claim[1] or row.status != "running"
            or row.lease_until.replace(tzinfo=timezone.utc) <= now_utc()):
        logger.info("stage_stale_write_rejected project_id=%s execution_id=%s", project_id, claim[0])
        raise ConflictError("Workflow execution expired. Reopen the current step to try again.")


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
            logger.info("workflow_recovery_claimed project_id=%s revision=%s stage=%s execution_id=%s",
                        project_id, source_revision, stage, row.id)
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
            sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None) or ""
            transient_db = isinstance(error, SQLAlchemyError) and (
                isinstance(error, TimeoutError) or getattr(error, "connection_invalidated", False)
                or sqlstate.startswith("08") or sqlstate in {"40001", "40P01", "57P01", "53300"}
            )
            if isinstance(error, TrialUnavailable):
                retryable, code = True, error.code
                row.attempts -= 1
            elif isinstance(error, ModelUnavailableError):
                retryable, code = error.retryable, error.failure.code
            elif isinstance(error, ModelOutputError):
                retryable, code = error.retryable, "malformed_model_response"
            elif isinstance(error, ConflictError):
                retryable, code = False, "superseded_revision"
            elif isinstance(error, SQLAlchemyError):
                retryable, code = transient_db, "database_transaction_failed"
            else:
                retryable, code = False, "terminal_execution_failure"
            row.status = "failed_retryable" if retryable else "stale" if isinstance(error, ConflictError) else "failed_terminal"
            row.error_code = code
            logger.info("workflow_stage_failed project_id=%s revision=%s stage=%s execution_id=%s code=%s status=%s",
                        row.project_id, row.source_revision, row.stage, row.id, code, row.status)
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
            from briefready.brief_store import bound_audit

            audit = bound_audit(session, result)
            if audit is None or audit.result_json.get("document_audit_status") != "passed":
                row.status = "degraded"
