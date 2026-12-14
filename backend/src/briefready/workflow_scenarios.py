"""Explore authored business workflows using hypothetical runtime state and reviewed policy."""

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
from time import monotonic
from typing import Literal
from uuid import UUID

import networkx as nx
from pydantic import BaseModel, Field

from briefready.prompt_data import data_json
from briefready.workflow_resources import SharedResourceReview, review_shared_resource
from briefready.workflow_rules import (
    FieldReference, GroundedRule, LiteralValue, RuleModel, Scalar, _compatible, _literal_type, mandatory_comparisons,
)
from briefready.workflow_templates import Transition, WorkflowTemplate, load_workflow_templates

WORKFLOW_EXPLORER_VERSION = 2


class WorkflowProbe(RuleModel):
    id: str
    state: str
    event: str
    actor: str | None = None
    runtime: dict[str, Scalar] = Field(default_factory=dict)


class WorkflowLink(RuleModel):
    workflow_id: str
    event: str
    requires_workflow: str
    states: tuple[str, ...] = Field(min_length=1)


class ProbeCatalog(RuleModel):
    version: Literal[1]
    workflows: dict[str, tuple[WorkflowProbe, ...]]
    links: tuple[WorkflowLink, ...] = ()
    joint_runtime: dict[str, Scalar] = Field(default_factory=dict)


class ExplorationLimits(RuleModel):
    depth: int = Field(default=12, ge=1, le=32)
    states: int = Field(default=500, ge=1, le=2000)
    scenarios: int = Field(default=40, ge=1, le=100)
    milliseconds: int = Field(default=5000, ge=0, le=5000)


ScenarioOutcome = Literal[
    "executed", "blocked", "denied", "missing_policy", "conflicting_policy", "unknown_runtime",
    "unmodeled", "unreachable", "limited",
]


class TraceStep(RuleModel):
    state: str
    event: str
    actor: str
    next_state: str | None = None
    workflow_id: str | None = None


class ScenarioTrace(RuleModel):
    scenario_id: str
    outcome: ScenarioOutcome
    steps: tuple[TraceStep, ...]
    fields: tuple[str, ...] = ()
    policy_evidence_ids: tuple[UUID, ...] = ()


class WorkflowExploration(RuleModel):
    workflow_id: str
    fingerprint: str
    traces: tuple[ScenarioTrace, ...]
    states_visited: int
    planned_scenarios: int
    stop_reasons: tuple[str, ...] = ()
    scope_evidence_ids: tuple[UUID, ...] = ()


class WorkflowLinkResult(RuleModel):
    link: WorkflowLink
    outcome: Literal["reachable", "blocked_in_probe", "limited"]
    steps: tuple[TraceStep, ...] = ()


class CrossWorkflowReview(RuleModel):
    fingerprint: str
    links: tuple[WorkflowLinkResult, ...]
    candidate_cycles: tuple[tuple[str, ...], ...]
    states_visited: int
    stop_reasons: tuple[str, ...] = ()


class ScenarioReview(BaseModel):
    workflows: dict[str, WorkflowExploration]
    scenarios_evaluated: int
    scenarios_rerun: int
    reused_workflows: int
    coverage: Literal["complete", "partial", "no_workflows"]
    cross_workflow: CrossWorkflowReview | None = None
    shared_resource: SharedResourceReview | None = None


@lru_cache(maxsize=1)
def load_workflow_probes() -> ProbeCatalog:
    raw = files("briefready.domain").joinpath("workflow-probes.v1.json").read_text(encoding="utf-8")
    catalog = ProbeCatalog.model_validate_json(raw)
    templates = {template.id: template for template in load_workflow_templates().templates}
    if catalog.workflows.keys() != templates.keys():
        raise ValueError("Every workflow template needs authored scenario probes")
    all_runtime = {}
    for key, probes in catalog.workflows.items():
        template = templates[key]
        runtime = {field.id: field for field in template.fields if field.source == "runtime"}
        all_runtime.update(runtime)
        states = {template.initial, *template.terminal, *(edge.to_state for edge in template.transitions)}
        ids = {probe.id for probe in probes}
        if len(ids) != len(probes) or not set(template.scenarios) <= ids:
            raise ValueError("Scenario probe IDs must be unique and cover the template scenarios")
        for probe in probes:
            if probe.state not in states or (probe.actor and probe.actor not in template.actors):
                raise ValueError("Unknown workflow probe state or actor")
            if any(name not in runtime or not _compatible(runtime[name].value_type, _literal_type(value))
                   for name, value in probe.runtime.items()):
                raise ValueError("Probe inputs must match authored runtime field types")
    for link in catalog.links:
        template = templates.get(link.workflow_id)
        prerequisite = templates.get(link.requires_workflow)
        if (template is None or prerequisite is None or link.requires_workflow not in template.prerequisites
                or link.event not in {edge.event for edge in template.transitions}
                or not set(link.states) <= {prerequisite.initial, *(edge.to_state for edge in prerequisite.transitions)}):
            raise ValueError("Unknown cross-workflow prerequisite or event")
    if any(key not in all_runtime or not _compatible(all_runtime[key].value_type, _literal_type(value))
           for key, value in catalog.joint_runtime.items()):
        raise ValueError("Joint workflow probe inputs must match runtime field types")
    return catalog


