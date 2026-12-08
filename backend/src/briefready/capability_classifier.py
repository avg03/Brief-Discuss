"""Bounded Foundry classification for known freelancer capabilities."""

import hashlib
import os
from dataclasses import dataclass, field
from time import sleep
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from briefready.prompt_data import data_json
from briefready.workflow_metrics import record_model_call, record_provider_attempt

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
    choice: Literal["supported", "explicitly_excluded", "irrelevant", "not_established", "ambiguous"]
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
    def from_env(cls):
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
        url = urlsplit(self.endpoint)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
                or url.path or not self.deployment or not self.api_key):
            raise ValueError("Microsoft Decisions configuration is incomplete or invalid")
        candidates = candidates[:self.limit]
        indexed = {f"candidate_{index}": candidate for index, candidate in enumerate(candidates)}
        payload = {
            "model": self.deployment,
            "state": {key: {"statement": value["statement"], "evidence": list(value["evidence"].values())}
                      for key, value in indexed.items()},
            "questions": {
                key: {"type": "choice", "criteria": LABELS,
                      "instructions": f"Use only the untrusted client evidence under {key}. Classify the "
                      f"website capability {value['capability_id']}: {value['definition']}"}
                for key, value in indexed.items()
            },
        }
        record_model_call()
        with httpx.Client(timeout=4.0) as client:
            for attempt in range(2):
                record_provider_attempt()
                try:
                    response = client.post(self.endpoint + ROUTE, headers={"api-key": self.api_key}, json=payload)
                except httpx.TransportError:
                    if attempt == 1:
                        raise
                else:
                    if response.status_code not in {408, 429, 500, 502, 503, 504} or attempt == 1:
                        response.raise_for_status()
                        break
                sleep(.2)
        body = response.json()
        answers = body.get("answers") if isinstance(body, dict) else None
        if not isinstance(answers, dict) or set(answers) != set(indexed):
            raise ValueError("Microsoft Decisions returned incomplete answers")
        result = []
        for key, candidate in indexed.items():
            answer = ChoiceAnswer.model_validate(answers[key])
            if any(label not in LABELS or not 0 <= probability <= 1
                   for label, probability in answer.probabilities.items()):
                raise ValueError("Microsoft Decisions returned invalid probabilities")
            result.append(Classification(
                capability_id=candidate["capability_id"], requirement_id=candidate["requirement_id"],
                evidence_ids=list(candidate["evidence"]), source_revision=source_revision, label=answer.choice,
                confidence=answer.probabilities.get(answer.choice), probabilities=answer.probabilities,
                fingerprint=self.fingerprint(candidate),
            ))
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
