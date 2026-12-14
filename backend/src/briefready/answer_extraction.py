"""Optional batched semantic extraction for material clauses beyond the local lexicon."""

import re
from dataclasses import replace
from uuid import UUID

from briefready.answer_facts import AnswerFact, extract_answer_facts
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.extraction import FactAttributes, ProposedStatus, extract_requirements
from briefready.workflow_metrics import logger

ANSWER_REVIEW_REQUEST_TIMEOUT = 3.0
_DIRECT_REQUIREMENT = re.compile(
    r"\b(?:must|should|shall|can tolerate|is required to|are required to|will be required to|"
    r"can (?:also )?(?:join|approve|request|update|cancel|reschedule|receive))\b", re.I,
)
_QUALIFIED = re.compile(r"\b(?:ideally|prefer|would like|whether|consider|discuss|decide|remain open|tbd|not sure|maybe|might)\b", re.I)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def needs_semantic_extraction(local: list[AnswerFact]) -> bool:
    return any(not fact.key and len(fact.text.split()) >= 4 for fact in local)


def enrich_answer(raw: str, local: list[AnswerFact] | None = None, *,
                  project_decisions: list[dict[str, str]] | None = None,
                  project_id: UUID | None = None) -> list[AnswerFact]:
    local = local if local is not None else extract_answer_facts(raw)
    fallback = []
    for fact in local:
        if fact.key or fact.uncertain:
            fallback.append(fact)
        elif _DIRECT_REQUIREMENT.search(fact.text) and not _QUALIFIED.search(fact.text):
            fallback.append(replace(fact, literal_only=True))
        else:
            fallback.append(replace(fact, uncertain=True, review_pending=True))
    try:
        from briefready.model_provider import post_primary_provider

        provider = post_primary_provider("secondary", request_timeout=ANSWER_REVIEW_REQUEST_TIMEOUT)
        if provider is None:
            logger.info("secondary_answer_review project_id=%s outcome=review_pending reason=provider_unconfigured", project_id)
            return fallback
        proposals = extract_requirements(raw, provider, project_decisions=project_decisions, project_id=project_id).items
    except (ImportError, ValueError, ModelOutputError, ModelUnavailableError) as exc:
        logger.info("secondary_answer_review project_id=%s outcome=review_pending reason=%s",
                    project_id, type(exc).__name__)
        return fallback
    result = []
    for fact in local:
        if fact.key:
            result.append(fact)
            continue
        candidates = [item for item in proposals
                      if item.status == ProposedStatus.CONFIRMED and item.evidence
                      and fact.start <= item.evidence.start < item.evidence.end <= fact.end]
        if not candidates:
            result.append(replace(fact, uncertain=True))
            continue
        covered = list(raw[fact.start:fact.end])
        seen = set()
        supported = []
        for item in candidates:
            span = item.evidence
            from briefready.numeric_normalization import canonical_numbers

            if canonical_numbers(span.quote) != canonical_numbers(item.text):
                continue
            identity = (item.text.casefold(), span.start, span.end)
            if identity in seen:
                continue
            seen.add(identity)
            start, end = span.start - fact.start, span.end - fact.start
            covered[start:end] = " " * (end - start)
            supported.append(AnswerFact(item.text, span.start, span.end, key=item.fact_key,
                                        decisions=tuple(item.resolved_decision_ids), attributes=FactAttributes.model_validate(
                                            item.model_dump(include=set(FactAttributes.model_fields))),
                                        related_decisions=tuple(item.decision_ids)))
        residual = re.sub(
            r"\b(?:if|when|then|and|also|yes|no|the|a|an|to|for|of|with|their|they|can|should|must)\b",
            "", "".join(covered), flags=re.I,
        )
        if re.search(r"\w", residual):
            result.extend(replace(item, literal_only=True) if not item.decisions else item for item in supported)
            # Keep the whole source as context for what remains unresolved, even if an
            # excerpt was enough to confirm a separate policy.
            result.append(replace(fact, uncertain=True))
        else:
            result.extend(supported)
    return result
