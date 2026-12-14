"""Evaluate proposed scope without writing requirement or simulation records."""

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from hashlib import sha256
import re
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.decision_coverage import catalog_coverage
from briefready.dependency_graph import GraphDecision, coverage_answer_value
from briefready.freelancer_v3 import SimulationContext, simulate_v3
from briefready.living_brief import (
    BoundChange, ChangeAnalysis, ImpactPath, ImpactPreview, PreviewFinding, ProposedEvidence, RequirementImpact, reviewed_metadata,
)
from briefready.living_interpretation import meaningful_terms
from briefready.models import ChangeProposalRecord, EvidenceRecord, RequirementRecord, SimulationRunRecord, SourceRecord
from briefready.project_context import ProjectContext
from briefready.review_service import _attach_workflow_compilation
from briefready.scope_dependencies import capability_dependencies, shortlist_workflows, workflow_identities
from briefready.scope_events import requirement_keys
from briefready.simulation import ConfirmedFeature, SimulationResult
from briefready.simulation_store import (
    confirmed_features, discovery_route, graph_decisions, graph_resolution_ids, prior_decision_ids, simulation_context,
)


@dataclass
class PreviewInputs:
    plan: ImpactPreview
    project_id: UUID
    route: str
    before: list[ConfirmedFeature]
    after: list[ConfirmedFeature]
    baseline: SimulationResult | None
    context: SimulationContext
    before_states: dict[str, GraphDecision]
    after_states: dict[str, GraphDecision]
    before_covered: set[str]
    after_covered: set[str]
    requirement_keys: dict[UUID, set[str]]
    covered_keys_by_requirement: dict[UUID, set[str]]


def preview_key(proposal_id: UUID, version: int, fingerprint: str, clarification: str | None = None) -> str:
    mode = "manual" if clarification is None else "interpreted:" + sha256(clarification.encode()).hexdigest()
    return sha256(f"living-impact-v3:{proposal_id}:{version}:{fingerprint}:{mode}".encode()).hexdigest()


def _overlay(data: ProjectContext, proposal_id: UUID, changes: list[BoundChange]) -> tuple[ProjectContext, list[ProposedEvidence]]:
    rows = {row.id: row for row in data.requirements}
    evidence = data.evidence.copy()
    messages = data.messages_by_id.copy()
    sources = list(data.sources)
    proposed_evidence = []
    for index, change in enumerate(changes):
        key = change.result_requirement_id
        if change.edit.text is None:
            del rows[key]
            continue
        quote = change.edit.text
        version = change.prior.version + 1 if change.prior else 1
        source = SourceRecord(id=uuid5(proposal_id, f"source:{index}"), project_id=data.project.id,
                              raw_text=quote, kind="living_preview")
        span = EvidenceRecord(id=uuid5(proposal_id, f"evidence:{index}"), requirement_id=key,
                              requirement_version=version, source_id=source.id, start_offset=0,
                              end_offset=len(quote), quote=quote)
        prior_metadata = rows[key].decision_coverage if key in rows else None
        rows[key] = RequirementRecord(id=key, project_id=data.project.id, version=version, text=quote, status="confirmed",
            origin="explicit_requirement", decision_coverage=reviewed_metadata(change, version, prior_metadata))
        evidence[key, version] = [span]
        messages[source.id] = source
        sources.append(source)
        proposed_evidence.append(ProposedEvidence(id=span.id, change_index=index, quote=quote))
    return replace(data, requirements=tuple(rows.values()), sources=tuple(sources),
                   messages_by_id=messages, evidence=evidence), proposed_evidence


def _scope(session: Session, data: ProjectContext) -> list[ConfirmedFeature]:
    conditional = {row.id for row in data.requirements if row.decision_coverage.get("conditional")
                   and row.decision_coverage.get("kind") == "preference"}
    return [item for item in confirmed_features(session, data.project.id, projection=data)
            if item.requirement_id not in conditional]


