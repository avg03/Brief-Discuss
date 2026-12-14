"""Build offset-preserving clause inventories from reviewed requirement evidence."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import lru_cache
from typing import Literal, TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel

from briefready.scope_dependencies import shortlist_workflows, workflow_identities

if TYPE_CHECKING:
    from briefready.simulation import ConfirmedFeature


class WorkflowClause(BaseModel):
    id: str
    requirement_id: UUID
    evidence_id: UUID
    # Offsets are relative to the stored evidence quote.
    start: int
    end: int
    text: str
    parent_text: str
    candidates: tuple[str, ...]
    signals: tuple[str, ...]
    modality: Literal["mandatory", "preference"] | None = None


_SIGNALS = {
    "and", "or", "not", "never", "no", "if", "unless", "except", "until", "before", "after", "once", "when",
    "only", "must", "may", "prefer", "cannot", "while", "either", "both",
}


@lru_cache(maxsize=1)
def _tokenizer():
    import spacy

    nlp = spacy.blank("en")
    nlp.add_pipe("sentencizer")
    return nlp


def inventory_clauses(
    features: Iterable[ConfirmedFeature], *, verified_capabilities: Mapping[UUID, set[str]] | None = None,
) -> list[WorkflowClause]:
    """Keep logical clauses together and retain a stable address for each sentence."""
    verified_capabilities = verified_capabilities or {}
    workflows = workflow_identities()
    spans = [(feature, span) for feature in features if not feature.private_profile for span in feature.evidence]
    clauses = []
    for (feature, span), document in zip(spans, _tokenizer().pipe(span.quote for _, span in spans), strict=True):
        for sentence in document.sents:
            if not sentence.text.strip():
                continue
            local = shortlist_workflows(feature.text, [sentence.text], active_capabilities=feature.capabilities,
                                        decision_ids=feature.decision_ids)
            verified = verified_capabilities.get(span.id, set())
            linked = [workflow.id for workflow in workflows if verified.intersection(workflow.capabilities)]
            clauses.append(WorkflowClause(
                id=f"{span.id}:{sentence.start_char}", requirement_id=feature.requirement_id,
                evidence_id=span.id, start=sentence.start_char, end=sentence.end_char, text=sentence.text,
                parent_text=feature.text,
                candidates=tuple(dict.fromkeys([*local, *linked])),
                signals=tuple(dict.fromkeys(token.lower_ for token in sentence if token.lower_ in _SIGNALS)),
                modality=feature.rule_modality,
            ))
    return clauses
