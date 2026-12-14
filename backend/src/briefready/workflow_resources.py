"""Evaluate a bounded same-slot contention probe for the shared service staff pool."""

from collections.abc import Mapping
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from briefready.prompt_data import data_json
from briefready.workflow_rules import (
    Compare, FieldReference, GroundedRule, LiteralValue, RuleModel, conjunction_terms, referenced_fields,
)

if TYPE_CHECKING:
    from briefready.workflow_scenarios import WorkflowExploration


_PARTICIPANTS = {
    "appointment_booking": ("reserve_slot", "cancel_booking"),
    "delivery": ("schedule_delivery", "confirm_delivery"),
}
_SHARING = "delivery.shares_booking_capacity"
_CAPACITY = "appointment_booking.shared_service_capacity"
_FIELDS = {_SHARING, _CAPACITY}
_REVERSE = {"eq": "eq", "ne": "ne", "lt": "gt", "le": "ge", "gt": "lt", "ge": "le"}


class ResourceStep(RuleModel):
    workflow_id: str
    event: str
    outcome: Literal["allocated", "blocked", "released", "unknown"]


class ResourceTrace(RuleModel):
    steps: tuple[ResourceStep, ...]


class SharedResourceReview(RuleModel):
    resource_id: Literal["appointment_delivery_staff"] = "appointment_delivery_staff"
    scenario: Literal["same_slot_one_assignment_each"] = "same_slot_one_assignment_each"
    hypothetical: Literal[True] = True
    fingerprint: str
    outcome: Literal["sharing_unknown", "separate", "conflicting_policy", "capacity_unknown", "not_reachable",
                     "limited", "fits", "contended"]
    minimum: int | None = None
    maximum: int | None = None
    sharing_evidence_ids: tuple[UUID, ...] = ()
    capacity_evidence_ids: tuple[UUID, ...] = ()
    workflow_trace_ids: tuple[str, ...] = ()
    traces: tuple[ResourceTrace, ...] = ()


def review_shared_resource(runs: Mapping[str, "WorkflowExploration"], rules: Mapping[str, list[GroundedRule]],
                           *, deadline: float, previous: SharedResourceReview | None,
                           prerequisite_outcomes: Mapping[tuple[str, str], str]) -> SharedResourceReview | None:
    if not _PARTICIPANTS.keys() <= runs.keys():
        return None
    relevant = sorted((rule for key in _PARTICIPANTS for rule in rules.get(key, ())), key=lambda rule: rule.id)
    prerequisites = [prerequisite_outcomes.get((key, acquire)) for key, (acquire, _) in _PARTICIPANTS.items()]
    fingerprint = sha256(data_json([[runs[key].fingerprint for key in _PARTICIPANTS],
                                    [rule.model_dump(mode="json") for rule in relevant], prerequisites]).encode()).hexdigest()
    if previous and previous.fingerprint == fingerprint and previous.outcome != "limited" and not any(
        runs[key].stop_reasons for key in _PARTICIPANTS
    ):
        return previous
    if monotonic() >= deadline:
        return SharedResourceReview(fingerprint=fingerprint, outcome="limited")

    sharing: set[bool] = set()
    sharing_evidence = set()
    capacity_evidence = set()
    unsupported = set()
    minimum, maximum = 0, None
    for rule in relevant:
        if rule.modality != "mandatory":
            continue
        fields = referenced_fields(rule.expression) & _FIELDS
        if rule.scope is not None:
            unsupported.update(fields)
            continue
        for term in conjunction_terms(rule.expression):
            affected = referenced_fields(term) & fields
            if not affected:
                continue
            if not isinstance(term, Compare):
                unsupported.update(affected)
                continue
            left, right, operator = term.left, term.right, term.op
            if isinstance(left, LiteralValue) and isinstance(right, FieldReference):
                left, right, operator = right, left, _REVERSE[operator]
            if not isinstance(left, FieldReference) or not isinstance(right, LiteralValue):
                unsupported.update(affected)
                continue
            value = right.value
            if left.id == _SHARING and isinstance(value, bool) and operator in {"eq", "ne"}:
                sharing.add(value if operator == "eq" else not value)
                sharing_evidence.update(term.evidence_ids)
            elif left.id == _CAPACITY and type(value) is int and right.unit == "assignments" and operator != "ne":
                capacity_evidence.update(term.evidence_ids)
                if operator in {"eq", "gt", "ge"}:
                    minimum = max(minimum, value + (operator == "gt"))
                if operator in {"eq", "lt", "le"}:
                    upper = value - (operator == "lt")
                    maximum = upper if maximum is None else min(upper, maximum)
            else:
                unsupported.update(affected)

    result = {"fingerprint": fingerprint, "sharing_evidence_ids": tuple(sorted(sharing_evidence, key=str))}
    if len(sharing) > 1:
        return SharedResourceReview(**result, outcome="conflicting_policy")
    if not sharing or _SHARING in unsupported:
        return SharedResourceReview(**result, outcome="sharing_unknown")
    if sharing == {False}:
        return SharedResourceReview(**result, outcome="separate")
    result["capacity_evidence_ids"] = tuple(sorted(capacity_evidence, key=str))
    if maximum is not None and minimum > maximum:
        return SharedResourceReview(**result, minimum=minimum, maximum=maximum, outcome="conflicting_policy")
    if not capacity_evidence or _CAPACITY in unsupported:
        return SharedResourceReview(**result, outcome="capacity_unknown")
    result.update(minimum=minimum, maximum=maximum)
    if "limited" in prerequisites or any(runs[key].stop_reasons for key in _PARTICIPANTS):
        return SharedResourceReview(**result, outcome="limited")
    if "blocked_in_probe" in prerequisites:
        return SharedResourceReview(**result, outcome="not_reachable")

    witnesses = []
    for key, (acquire, release) in _PARTICIPANTS.items():
        witness = next((trace for trace in runs[key].traces if trace.outcome == "executed"
                        and acquire in [step.event for step in trace.steps[:-1]] and trace.steps[-1].event == release), None)
        if witness is None:
            return SharedResourceReview(**result, outcome="not_reachable")
        witnesses.append(witness.scenario_id)

    def attempt(key: str, *, held: int) -> ResourceStep:
        needed = held + 1
        outcome = "allocated" if minimum >= needed else "blocked" if maximum is not None and maximum < needed else "unknown"
        return ResourceStep(workflow_id=key, event=_PARTICIPANTS[key][0], outcome=outcome)

    traces = []
    order = tuple(_PARTICIPANTS)
    for first, second in (order, tuple(reversed(order))):
        if monotonic() >= deadline:
            return SharedResourceReview(**result, outcome="limited", workflow_trace_ids=tuple(witnesses), traces=tuple(traces))
        initial = attempt(first, held=0)
        subsequent = attempt(second, held=int(initial.outcome == "allocated"))
        if initial.outcome == "unknown" and subsequent.outcome == "allocated":
            subsequent = subsequent.model_copy(update={"outcome": "unknown"})
        steps = [initial, subsequent]
        if initial.outcome == "allocated" and subsequent.outcome == "blocked":
            steps.append(ResourceStep(workflow_id=first, event=_PARTICIPANTS[first][1], outcome="released"))
            steps.append(attempt(second, held=0))
        traces.append(ResourceTrace(steps=tuple(steps)))
    outcome = "fits" if minimum >= 2 else "contended" if maximum is not None and maximum < 2 else "capacity_unknown"
    return SharedResourceReview(**result, outcome=outcome, workflow_trace_ids=tuple(witnesses), traces=tuple(traces))