def _policy_bindings(template: WorkflowTemplate, rules: Iterable[GroundedRule]) -> dict[str, dict[Scalar, set[UUID]]]:
    """Only unconditional mandatory equality assertions supply concrete policy values."""
    known_fields = {field.id for field in template.fields if field.source == "policy"}
    bindings: dict[str, dict[Scalar, set[UUID]]] = defaultdict(dict)
    for node in mandatory_comparisons(rules):
        if node.op != "eq":
            continue
        left, right = node.left, node.right
        if isinstance(right, FieldReference):
            left, right = right, left
        if isinstance(left, FieldReference) and isinstance(right, LiteralValue) and left.id in known_fields:
            bindings[left.id].setdefault(right.value, set()).update(node.evidence_ids)
    return bindings


@dataclass(frozen=True)
class _Guard:
    outcome: ScenarioOutcome
    fields: tuple[str, ...] = ()
    evidence_ids: tuple[UUID, ...] = ()


def _check_transition(edge: Transition, runtime: Mapping[str, Scalar],
                      policy: Mapping[str, dict[Scalar, set[UUID]]], policy_fields: set[str]) -> _Guard:
    issues: dict[ScenarioOutcome, list[str]] = defaultdict(list)
    evidence: set[UUID] = set()
    for key, expected in edge.guards.items():
        if key in policy_fields:
            values = policy.get(key, {})
            evidence.update(span for group in values.values() for span in group)
            if not values:
                issues["missing_policy"].append(key)
            elif len(values) > 1:
                issues["conflicting_policy"].append(key)
            elif expected not in values:
                issues["blocked"].append(key)
        elif key not in runtime:
            issues["unknown_runtime"].append(key)
        elif runtime[key] != expected:
            issues["blocked"].append(key)
    evidence_ids = tuple(sorted(evidence, key=str))
    for status in ("blocked", "unknown_runtime", "conflicting_policy", "missing_policy"):
        if status in issues:
            return _Guard(status, tuple(sorted(issues[status])), evidence_ids)
    return _Guard("executed", evidence_ids=evidence_ids)


