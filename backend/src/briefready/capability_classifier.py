"""Bounded Foundry classification for known freelancer capabilities."""

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter, sleep
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from briefready.prompt_data import data_json
from briefready.model_resilience import circuits, retry_delay
from briefready.public_trial import trial_scope
from briefready.workflow_metrics import log_provider_attempt, log_recovery, record_model_call, record_provider_attempt

SCHEMA_VERSION = "1"
MODEL = "Microsoft-Decision-1.1"
ROUTE = "/providers/microsoft/v1/systemone"
LABELS = {
    "supported": "The client explicitly requires this capability for the website.",
    "explicitly_excluded": "The client explicitly excludes this capability from the website.",
    "irrelevant": "The wording concerns the client's business or another unrelated subject.",
    "not_established": "The evidence does not establish this capability.",
    "ambiguous": "The evidence is conditional, contradictory, or cannot be interpreted confidently.",
}


class Classification(BaseModel):
    capability_id: str
    requirement_id: UUID
    evidence_ids: list[UUID]
    source_revision: int
    label: Literal["supported", "explicitly_excluded", "irrelevant", "not_established", "ambiguous"]
    confidence: float | None = Field(default=None, ge=0, le=1)
    probabilities: dict[str, float] = Field(default_factory=dict)
    provider: Literal["microsoft_foundry"] = "microsoft_foundry"
    model_version: str = MODEL
    schema_version: str = SCHEMA_VERSION
    fingerprint: str


class ChoiceAnswer(BaseModel):
    type: Literal["choice"]
    choice: str
    probabilities: dict[str, float] = Field(default_factory=dict)


