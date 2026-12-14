"""Read-only catalog coverage from current, project-owned client evidence."""

import re
from collections import defaultdict
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.models import AnswerRecord, DecisionRecord, EvidenceRecord, QuestionRecord, RequirementRecord, SourceRecord
from briefready.planner import load_domain_rules
from briefready.dependency_graph import load_dependency_graph
from briefready.answer_facts import COMPOSITE_DECISIONS
from briefready.primary_catalog import primary_decision_aspects
from briefready.project_context import ProjectContext, load_project_context

_EVIDENCE_PATTERNS = {
    "payment_method": re.compile(
        r"\b(?:pay|payments?|accept|support)\b[^.!?]{0,75}\bUPI\b[^.!?]{0,55}\b(?:debit|credit)\b[^.!?]{0,30}\bcards?\b"
        r"|^\s*UPI,\s*debit or credit cards?\.?\s*$", re.I),
    "delivery_regions": re.compile(r"\b(?:deliver|delivery)\b[^.!?]{0,85}\b(?:within|up to)\b[^.!?]{0,45}\b\d+\s*km\b"
                                   r"|^\s*(?:offer nationwide delivery|deliver nationwide)\.?\s*$", re.I),
    "shipping_fees": re.compile(r"\bdelivery charges?\s+(?:depend on|are based on)\s+(?:the )?distance\b", re.I),
}


class Coverage(BaseModel):
    resolved: dict[str, list[UUID]] = Field(default_factory=dict)
    uncertain: dict[str, list[UUID]] = Field(default_factory=dict)
    statements: dict[str, list[str]] = Field(default_factory=dict)
    evidenced_requirement_ids: list[UUID] = Field(default_factory=list)
    resolved_gap_ids: list[UUID] = Field(default_factory=list)
    unresolved_aspects: dict[str, list[str]] = Field(default_factory=dict)