def _run_probe(template: WorkflowTemplate, probe: WorkflowProbe, policy: Mapping[str, dict[Scalar, set[UUID]]],
               *, max_depth: int, remaining_states: int, deadline: float) -> tuple[ScenarioTrace, int, str | None]:
    id_ = f"{template.id}.{probe.id}"
    transitions: dict[str, list[Transition]] = defaultdict(list)
    for edge in template.transitions:
        transitions[edge.from_state].append(edge)
    policy_fields = {field.id for field in template.fields if field.source == "policy"}
    queue = deque([(template.initial, probe.runtime, ())])
    visited = {(template.initial, data_json(probe.runtime))}
    reached: ScenarioTrace | None = None
    terminal_reason = None
    count = 0
    while queue:
        if count >= remaining_states or monotonic() >= deadline:
            reason = "states" if count >= remaining_states else "time"
            return ScenarioTrace(scenario_id=id_, outcome="limited", steps=reached.steps if reached else ()), count, reason
        state, runtime, trace = queue.popleft()
        count += 1
        edges = transitions.get(state, [])
        if state == probe.state:
            targets = [edge for edge in edges if edge.event == probe.event]
            if not targets:
                step = TraceStep(state=state, event=probe.event, actor=probe.actor or "unspecified")
                return ScenarioTrace(scenario_id=id_, outcome="unmodeled", steps=(*trace, step)), count, None
            allowed = [edge for edge in targets if not probe.actor or edge.actor == probe.actor]
            if not allowed:
                step = TraceStep(state=state, event=probe.event, actor=probe.actor)
                return ScenarioTrace(scenario_id=id_, outcome="denied", steps=(*trace, step)), count, None
            for edge in allowed:
                guard = _check_transition(edge, runtime, policy, policy_fields)
                allowed_step = guard.outcome == "executed"
                if allowed_step and len(trace) >= max_depth:
                    terminal_reason = "depth"
                    continue
                step = TraceStep(state=state, event=edge.event, actor=edge.actor,
                                 next_state=edge.to_state if allowed_step else None)
                candidate = ScenarioTrace(scenario_id=id_, outcome=guard.outcome, steps=(*trace, step),
                                          fields=guard.fields, policy_evidence_ids=guard.evidence_ids)
                if allowed_step:
                    return candidate, count, None
                if reached is None or reached.outcome == "blocked" and candidate.outcome != "blocked":
                    reached = candidate
        for edge in edges:
            if _check_transition(edge, runtime, policy, policy_fields).outcome != "executed":
                continue
            updated = {**runtime, **edge.effects}
            signature = edge.to_state, data_json(updated)
            if signature in visited:
                continue
            if len(trace) >= max_depth:
                terminal_reason = "depth"
                continue
            if len(visited) >= remaining_states:
                terminal_reason = "states"
                continue
            visited.add(signature)
            step = TraceStep(state=state, event=edge.event, actor=edge.actor, next_state=edge.to_state)
            queue.append((edge.to_state, updated, (*trace, step)))
    if terminal_reason:
        return ScenarioTrace(scenario_id=id_, outcome="limited", steps=reached.steps if reached else ()), count, terminal_reason
    return reached or ScenarioTrace(scenario_id=id_, outcome="unreachable", steps=()), count, None


def _review_prerequisites(templates: Mapping[str, WorkflowTemplate], catalog: ProbeCatalog, limits: ExplorationLimits,
                          runs: Mapping[str, WorkflowExploration], rules: Mapping[str, list[GroundedRule]],
                          deadline: float, previous: CrossWorkflowReview | None) -> CrossWorkflowReview | None:
    links = tuple(link for link in catalog.links if link.workflow_id in runs and link.requires_workflow in runs)
    if not links:
        return None
    participants = {key for link in links for key in (link.workflow_id, link.requires_workflow)}
    order = sorted(participants)
    index = {key: number for number, key in enumerate(order)}
    policy = {key: _policy_bindings(templates[key], rules.get(key, ())) for key in order}
    policy_fields = {key: {field.id for field in templates[key].fields if field.source == "policy"} for key in order}
    runtime = {key: value for key, value in catalog.joint_runtime.items() if key.split(".")[0] in participants}
    fingerprint = sha256(data_json([[(key, runs[key].fingerprint) for key in order], runtime,
                                    [link.model_dump(mode="json") for link in links]]).encode()).hexdigest()
    if previous and previous.fingerprint == fingerprint and not previous.stop_reasons:
        return previous
    graph = nx.DiGraph((link.requires_workflow, link.workflow_id) for link in links)
    cycles = tuple(sorted(tuple(sorted(component)) for component in nx.strongly_connected_components(graph)
                          if len(component) > 1))
    required: dict[tuple[str, str], list[int]] = defaultdict(list)
    for number, link in enumerate(links):
        required[link.workflow_id, link.event].append(number)
    initial = tuple(templates[key].initial for key in order)
    queue = deque([(initial, runtime, ())])
    visited = {(initial, data_json(runtime))}
    witnessed: dict[int, tuple[TraceStep, ...]] = {}
    count = 0
    stops = set()
    while queue and len(witnessed) < len(links):
        if monotonic() >= deadline:
            stops.add("time")
            break
        states, values, trace = queue.popleft()
        count += 1
        for key in order:
            position = index[key]
            for edge in templates[key].transitions:
                if edge.from_state != states[position] or _check_transition(edge, values, policy[key], policy_fields[key]).outcome != "executed":
                    continue
                prerequisites = required.get((key, edge.event), ())
                if any(states[index[links[number].requires_workflow]] not in links[number].states for number in prerequisites):
                    continue
                if len(trace) >= limits.depth:
                    stops.add("depth")
                    continue
                step = TraceStep(workflow_id=key, state=edge.from_state, event=edge.event, actor=edge.actor,
                                 next_state=edge.to_state)
                advanced = (*trace, step)
                for number in prerequisites:
                    witnessed.setdefault(number, advanced)
                updated_states = (*states[:position], edge.to_state, *states[position + 1:])
                updated_values = {**values, **edge.effects}
                signature = updated_states, data_json(updated_values)
                if signature in visited:
                    continue
                if len(visited) >= limits.states:
                    stops.add("states")
                    continue
                visited.add(signature)
                queue.append((updated_states, updated_values, advanced))
    results = tuple(WorkflowLinkResult(link=link, outcome="reachable" if number in witnessed else
                         "limited" if stops else "blocked_in_probe", steps=witnessed.get(number, ()))
                    for number, link in enumerate(links))
    return CrossWorkflowReview(fingerprint=fingerprint, links=results, candidate_cycles=cycles, states_visited=count,
                               stop_reasons=tuple(sorted(stops)) if len(witnessed) < len(links) else ())