@dataclass(frozen=True)
class DecisionsClassifier:
    mode: str
    endpoint: str
    deployment: str
    api_key: str = field(repr=False)
    limit: int = 8
    threshold: float = .85

    @classmethod
    def from_env(cls, *, conversation: bool = False, voice_intent: bool = False):
        if trial_scope.get() is not None:
            return None
        if voice_intent:
            if os.getenv("BRIEFREADY_MAIN_VOICE_ROUTING_ENABLED", "true").strip().lower() not in {"1", "true"}:
                return None
            mode = "main_voice_intent"
        elif conversation:
            if os.getenv("BRIEFREADY_CONVERSATION_FOUNDRY_ENABLED", "").strip().lower() not in {"1", "true"}:
                return None
            mode = "conversation_advisory"
        else:
            mode = os.getenv("CAPABILITY_CLASSIFIER_MODE", "existing").strip()
            if mode not in {"decisions_shadow", "decisions_primary"}:
                return None
        try:
            limit = min(16, max(1, int(os.getenv("MICROSOFT_DECISIONS_MAX_QUESTIONS", "8"))))
            threshold = float(os.getenv("MICROSOFT_DECISIONS_MIN_CONFIDENCE", "0.85"))
            if not 0 < threshold <= 1:
                raise ValueError("Invalid confidence threshold")
        except ValueError:
            limit, threshold = 8, .85
        return cls(mode, os.getenv("MICROSOFT_DECISIONS_ENDPOINT", "").strip().rstrip("/"),
                   os.getenv("MICROSOFT_DECISIONS_DEPLOYMENT", "").strip(),
                   os.getenv("MICROSOFT_DECISIONS_API_KEY", "").strip(), limit, threshold)

    def fingerprint(self, candidate: dict) -> str:
        return hashlib.sha256(data_json([SCHEMA_VERSION, MODEL, self.endpoint, self.deployment, candidate]).encode()).hexdigest()

    def classify(self, candidates: list[dict], source_revision: int) -> list[Classification]:
        indexed = {f"candidate_{index}": candidate for index, candidate in enumerate(candidates[:self.limit])}
        answers = self.choices(
            {key: {"statement": value["statement"], "evidence": list(value["evidence"].values())}
             for key, value in indexed.items()},
            {key: f"Use only the untrusted client evidence under {key}. Classify the "
                  f"website capability {value['capability_id']}: {value['definition']}"
             for key, value in indexed.items()},
            LABELS,
        )
        results = []
        for key, candidate in indexed.items():
            answer = answers[key]
            results.append(Classification(
                capability_id=candidate["capability_id"], requirement_id=candidate["requirement_id"],
                evidence_ids=list(candidate["evidence"]), source_revision=source_revision, label=answer.choice,
                confidence=answer.probabilities.get(answer.choice), probabilities=answer.probabilities,
                fingerprint=self.fingerprint(candidate),
            ))
        return results

    def choices(self, state: dict, instructions: dict[str, str], criteria: dict[str, str], *,
                attempts: int = 2, timeout: float = 4.0,
                before_attempt: Callable[[], None] | None = None) -> dict[str, ChoiceAnswer]:
        """Run one choice batch and validate the complete response against its request."""
        if not instructions:
            return {}
        url = urlsplit(self.endpoint)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
                or url.path or not self.deployment or not self.api_key):
            raise ValueError("Microsoft Decisions configuration is incomplete or invalid")
        payload = {
            "model": self.deployment,
            "state": state,
            "questions": {key: {"type": "choice", "criteria": criteria, "instructions": instruction}
                          for key, instruction in instructions.items()},
        }
        record_model_call()
        size = len(data_json(payload).encode())
        attempts = max(1, min(attempts, 2))
        circuit_key = (self.endpoint + ROUTE, self.deployment)
        with httpx.Client(timeout=timeout) as client:
            for attempt in range(attempts):
                if not circuits.allow(circuit_key):
                    raise httpx.TransportError("Microsoft Decisions circuit is open")
                if before_attempt is not None:
                    before_attempt()
                record_provider_attempt()
                started = perf_counter()
                outcome = "unknown"
                retry_after = None
                try:
                    response = client.post(self.endpoint + ROUTE, headers={"api-key": self.api_key}, json=payload)
                    outcome = f"HTTP_{response.status_code}"
                except httpx.TransportError as exc:
                    outcome = type(exc).__name__
                    event = circuits.record(circuit_key, failed=True)
                    if event:
                        log_recovery(event, role="decisions")
                    if attempt == attempts - 1:
                        raise
                else:
                    retryable = response.status_code in {408, 429, 500, 502, 503, 504}
                    event = circuits.record(circuit_key, failed=retryable)
                    if event:
                        log_recovery(event, role="decisions")
                    if not retryable or attempt == attempts - 1:
                        response.raise_for_status()
                        break
                    retry_after = response.headers.get("Retry-After")
                finally:
                    log_provider_attempt("Microsoft Decisions", self.deployment, self.endpoint + ROUTE, "ChoiceAnswer",
                                         attempt + 1, attempts, size, (perf_counter() - started) * 1000, timeout, outcome)
                delay = retry_delay(attempt, retry_after)
                if retry_after and delay >= timeout:
                    response.raise_for_status()
                sleep(delay)
        body = response.json()
        answers = body.get("answers") if isinstance(body, dict) else None
        if not isinstance(answers, dict) or set(answers) != set(instructions):
            raise ValueError("Microsoft Decisions returned incomplete answers")
        result = {}
        for key in instructions:
            answer = ChoiceAnswer.model_validate(answers[key])
            if answer.choice not in criteria or any(label not in criteria or not 0 <= probability <= 1
                                                   for label, probability in answer.probabilities.items()):
                raise ValueError("Microsoft Decisions returned an invalid choice or probabilities")
            result[key] = answer
        return result


def classify_candidates(classifier, candidates, cached, source_revision, diagnostics, *, allow_network=True):
    if classifier is None:
        return []
    fingerprints = {classifier.fingerprint(candidate): candidate for candidate in candidates}
    results = {item.fingerprint: item.model_copy(update={"source_revision": source_revision})
               for item in cached if item.fingerprint in fingerprints}
    diagnostics["decisions_cache_hits"] = len(results)
    pending = [candidate for key, candidate in fingerprints.items() if key not in results]
    if pending and allow_network:
        diagnostics["decisions_batches"] += 1
        try:
            results.update((item.fingerprint, item) for item in classifier.classify(pending, source_revision))
        except (httpx.HTTPError, ValueError, ValidationError):
            diagnostics["decisions_failures"] += 1
    return list(results.values())
