"""Record stage latency and provider attempts without logging client content."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import UUID

logger = logging.getLogger("uvicorn.error.workflow")
_metrics: ContextVar[tuple[dict, ...]] = ContextVar("workflow_metrics", default=())

def log_recovery(event: str, *, role: str | None = None, code: str | None = None) -> None:
    active = _metrics.get()
    scope = active[-1] if active else {}
    logger.info("recovery event=%s stage=%s project_id=%s role=%s code=%s",
                event, scope.get("stage"), scope.get("project_id"), role, code)


def record_provider_attempt() -> None:
    for metrics in _metrics.get():
        metrics["attempts"] += 1


def record_model_call() -> None:
    for metrics in _metrics.get():
        metrics["calls"] += 1


def record_token_usage(value: int | None) -> None:
    if value is not None:
        for metrics in _metrics.get():
            metrics["tokens"] = (metrics["tokens"] or 0) + value


def log_provider_attempt(provider, model, endpoint, schema, attempt, limit, size, elapsed_ms, timeout, outcome):
    active = _metrics.get()
    for metrics in active:
        metrics["provider_ms"] += elapsed_ms
    scope = active[-1] if active else {}
    logger.info(
        "provider_attempt provider=%s deployment=%s schema=%s stage=%s project_id=%s "
        "attempt=%d limit=%d payload_bytes=%d elapsed_ms=%.0f connect_timeout_s=%s read_timeout_s=%s outcome=%s",
        provider, model, schema, scope.get("stage"), scope.get("project_id"),
        attempt, limit, size, elapsed_ms, getattr(timeout, "connect", timeout),
        getattr(timeout, "read", timeout), outcome,
    )


@contextmanager
def measure_stage(stage: str, project_id: UUID, *, timings: dict[str, int] | None = None):
    start = perf_counter()
    metrics = {"attempts": 0, "calls": 0, "tokens": None, "provider_ms": 0.0, "stage": stage, "project_id": project_id}
    token = _metrics.set((*_metrics.get(), metrics))
    outcome = "failed"
    try:
        yield
        outcome = "completed"
    finally:
        _metrics.reset(token)
        elapsed = (perf_counter() - start) * 1000
        if timings is not None:
            timings[f"{stage}_ms"] = round(elapsed)
            timings[f"{stage}_provider_ms"] = round(metrics["provider_ms"])
        logger.info("workflow_stage=%s project_id=%s duration_ms=%.0f provider_ms=%.0f model_calls=%d model_attempts=%d tokens=%s outcome=%s",
                    stage, project_id, elapsed, metrics["provider_ms"], metrics["calls"], metrics["attempts"],
                    metrics["tokens"], outcome)