def explore_workflows(workflow_ids: set[str], rules: Iterable[GroundedRule], *, limits: ExplorationLimits | None = None,
                      previous: ScenarioReview | None = None,
                      scope_evidence: Mapping[str, tuple[UUID, ...]] | None = None) -> ScenarioReview:
    limits = limits or ExplorationLimits()
    deadline = monotonic() + limits.milliseconds / 1000
    catalog = load_workflow_probes()
    templates = {template.id: template for template in load_workflow_templates().templates}
    rules_by_workflow: dict[str, list[GroundedRule]] = defaultdict(list)
    for rule in rules:
        rules_by_workflow[rule.workflow_id].append(rule)
    result: dict[str, WorkflowExploration] = {}
    reused = rerun = 0
    for key in sorted(workflow_ids & templates.keys()):
        template = templates[key]
        probes = catalog.workflows[key]
        evidence = (scope_evidence or {}).get(key, ())
        active_rules = sorted(rules_by_workflow[key], key=lambda rule: rule.id)
        fingerprint = sha256(data_json([WORKFLOW_EXPLORER_VERSION, template.model_dump(mode="json"), catalog.version,
            [probe.model_dump(mode="json") for probe in probes], [rule.model_dump(mode="json") for rule in active_rules],
            limits.model_dump(mode="json", exclude={"milliseconds"})]).encode()).hexdigest()
        prior = previous.workflows.get(key) if previous else None
        if prior is not None and prior.fingerprint == fingerprint and not prior.stop_reasons:
            result[key] = prior.model_copy(update={"scope_evidence_ids": evidence})
            reused += 1
            continue
        policy = _policy_bindings(template, active_rules)
        visited = 0
        traces = []
        stop_reasons = set()
        for probe in probes[:limits.scenarios]:
            trace, count, reason = _run_probe(template, probe, policy, max_depth=limits.depth,
                                              remaining_states=limits.states - visited, deadline=deadline)
            visited += count
            traces.append(trace)
            if trace.outcome not in {"limited", "unmodeled", "unreachable"}:
                rerun += 1
            if reason:
                stop_reasons.add(reason)
            if reason in {"time", "states"}:
                break
        if len(probes) > limits.scenarios:
            stop_reasons.add("scenarios")
        result[key] = WorkflowExploration(workflow_id=key, fingerprint=fingerprint, traces=tuple(traces),
                                          states_visited=visited, planned_scenarios=len(probes),
                                          stop_reasons=tuple(sorted(stop_reasons)), scope_evidence_ids=evidence)
    cross = _review_prerequisites(templates, catalog, limits, result, rules_by_workflow, deadline,
                                  previous.cross_workflow if previous else None)
    resource = review_shared_resource(result, rules_by_workflow, deadline=deadline,
                                      previous=previous.shared_resource if previous else None,
                                      prerequisite_outcomes={(test.link.workflow_id, test.link.event): test.outcome
                                                             for test in cross.links} if cross else {})
    partial = bool(cross and cross.stop_reasons) or bool(resource and resource.outcome in {
        "sharing_unknown", "capacity_unknown", "conflicting_policy", "not_reachable", "limited",
    }) or any(
        run.stop_reasons or any(trace.outcome not in {"executed", "blocked", "denied"} for trace in run.traces)
        for run in result.values())
    evaluated = sum(trace.outcome not in {"limited", "unmodeled", "unreachable"}
                    for run in result.values() for trace in run.traces)
    return ScenarioReview(workflows=result, scenarios_evaluated=evaluated, scenarios_rerun=rerun, reused_workflows=reused,
                          coverage="no_workflows" if not result else "partial" if partial else "complete",
                          cross_workflow=cross, shared_resource=resource)