def catalog_coverage(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> Coverage:
    data = projection or load_project_context(session, project_id)
    rules = load_domain_rules()
    known = {rule.id for rule in rules.decisions} | {
        node.id for node in load_dependency_graph().nodes if node.kind == "decision"
    }
    known.update(row.rule_id for row in data.decisions if row.rule_id)
    coverage = Coverage()
    hard_uncertain: set[str] = set()
    directly_answered: set[str] = set()
    gap_links: dict[UUID, set[str]] = {}
    components: dict[str, list[tuple[UUID, str, list[str]]]] = defaultdict(list)
    contested: set[str] = set()
    aspect_definitions = primary_decision_aspects()
    aspects: dict[str, dict[str, list[tuple[UUID, list[str]]]]] = defaultdict(lambda: defaultdict(list))
    for row in data.requirements:
        metadata = row.decision_coverage or {}
        tentative_condition = (
            (metadata.get("conditional") and metadata.get("kind") not in {"requirement", "policy", "constraint"})
            or metadata.get("kind") == "future_enhancement"
            or metadata.get("phase") == "future"
        )
        if metadata.get("superseded"):
            continue
        links = metadata.get("links", {}) if metadata.get("requirement_version") == row.version else {}
        if row.status == "missing" and links:
            gap_links[row.id] = set(links)
        quotes: list[str] = []
        spans = data.evidence.get((row.id, row.version), [])
        valid = bool(spans)
        for span in spans:
            origin = data.origin(span)
            if (origin is None or origin.project_id != project_id or span.start_offset < 0
                or span.end_offset <= span.start_offset
                or origin.raw_text[span.start_offset:span.end_offset] != span.quote):
                valid = False
                continue
            quotes.append(span.quote)
        key = metadata.get("fact_key") if metadata.get("requirement_version") == row.version else None
        composite_links = {rule for rule, members in COMPOSITE_DECISIONS.items() if key in members}
        if composite_links and row.status == "confirmed" and valid:
            components[key].append((row.id, row.text, quotes))
        elif composite_links and row.status == "unclear":
            contested.add(key)
        for rule_id, state in links.items():
            if rule_id not in known:
                continue
            if state == "resolved" and rule_id in composite_links:
                continue
            if state == "resolved" and row.status == "confirmed" and valid and not tentative_condition:
                coverage.resolved.setdefault(rule_id, []).append(row.id)
                coverage.statements.setdefault(rule_id, []).extend(quotes)
            else:
                coverage.uncertain.setdefault(rule_id, []).append(row.id)
                if row.status == "unclear":
                    hard_uncertain.add(rule_id)
        # Pre-catalog answers also carry stable question/decision IDs and full raw evidence.
        if row.status == "confirmed" and valid:
            coverage.evidenced_requirement_ids.append(row.id)
            for span in spans:
                if not span.answer_id:
                    continue
                answer = data.origin(span)
                question = data.questions_by_id.get(answer.question_id) if isinstance(answer, AnswerRecord) else None
                decision = data.decisions_by_id.get(question.decision_id) if question else None
                if (decision and decision.project_id == project_id and decision.rule_id in known
                    and not metadata.get("atomic_answer")
                    and decision.state == "answered" and question.state == "answered"
                    and span.start_offset == 0 and span.end_offset == len(answer.raw_text)):
                    coverage.resolved.setdefault(decision.rule_id, []).append(row.id)
                    coverage.statements.setdefault(decision.rule_id, []).append(answer.raw_text)
                    directly_answered.add(decision.rule_id)
        if row.status != "confirmed" or not valid:
            continue
        if not tentative_condition:
            for rule_id, pattern in _EVIDENCE_PATTERNS.items():
                for quote in quotes:
                    if pattern.search(quote) and not re.search(r"\b(?:no|not|never|maybe|might|probably|unsure|unless|except)\b|\?", quote, re.I):
                        coverage.resolved.setdefault(rule_id, []).append(row.id)
                        coverage.statements.setdefault(rule_id, []).append(quote)
        if tentative_condition:
            continue
        if metadata.get("requirement_version") == row.version:
            for proof in metadata.get("reviewed_aspects", []):
                decision_id, aspect = proof.get("decision_id"), proof.get("aspect_id")
                if decision_id in known and aspect in aspect_definitions.get(decision_id, {}):
                    aspects[decision_id][aspect].append((row.id, quotes))
        # Existing-project fallback: affirmative, explicit, narrow statements only.
        for rule in rules.decisions:
            if links.get(rule.id) == "resolved":
                continue
            for quote in quotes:
                if re.search(r"\b(no|not|never|maybe|might|probably|unsure|unless|except)\b|\?", quote, re.I):
                    continue
                if any(re.search(pattern, quote, re.I) for pattern in rule.coverage_patterns):
                    coverage.resolved.setdefault(rule.id, []).append(row.id)
                    coverage.statements.setdefault(rule.id, []).append(quote)
                    break
    for rule, members in COMPOSITE_DECISIONS.items():
        conflicts = members & contested or {
            key for key in members if len({text.casefold() for _, text, _ in components[key]}) > 1
        }
        witnesses = [entry for key in sorted(members) for entry in components[key]]
        if conflicts:
            hard_uncertain.add(rule)
            coverage.uncertain.setdefault(rule, []).extend(row_id for row_id, _, _ in witnesses)
            directly_answered.discard(rule)
        elif all(components[key] for key in members):
            coverage.resolved.setdefault(rule, []).extend(row_id for row_id, _, _ in witnesses)
            coverage.statements.setdefault(rule, []).extend(quote for _, _, quotes in witnesses for quote in quotes)

    for decision_id, supplied in aspects.items():
        missing = [label for aspect, label in aspect_definitions[decision_id].items() if aspect not in supplied]
        if missing:
            coverage.unresolved_aspects[decision_id] = missing
            continue
        for witnesses in supplied.values():
            coverage.resolved.setdefault(decision_id, []).extend(row_id for row_id, _ in witnesses)
            coverage.statements.setdefault(decision_id, []).extend(quote for _, quotes in witnesses for quote in quotes)

    # Explicit ambiguity can contradict a resolution. A confirmed related mention cannot.
    for rule_id in list(coverage.uncertain):
        if rule_id in coverage.resolved and (rule_id not in hard_uncertain or rule_id in directly_answered):
            coverage.uncertain.pop(rule_id)
        else:
            coverage.resolved.pop(rule_id, None)
            coverage.statements.pop(rule_id, None)
    coverage.resolved_gap_ids = [row_id for row_id, ids in gap_links.items() if ids <= set(coverage.resolved)]
    for decision_id in coverage.resolved:
        coverage.unresolved_aspects.pop(decision_id, None)
    return coverage


def refresh_recorded_decisions(session: Session, project_id: UUID, affected: set[str]) -> set[str]:
    """Reconcile persisted decisions with current evidence in the caller's transaction."""
    if not affected:
        return set()
    session.flush()
    coverage = catalog_coverage(session, project_id)
    pairs = session.execute(select(DecisionRecord, QuestionRecord).join(
        QuestionRecord, QuestionRecord.decision_id == DecisionRecord.id).where(
            DecisionRecord.project_id == project_id, QuestionRecord.project_id == project_id))
    changed: set[str] = set()
    for decision, question in pairs:
        key = decision.rule_id
        alias = (question.planning_metadata or {}).get("catalog_decision")
        relevant = {key, alias} - {None}
        if not relevant & affected:
            continue
        resolved = next((item for item in (key, alias) if item in coverage.resolved), None)
        if resolved and (decision.state != "answered" or question.state == "open"):
            decision.state = "answered"
            if question.state == "open":
                question.state = "answered"
                decision.answer = " ".join(dict.fromkeys(coverage.statements.get(resolved, []))) or None
            decision.version += 1
            changed.add(key)
        elif not resolved and decision.state == "answered":
            decision.state = "deferred"
            decision.version += 1
            changed.add(key)
    return changed
