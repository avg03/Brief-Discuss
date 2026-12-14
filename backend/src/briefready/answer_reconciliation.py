"""Apply extracted client facts using existing versioned requirements and evidence."""

from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.answer_facts import AnswerFact, COMPOSITE_DECISIONS, answered_by_facts, explicit_correction
from briefready.decision_coverage import catalog_coverage
from briefready.models import AnswerRecord, DecisionRecord, EvidenceRecord, QuestionRecord, RequirementRecord, RequirementRevisionRecord
from briefready.scope_events import requirement_keys


@dataclass(frozen=True)
class AnswerReconciliation:
    answered: bool
    requirements: tuple[RequirementRecord, ...]
    previous_keys: set[str]
    decisions: set[str]


def _change(session: Session, row: RequirementRecord, text: str, status: str, metadata: dict) -> None:
    session.add(RequirementRevisionRecord(requirement_id=row.id, from_version=row.version,
        to_version=row.version + 1, old_text=row.text, new_text=text, old_status=row.status,
        new_status=status, editor="client_answer"))
    row.version += 1
    row.text, row.status = text, status
    row.decision_coverage = {**metadata, "requirement_version": row.version}


def reconcile_answer(
    session: Session, answer: AnswerRecord, facts: list[AnswerFact], current: DecisionRecord,
    *, require_explicit: bool = False,
) -> AnswerReconciliation:
    project_id: UUID = answer.project_id
    history: dict[str, list[RequirementRecord]] = defaultdict(list)
    for row in session.scalars(select(RequirementRecord).where(
        RequirementRecord.project_id == project_id, RequirementRecord.status.in_(("confirmed", "unclear")),
    ).order_by(RequirementRecord.created_at, RequirementRecord.id)):
        metadata = row.decision_coverage or {}
        if metadata.get("fact_key") and not metadata.get("superseded"):
            history[metadata["fact_key"]].append(row)
    prior = {key: rows[-1] for key, rows in history.items()}
    direct = current.rule_id
    changed: dict[UUID, RequirementRecord] = {}
    previous_keys: set[str] = set()
    affected = {rule for rule, members in COMPOSITE_DECISIONS.items() if any(fact.key in members for fact in facts)}
    explicit_only = {"data_retention", "booking_confirmation_channel", "booking_staff_availability", "booking_service_duration"}
    resolved = answered_by_facts(facts)
    excluded_sales = any(fact.excluded == "online_ordering" and not fact.uncertain for fact in facts)
    sales_decisions = {"ordering_method", "payment_method", "cart_behavior", "fulfillment_method",
                       "delivery_regions", "shipping_fees", "order_notifications"} if excluded_sales else set()
    has_unresolved_clause = any(
        fact.uncertain or fact.review_pending or (fact.attributes.conditional and fact.attributes.kind == "preference")
        or bool(fact.attributes.remaining_aspects)
        for fact in facts
    )
    direct_witness = next((
        fact for fact in facts
        if not fact.uncertain and not fact.review_pending
        and not (fact.attributes.conditional and fact.attributes.kind == "preference")
        and not fact.attributes.remaining_aspects
        and (
            direct in fact.decisions
            or (direct in fact.related_decisions and not has_unresolved_clause)
            or (not fact.literal_only and not fact.decisions and not fact.related_decisions)
            or (not has_unresolved_clause and direct not in explicit_only)
        )
    ), None)
    if direct and not require_explicit and direct_witness is not None and (
        direct not in explicit_only or direct in direct_witness.decisions
        or direct in direct_witness.related_decisions or not has_unresolved_clause
    ):
        if not has_unresolved_clause or direct in direct_witness.decisions:
            resolved.add(direct)
    explicitly_linked = any(direct in fact.decisions for fact in facts)
    variants: dict[str, set[str]] = defaultdict(set)
    for fact in facts:
        if fact.key and not fact.uncertain:
            variants[fact.key].add(fact.text.casefold())
    conflicted = {key for key, values in variants.items() if len(values) > 1}
    conflicted.update(fact.key for fact in facts if fact.key in prior and not fact.uncertain
                      and any(row.status == "unclear" or row.text.casefold() != fact.text.casefold()
                              for row in history[fact.key])
                      and not explicit_correction(answer.raw_text[fact.start:fact.end]))
    if conflicted:
        # A conflicting update cannot clear the parent decision.
        resolved.discard(direct)
        for key in conflicted & prior.keys():
            old = prior[key]
            previous_keys.update(requirement_keys(old))
            changed[old.id] = old
            metadata = old.decision_coverage
            links = {rule: "uncertain" for rule in metadata.get("links", {})}
            resolved.difference_update(links)
            evidence = list(session.scalars(select(EvidenceRecord).where(
                EvidenceRecord.requirement_id == old.id, EvidenceRecord.requirement_version == old.version,
            )))
            _change(session, old, old.text, "unclear", {**metadata, "links": links})
            for span in evidence:
                session.add(EvidenceRecord(requirement_id=old.id, requirement_version=old.version,
                    source_id=span.source_id, answer_id=span.answer_id, start_offset=span.start_offset,
                    end_offset=span.end_offset, quote=span.quote))

    witnesses: dict[str, str] = {}
    for fact in facts:
        if not 0 <= fact.start < fact.end <= len(answer.raw_text):
            raise ValueError("Reconciled evidence is outside the client answer")
        old = prior.get(fact.key) if fact.key else None
        if old is not None:
            previous_keys.update(requirement_keys(old))
        unclear = fact.uncertain or fact.key in conflicted
        status = "unclear" if unclear else "confirmed"
        links = {rule: "conditional" if fact.attributes.conditional else
                 "partial" if fact.attributes.remaining_aspects else "uncertain" for rule in fact.related_decisions}
        links.update({rule: "uncertain" if unclear else "resolved" for rule in fact.decisions})
        if direct and direct not in affected and not explicitly_linked:
            if direct in resolved and not unclear and fact is direct_witness:
                links[direct] = "resolved"
            elif direct not in resolved and (unclear or fact is facts[0]):
                links[direct] = "uncertain"
        if not unclear:
            if fact.excluded == "online_ordering":
                links.update(dict.fromkeys(sales_decisions, "resolved"))
        quote = answer.raw_text[fact.start:fact.end]
        if any(not token.strip() for token in (fact.text, quote)):
            raise ValueError("Empty reconciled evidence")
        metadata = {**fact.attributes.model_dump(), "fact_key": fact.key, "atomic_answer": True, "excluded_capability": fact.excluded,
                    "review_pending": fact.review_pending,
                    "links": links, "requirement_version": 1}
        correction = explicit_correction(quote)
        if old is not None and not unclear and (
            old.text.casefold() != fact.text.casefold() or correction and old.status == "unclear"
        ):
            _change(session, old, fact.text, status, metadata)
            row = old
            if correction:
                for earlier in history[fact.key][:-1]:
                    previous_keys.update(requirement_keys(earlier))
                    changed[earlier.id] = earlier
                    _change(session, earlier, earlier.text, "unclear",
                            {**earlier.decision_coverage, "superseded": True, "links": {}})
        elif old is not None and old.status == status and old.text.casefold() == fact.text.casefold():
            row = old
            old.decision_coverage = {**old.decision_coverage, "links": {**old.decision_coverage.get("links", {}), **links}}
        else:
            row = RequirementRecord(project_id=project_id, text=fact.text, status=status,
                origin="explicit_requirement", support_note=(
                    "Automated evidence review pending" if fact.review_pending else "Exact client answer evidence"
                ),
                version=1, decision_coverage=metadata)
            session.add(row)
            session.flush()
        session.add(EvidenceRecord(requirement_id=row.id, requirement_version=row.version, answer_id=answer.id,
                                   start_offset=fact.start, end_offset=fact.end, quote=quote))
        changed[row.id] = row
        witnesses.update({rule: quote for rule, state in links.items() if state == "resolved"})

    if affected:
        session.flush()
        coverage = catalog_coverage(session, project_id)
        for rule in affected:
            if rule in coverage.resolved:
                quotes = dict.fromkeys(coverage.statements[rule])
                witnesses[rule] = " ".join(quotes)
                resolved.add(rule)
            else:
                witnesses.pop(rule, None)
                resolved.discard(rule)
    for decision, question in session.execute(select(DecisionRecord, QuestionRecord).join(
        QuestionRecord, QuestionRecord.decision_id == DecisionRecord.id,
    ).where(DecisionRecord.project_id == project_id, DecisionRecord.rule_id.in_(witnesses),
            QuestionRecord.project_id == project_id, QuestionRecord.state == "open")):
        if decision.id != current.id:
            decision.state = question.state = "answered"
            decision.answer = witnesses[decision.rule_id]
            decision.version += 1
    decisions = set(witnesses) | affected
    if direct:
        decisions.add(direct)
    return AnswerReconciliation(direct is None or direct in resolved, tuple(changed.values()), previous_keys, decisions)