def prepare_preview(session: Session, data: ProjectContext, proposal: ChangeProposalRecord,
                    fingerprint: str, *, interpreted: list[BoundChange] | None = None,
                    analysis: ChangeAnalysis | None = None) -> ImpactPreview | PreviewInputs:
    project_id = data.project.id
    edits = interpreted if interpreted is not None else [BoundChange.model_validate(item) for item in proposal.changes]
    plan = ImpactPreview(status="ready" if edits else "needs_mapping", base_revision=data.revision,
                         proposal_version=proposal.version, direct_changes=edits, analysis=analysis)
    before = _scope(session, data)
    if not edits:
        if analysis is None:
            raw = proposal.raw_request
            terms = meaningful_terms(raw)
            plan.suggested_workflows = list(shortlist_workflows(raw, [raw]))
            if re.search(r"\b(?:remove|replace|change|modify|correct|exclude|stop)\b", raw, re.I):
                ranked = sorted(((-len(terms & meaningful_terms(feature.text)), feature)
                                 for feature in before if not feature.private_profile),
                                key=lambda item: (item[0], str(item[1].requirement_id)))
                plan.mapping_suggestions = [RequirementImpact(
                    requirement_id=feature.requirement_id, text=feature.text,
                    evidence_ids=[span.id for span in feature.evidence], dependency_keys=[])
                    for overlap, feature in ranked if overlap <= -2 or (
                        overlap == -1 and len(terms) == 1 and plan.suggested_workflows
                        and set(shortlist_workflows(feature.text, [span.quote for span in feature.evidence]))
                        & set(plan.suggested_workflows))][:5]
        return plan
    overlay, plan.proposed_evidence = _overlay(data, proposal.id, edits)
    after = _scope(session, overlay)
    base_coverage = catalog_coverage(session, project_id, projection=data)
    proposed_coverage = catalog_coverage(session, project_id, projection=overlay)
    covered_keys: dict[UUID, set[str]] = defaultdict(set)
    for coverage in (base_coverage, proposed_coverage):
        for decision, requirements in coverage.resolved.items():
            for requirement in requirements:
                covered_keys[requirement].add(f"decision:{decision}")
    base_resolved = set(base_coverage.resolved) | graph_resolution_ids(before)
    proposed_resolved = set(proposed_coverage.resolved) | graph_resolution_ids(after)
    reconsider = base_resolved - proposed_resolved
    reconsider.update(item.removeprefix("decision:") for edit in edits for item in edit.old_keys if item.startswith("decision:"))
    plan.reconsider_decisions = sorted(reconsider - proposed_resolved)
    _, previously_asked = prior_decision_ids(session, project_id, before)
    before_states = graph_decisions(session, project_id)
    after_states = before_states.copy()
    after_states.update({key: GraphDecision(state="open") for key in plan.reconsider_decisions})
    after_states.update({key: GraphDecision(state="answered",
        value=coverage_answer_value(key, proposed_coverage.statements.get(key, []))) for key in proposed_coverage.resolved})
    snapshot = session.scalar(select(SimulationRunRecord).where(
        SimulationRunRecord.project_id == project_id, SimulationRunRecord.scope_fingerprint == fingerprint,
    ).order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc()).limit(1))
    comparison = snapshot or session.scalar(select(SimulationRunRecord).where(
        SimulationRunRecord.project_id == project_id, SimulationRunRecord.project_version <= data.revision,
    ).order_by(SimulationRunRecord.project_version.desc(), SimulationRunRecord.created_at.desc()).limit(1))
    prior = SimulationResult.model_validate(comparison.result_json) if comparison else None
    return PreviewInputs(
        plan, project_id, discovery_route(), before, after,
        prior, simulation_context(session, data.project),
        before_states, after_states, previously_asked | base_resolved,
        (previously_asked - set(plan.reconsider_decisions)) | proposed_resolved,
        {row.id: requirement_keys(row) for row in data.requirements if not row.decision_coverage.get("superseded")},
        covered_keys,
    )


def _paths(roots: list[set[str]]) -> list[ImpactPath]:
    index = capability_dependencies()
    by_key: dict[str, list[tuple[int, list[str]]]] = defaultdict(list)
    for change_index, keys in enumerate(roots):
        queue = deque([key] for key in sorted(keys))
        seen: set[str] = set()
        while queue:
            path = queue.popleft()
            key = path[-1]
            if key in seen:
                continue
            seen.add(key)
            by_key[key].append((change_index, path))
            queue.extend([*path, child] for child in sorted(index.direct(key)) if child not in seen)
    return [ImpactPath(key=key, path=min((path for _, path in paths), key=lambda item: (len(item), item)),
                       change_indexes=[position for position, _ in paths]) for key, paths in sorted(by_key.items())]


