"""Bounded Redis projection. PostgreSQL is the source for every cached revision."""

import os
from functools import lru_cache
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine

from briefready.db import session_scope
from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord, RequirementRecord, ScopeEventRecord, WorkflowDoubtRecord
from briefready.primary_selection import business_context_profile
from briefready.primary_state import reconciled_slots
from briefready.public_trial import trial_scope
from briefready.repository import ConflictError, NotFoundError
from briefready.scope_dependencies import affected_scope, capability_dependencies
from briefready.scope_events import requirement_keys
from briefready.workflow_metrics import logger, measure_stage


class RedisClient(Protocol):
    def get(self, key: str) -> str | None: ...
    def eval(self, script: str, numkeys: int, *args: str | int) -> object: ...


class MemoryFact(BaseModel):
    id: UUID
    version: int
    keys: list[str]


class MemoryDecision(BaseModel):
    id: str
    state: str


class MemoryDoubt(BaseModel):
    id: UUID
    question_id: UUID | None
    source_revision: int


class ProjectMemory(BaseModel):
    project_id: UUID
    revision: int
    status: str
    facts: list[MemoryFact]
    decisions: list[MemoryDecision]
    questions: list[UUID]
    doubts: list[MemoryDoubt] = Field(default_factory=list)
    recent_events: list[UUID]
    affected_keys: list[str]
    domains: list[str] = Field(default_factory=list)
    capabilities: dict[str, str] = Field(default_factory=dict)
    business_mode: str | None = None
    slots_summary: dict[str, str] = Field(default_factory=dict)


# One key and one atomic write keep related projections in the same revision.
_PUBLISH = """
local previous = redis.call('GET', KEYS[1])
if previous then
    local ok, decoded = pcall(cjson.decode, previous)
    if ok and type(decoded) == 'table' and type(decoded.revision) == 'number'
        and decoded.revision > tonumber(ARGV[1]) then
        return 0
    end
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""


@lru_cache(maxsize=1)
def _redis_from_url(url: str) -> tuple[RedisClient, type[Exception]]:
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.exceptions import RedisError
    from redis.retry import Retry

    return Redis.from_url(url, decode_responses=True, socket_timeout=0.2, socket_connect_timeout=0.2,
                          retry=Retry(NoBackoff(), 0)), RedisError


def _memory_limit(setting: str, default: int, upper: int) -> int:
    try:
        return max(1, min(upper, int(os.getenv(setting, str(default)))))
    except ValueError:
        return default


def project_memory(engine: Engine, project_id: UUID, revision: int) -> ProjectMemory:
    """Read through the cache for a revision already authorized by the caller."""
    url = "" if trial_scope.get() is not None else os.getenv("BRIEFREADY_WORKING_MEMORY_URL", "").strip()
    client = None
    limit = _memory_limit("BRIEFREADY_MEMORY_FACT_LIMIT", 32, 64)
    key = f"briefready:scope:v1:{project_id}:{limit}"
    if url:
        try:
            client, redis_error = _redis_from_url(url)
        except (ImportError, ValueError):
            logger.warning("working_memory_configuration_unavailable")
    if client is not None:
        try:
            with measure_stage("working_memory_lookup", project_id):
                raw = client.get(key)
                if raw is not None:
                    cached = ProjectMemory.model_validate_json(raw)
                    if cached.project_id == project_id and cached.revision == revision:
                        return cached
        except (redis_error, ValidationError, UnicodeError):
            logger.info("working_memory_cache_read_failed project_id=%s", project_id)

    snapshot = _load_project_memory(engine, project_id, revision, limit=limit)
    if client is not None:
        logger.info("working_memory_reconstructed project_id=%s revision=%s", project_id, revision)
        try:
            with measure_stage("working_memory_publish", project_id):
                ttl = _memory_limit("BRIEFREADY_MEMORY_TTL_SECONDS", 900, 3600)
                client.eval(_PUBLISH, 1, key, revision, snapshot.model_dump_json(), ttl)
        except redis_error:
            logger.info("working_memory_cache_write_failed project_id=%s", project_id)
    return snapshot


def _load_project_memory(engine: Engine, project_id: UUID, revision: int, *, limit: int) -> ProjectMemory:
    with session_scope(engine) as session:
        project = session.get(ProjectRecord, project_id)
        if project is None:
            raise NotFoundError("Project not found")
        if project.version != revision:
            raise ConflictError("Project changed before reading working memory")
        rows = session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id,
            RequirementRecord.status == "confirmed").order_by(RequirementRecord.updated_at.desc(),
            RequirementRecord.id).limit(2 * limit))
        facts = [MemoryFact(id=row.id, version=row.version, keys=sorted(requirement_keys(row))) for row in rows
                 if not (row.decision_coverage or {}).get("superseded")
                 and not (row.decision_coverage or {}).get("review_pending")][:limit]
        decisions = [MemoryDecision(id=key, state=state) for key, state in session.execute(
            select(DecisionRecord.rule_id, DecisionRecord.state).where(DecisionRecord.project_id == project_id,
                DecisionRecord.rule_id.is_not(None)).order_by(DecisionRecord.updated_at.desc(), DecisionRecord.id).limit(64))]
        questions = list(session.scalars(select(QuestionRecord.id).where(QuestionRecord.project_id == project_id,
            QuestionRecord.state == "open").order_by(QuestionRecord.created_at, QuestionRecord.id).limit(16)))
        doubt_rows = session.scalars(select(WorkflowDoubtRecord).where(WorkflowDoubtRecord.project_id == project_id,
            WorkflowDoubtRecord.state.in_(("pending", "claimed"))).order_by(
                WorkflowDoubtRecord.source_revision.desc(), WorkflowDoubtRecord.id).limit(16))
        doubts = [MemoryDoubt(id=row.id, question_id=row.question_id, source_revision=row.source_revision)
                  for row in doubt_rows]
        recent_events = list(session.scalars(select(ScopeEventRecord).where(ScopeEventRecord.project_id == project_id)
            .order_by(ScopeEventRecord.revision.desc()).limit(16)))
        if session.scalar(select(ProjectRecord.version).where(ProjectRecord.id == project_id)) != revision:
            raise ConflictError("Project changed while reading working memory")
        affected = sorted(affected_scope(recent_events[0], capability_dependencies()))[:128] if recent_events else []
        dialogue = project.primary_dialogue or {}
        profile = business_context_profile(dialogue) if dialogue else {}
        caps_summary = {
            key: data.get("status", "unknown")
            for key, data in sorted((dialogue.get("capabilities") or {}).items())
            if isinstance(data, dict)
        }
        for fact in facts:
            for item_key in fact.keys:
                if item_key.startswith("capability:"):
                    cap = item_key.removeprefix("capability:")
                    caps_summary.setdefault(cap, "active")
        slots_summary = (
            {slot_id: slot_data.get("status", "unknown") for slot_id, slot_data in sorted(reconciled_slots(dialogue).items())}
            if dialogue else {}
        )
        return ProjectMemory(
            project_id=project_id, revision=revision, status=project.status, facts=facts,
            decisions=decisions, questions=questions, doubts=doubts,
            recent_events=[event.id for event in recent_events],
            affected_keys=affected,
            domains=profile.get("domains", []),
            capabilities=caps_summary,
            business_mode=profile.get("mode"),
            slots_summary=slots_summary,
        )