def evaluate_preview(inputs: PreviewInputs) -> ImpactPreview:
    plan = inputs.plan
    baseline = simulate_v3(inputs.before, resolved_decisions=inputs.before_covered, primary_decisions=set(),
                           decisions=inputs.before_states, task_review=False, previous_recognition=inputs.baseline)
    result = simulate_v3(inputs.after, resolved_decisions=inputs.after_covered, primary_decisions=set(),
                         decisions=inputs.after_states, task_review=False, previous_recognition=inputs.baseline)
    result.discovery_route = inputs.route
    _attach_workflow_compilation(inputs.project_id, inputs.after, result, inputs.baseline, context=inputs.context,
                                 covered=inputs.after_covered, allow_novel=False)
    before_caps = {item for values in baseline.capabilities.values() for item in values}
    after_caps = {item for values in result.capabilities.values() for item in values}
    plan.introduced_capabilities = sorted(after_caps - before_caps)
    explicit_exclusions = {item for change in plan.direct_changes for item in change.excluded_capabilities}
    removed_ids = {change.result_requirement_id for change in plan.direct_changes if change.edit.kind == "remove"}
    removed_support = {capability for capability in before_caps if
                       {key for key, caps in baseline.capabilities.items() if capability in caps} <= removed_ids}
    plan.removed_capabilities = sorted((before_caps - after_caps) & (explicit_exclusions | removed_support))
    workflow_caps = {workflow.id: set(workflow.capabilities) for workflow in workflow_identities()}
    before_workflows = {key for key, caps in workflow_caps.items() if caps & before_caps}
    after_workflows = {key for key, caps in workflow_caps.items() if caps & after_caps}
    plan.introduced_workflows = sorted(after_workflows - before_workflows)
    plan.removed_workflows = sorted(key for key in before_workflows - after_workflows
                                   if workflow_caps[key] & before_caps <= set(plan.removed_capabilities))

    roots = []
    edited_ids = {change.result_requirement_id for change in plan.direct_changes}
    for index, change in enumerate(plan.direct_changes):
        key = change.result_requirement_id
        capabilities = set(baseline.capabilities.get(key, [])) | set(result.capabilities.get(key, []))
        mapped = {*change.old_keys, *change.proposed_keys, *(f"capability:{item}" for item in capabilities)}
        mapped.update(inputs.covered_keys_by_requirement.get(key, ()))
        for wording in filter(None, (change.edit.text, change.prior.text if change.prior else None)):
            mapped.update(f"workflow:{key}" for key in shortlist_workflows(wording, [wording])
                          if not {f"capability:{capability}" for capability in workflow_caps[key]} & mapped)
        roots.append({f"requirement:{key}", *mapped})
        if not change.private_profile and (not mapped or (change.edit.kind == "exclude" and not change.excluded_capabilities)):
            plan.unmapped_change_indexes.append(index)
    plan.dependency_impacts = _paths(roots)
    impacted = {item.key for item in plan.dependency_impacts}
    plan.affected_workflows = sorted(key for key in before_workflows | after_workflows if f"workflow:{key}" in impacted)
    for feature in inputs.before:
        key = feature.requirement_id
        if key in edited_ids or feature.private_profile:
            continue
        dependencies = inputs.requirement_keys[key] | {f"capability:{item}" for item in baseline.capabilities.get(key, [])}
        overlap = impacted & dependencies
        if overlap:
            plan.affected_requirements.append(RequirementImpact(requirement_id=key, text=feature.text,
                evidence_ids=[item.id for item in feature.evidence], dependency_keys=sorted(overlap)))
        else:
            plan.unaffected_requirement_ids.append(key)
    prior_findings = {item.decision_id for item in baseline.findings if item.origin == "graph"}
    current_findings = {item.decision_id for item in result.findings if item.origin == "graph"}
    plan.new_findings = [PreviewFinding(decision_id=item.decision_id, question=item.question,
                         requirement_id=item.triggering_requirement_id, evidence_ids=item.evidence_ids, critical=item.critical,
                         scenario_trace_id=item.scenario_trace_id) for item in result.findings
                         if item.decision_id in current_findings - prior_findings and item.owner in {"client", "joint"}]
    plan.targeted_findings = [
        item for item in result.findings
        if item.decision_id in current_findings - prior_findings and item.owner in {"client", "joint"}
        and not item.blocked_by and not item.deferred and item.evidence_ids
        and (item.triggering_requirement_id in edited_ids or f"decision:{item.decision_id}" in impacted
             or item.decision_id in plan.reconsider_decisions)
    ]
    missing_findings = prior_findings - current_findings
    plan.resolved_finding_ids = sorted(missing_findings & inputs.after_covered)
    plan.retired_finding_ids = sorted(missing_findings - inputs.after_covered)
    if compilation := result.workflow_compilation:
        plan.compiler_status = compilation.provider_status
        new_evidence = {str(item.id) for item in plan.proposed_evidence}
        plan.grounded_rule_count = sum(any(clause.split(":", 1)[0] in new_evidence for clause in rule.clause_ids)
                                       for rule in compilation.rules)
        plan.recompiled_groups = compilation.checked_groups
        plan.reused_groups = compilation.reused_groups
    if scenarios := result.workflow_scenarios:
        plan.symbolic_coverage = scenarios.coverage
        plan.scenarios_rerun = scenarios.scenarios_rerun
        plan.reused_workflows = scenarios.reused_workflows
    plan.consistency = result.workflow_consistency
    return plan
