"""Load evidenced scope and append provisional simulation snapshots."""

import hashlib
import json
import os
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import derive_capabilities
from briefready.config import intelligence_upgrade_enabled, load_settings
from briefready.freelancer_v3 import ENGINE_VERSION, PriorQuestion, SimulationContext
from briefready.models import (
    AnswerRecord,
    DecisionRecord,
    EvidenceRecord,
    ProjectRecord,
    RequirementRecord,
    QuestionRecord,
    SimulationRunRecord,
    SourceRecord,
)
from briefready.repository import ConflictError, NotFoundError
from briefready.simulation import ConfirmedFeature, Finding, SimulationEvidence, SimulationResult
from briefready.dependency_graph import GraphDecision, answer_value, coverage_answer_value, graph_fingerprint, load_dependency_graph
from briefready.decision_coverage import catalog_coverage
from briefready.planner import load_domain_rules
from briefready.project_context import ProjectContext, load_project_context
from briefready.secondary import SecondaryPolicy
from briefready.workflow_compilation import WORKFLOW_COMPILER_VERSION, symbolic_workflow_enabled
from briefready.workflow_discovery import WORKFLOW_DISCOVERY_VERSION, novel_workflow_enabled, workflow_risk_weights
from briefready.workflow_doubts import publish_workflow_doubts
from briefready.workflow_scenarios import WORKFLOW_EXPLORER_VERSION, load_workflow_probes
from briefready.workflow_templates import load_workflow_templates


def private_profile_requirement(data: ProjectContext, requirement: RequirementRecord, profile_ids: set[str]) -> bool:
    metadata = requirement.decision_coverage or {}
    if metadata.get("private_profile") or profile_ids.intersection(metadata.get("links", {})):
        return True
    for span in data.evidence.get((requirement.id, requirement.version), []):
        origin = data.origin(span)
        if isinstance(origin, AnswerRecord):
            question = data.questions_by_id.get(origin.question_id)
            decision = data.decisions_by_id.get(question.decision_id) if question else None
            if decision and decision.rule_id in profile_ids:
                return True
    return False


def confirmed_features(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> list[ConfirmedFeature]:
    """Reject a Confirmed record if its current evidence cannot be located."""
    data = projection or load_project_context(session, project_id)
    profile_ids = {rule.id for rule in load_domain_rules().decisions if rule.profile}
    features: list[ConfirmedFeature] = []
    for requirement in data.requirements:
        if requirement.status != "confirmed" or (requirement.decision_coverage or {}).get("superseded"):
            continue
        evidence = data.evidence.get((requirement.id, requirement.version), [])
        if not evidence:
            raise ConflictError("Confirmed requirement lacks current evidence")
        private_profile = private_profile_requirement(data, requirement, profile_ids)
        conversation_reviewed = False
        for span in evidence:
            origin = data.origin(span)
            if origin is None or origin.project_id != project_id:
                raise ConflictError("Confirmed evidence origin is missing")
            if (span.start_offset < 0 or span.end_offset <= span.start_offset or span.end_offset > len(origin.raw_text)
                or origin.raw_text[span.start_offset:span.end_offset] != span.quote):
                raise ConflictError("Confirmed evidence span no longer matches")
            if isinstance(origin, SourceRecord) and origin.kind == "conversation_review":
                conversation_reviewed = True
        metadata = requirement.decision_coverage or {}
        current_metadata = metadata if metadata.get("requirement_version") == requirement.version else {}
        reviewed = current_metadata.get("reviewed_capabilities", [])
        features.append(
            ConfirmedFeature(
                requirement_id=requirement.id,
                requirement_version=requirement.version,
                text=requirement.text,
                capabilities=derive_capabilities([requirement]) | set(reviewed),
                decision_ids={key for key, state in current_metadata.get("links", {}).items() if state == "resolved"},
                capability_reviewed=bool(current_metadata.get("capability_reviewed")),
                private_profile=private_profile,
                conversation_reviewed=conversation_reviewed,
                rule_modality=("preference" if metadata.get("kind") == "preference" else "mandatory"
                               if metadata.get("kind") in {"requirement", "policy", "constraint"} else None),
                evidence=[SimulationEvidence(id=span.id, quote=span.quote, answer_id=span.answer_id) for span in evidence],
            )
        )
    return features


def existing_simulation(session: Session, project_id: UUID, project_version: int) -> SimulationRunRecord | None:
    return session.scalar(
        select(SimulationRunRecord).where(
            SimulationRunRecord.project_id == project_id,
            SimulationRunRecord.project_version == project_version,
            SimulationRunRecord.scope_fingerprint == scope_fingerprint(session, project_id),
        )
    )


def scope_fingerprint(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> str:
    load_settings()
    data = projection or load_project_context(session, project_id)
    digest = hashlib.sha256()
    framing = [data.project.draft_objective, data.project.draft_domain]
    digest.update(json.dumps([ENGINE_VERSION, *framing]).encode())
    digest.update(b"contextual-capability-review")
    if intelligence_upgrade_enabled():
        digest.update(b"incremental-quality-v1")
    digest.update(discovery_route().encode())
    digest.update(graph_fingerprint().encode())
    digest.update(load_domain_rules().model_dump_json().encode())
    if symbolic_workflow_enabled():
        digest.update(load_workflow_templates().model_dump_json().encode())
        digest.update(load_workflow_probes().model_dump_json().encode())
    for row in sorted(data.requirements, key=lambda item: item.id):
        if row.status != "confirmed" and not (intelligence_upgrade_enabled() and row.status == "unclear"):
            continue
        digest.update(f"{row.id}:{row.version}:{row.text}\n".encode("utf-8"))
        digest.update(json.dumps(row.decision_coverage or {}, sort_keys=True).encode())
        spans = data.evidence.get((row.id, row.version), [])
        for span in spans:
            digest.update(json.dumps([str(span.id), str(span.source_id), str(span.answer_id),
                                      span.start_offset, span.end_offset, span.quote]).encode())
            origin = data.origin(span)
            if isinstance(origin, SourceRecord) and origin.kind == "conversation_review":
                digest.update(b"conversation-capability-discovery-v1")
    for row in sorted(data.decisions, key=lambda item: item.id):
        digest.update(json.dumps([str(row.id), row.rule_id, row.version, row.state, row.answer],
            ensure_ascii=False).encode())
    for row in sorted(data.questions, key=lambda item: item.id):
        digest.update(json.dumps([str(row.id), row.state, row.prompt]).encode())
    return digest.hexdigest()


def discovery_route() -> str:
    """The model selection participates in reuse without storing endpoint details."""
    selection = [os.getenv(name) for name in ("API_PROVIDER", "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_LIGHT_DEPLOYMENT",
        "AZURE_OPENAI_REASONING_DEPLOYMENT",
        "CAPABILITY_CLASSIFIER_MODE", "MICROSOFT_DECISIONS_ENDPOINT", "MICROSOFT_DECISIONS_DEPLOYMENT",
        "BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED",
        "MICROSOFT_DECISIONS_MIN_CONFIDENCE", "MICROSOFT_DECISIONS_MAX_QUESTIONS")]
    if symbolic_workflow_enabled():
        selection.extend([str(WORKFLOW_COMPILER_VERSION), str(WORKFLOW_EXPLORER_VERSION), str(WORKFLOW_DISCOVERY_VERSION),
                          str(novel_workflow_enabled()), workflow_risk_weights().model_dump_json()])
    return hashlib.sha256(json.dumps(selection).encode()).hexdigest()


def simulation_context(session: Session, project: ProjectRecord) -> SimulationContext:
    rules = load_domain_rules()
    profile = {rule.id for rule in rules.decisions if rule.profile}
    rows = session.execute(select(QuestionRecord, DecisionRecord).join(
        DecisionRecord, QuestionRecord.decision_id == DecisionRecord.id
    ).where(QuestionRecord.project_id == project.id).order_by(QuestionRecord.created_at.desc(), QuestionRecord.id))
    questions = []
    for question, decision in rows:
        if decision.rule_id in profile:
            continue
        answer = question.planning_metadata.get("historical_answer", decision.answer)
        questions.append(PriorQuestion(rule_id=decision.rule_id, prompt=question.prompt[:600], state=question.state,
                                      answer=answer if answer and len(answer) <= 600 else None))
    return SimulationContext(objective=project.draft_objective, category=project.draft_domain,
                             prior_questions=questions[:30],
                             catalog_questions={rule.id: rule.prompt for rule in rules.decisions if not rule.profile})


def graph_decisions(session: Session, project_id: UUID) -> dict[str, GraphDecision]:
    """Only current, confirmed answer evidence may open a value-dependent branch."""
    backed = set(session.scalars(
        select(QuestionRecord.decision_id)
        .join(AnswerRecord, AnswerRecord.question_id == QuestionRecord.id)
        .join(EvidenceRecord, EvidenceRecord.answer_id == AnswerRecord.id)
        .join(RequirementRecord, RequirementRecord.id == EvidenceRecord.requirement_id)
        .where(QuestionRecord.project_id == project_id,
            RequirementRecord.project_id == project_id, RequirementRecord.status == "confirmed",
            EvidenceRecord.requirement_version == RequirementRecord.version)
    ))
    rows = session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id))
    result = {row.rule_id: GraphDecision(
        state=row.state if row.id in backed else "deferred" if row.state == "deferred" else "open",
        value=answer_value(row.rule_id, row.answer or "") if row.id in backed and row.state == "answered" else None,
    ) for row in rows if row.rule_id}
    coverage = catalog_coverage(session, project_id)
    for rule_id in coverage.uncertain:
        result[rule_id] = GraphDecision(state="open")
    for rule_id in coverage.resolved:
        if rule_id not in result or result[rule_id].state != "answered":
            result[rule_id] = GraphDecision(state="answered",
                value=coverage_answer_value(rule_id, coverage.statements.get(rule_id, [])))
    return result


def save_simulation(
    session: Session,
    project_id: UUID,
    result: SimulationResult,
    *,
    expected_project_version: int,
    expected_scope_fingerprint: str | None = None,
) -> SimulationRunRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    from briefready.workflow_execution import assert_stage_lease

    assert_stage_lease(session, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; rerun the simulation")
    current_fingerprint = scope_fingerprint(session, project_id)
    if expected_scope_fingerprint is not None and expected_scope_fingerprint != current_fingerprint:
        raise ConflictError("Simulation inputs changed; rerun the simulation")
    existing = existing_simulation(session, project_id, expected_project_version)
    if existing is not None:
        return existing
    confirmed = confirmed_features(session, project_id)
    confirmed_ids = {feature.requirement_id for feature in confirmed}
    if any(finding.triggering_requirement_id not in confirmed_ids for finding in result.findings):
        raise ConflictError("Simulation cites a requirement that is no longer confirmed")
    if any(module.triggering_requirement_id not in confirmed_ids for module in result.modules):
        raise ConflictError("Simulation module cites a requirement that is no longer confirmed")
    if intelligence_upgrade_enabled():
        coverage = catalog_coverage(session, project_id)
        cancellation_objectives = {span.id for feature in confirmed if not feature.private_profile for span in feature.evidence
                                   if re.search(r"\b(?:reduce|minimi[sz]e|prevent)\b[^.!?]{0,50}\border cancellations?\b",
                                                span.quote, re.I)}
        for finding in result.findings:
            if finding.decision_id == "refund_policy" and cancellation_objectives:
                finding.priority = max(finding.priority or 0, 0.60)
                finding.evidence_ids = sorted(set(finding.evidence_ids) | cancellation_objectives)
            if (finding.origin != "graph" or finding.scenario_trace_id or not finding.evidence_ids
                    or finding.decision_id in coverage.resolved or finding.blocked_by or finding.deferred
                    or finding.owner not in {"client", "joint"}
                    or (finding.decision_id not in coverage.uncertain and finding.decision_id not in coverage.unresolved_aspects)):
                continue
            finding.source = "incremental_quality"
            finding.rationale = "Current client evidence covers only part of this decision or needs clarification."
    run = SimulationRunRecord(
        project_id=project_id,
        project_version=expected_project_version,
        scope_fingerprint=current_fingerprint,
        result_json=result.model_dump(mode="json"),
    )
    session.add(run)
    session.flush()
    policy = SecondaryPolicy()
    publish_workflow_doubts(session, run, result, clarification_open=project.living_revision is None and not project.secondary_stopped
                            and project.secondary_rounds_used < policy.max_rounds
                            and project.secondary_questions_asked < policy.max_questions,
                            evidence_by_requirement={feature.requirement_id: {span.id for span in feature.evidence}
                                                     for feature in confirmed if not feature.private_profile})
    from briefready.incremental_quality import run_incremental_quality

    run_incremental_quality(session, project_id, checkpoint="after_freelancer_simulation")
    return run


def current_simulation(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> SimulationResult | None:
    run = session.scalar(select(SimulationRunRecord).where(
        SimulationRunRecord.project_id == project_id,
    ).order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc()).limit(1))
    if run is None or run.scope_fingerprint != scope_fingerprint(session, project_id, projection=projection):
        return None
    return SimulationResult.model_validate(run.result_json)


def current_findings(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> list[Finding]:
    result = current_simulation(session, project_id, projection=projection)
    return result.findings if result is not None else []


def prior_decision_ids(
    session: Session, project_id: UUID, features: list[ConfirmedFeature] | None = None,
) -> tuple[set[str], set[str]]:
    rows = session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id))
    all_ids: set[str] = set()
    resolved: set[str] = set(catalog_coverage(session, project_id).resolved)
    for row in rows:
        if row.rule_id:
            all_ids.add(row.rule_id)
            if row.state == "answered":
                resolved.add(row.rule_id)
    features = confirmed_features(session, project_id) if features is None else features
    resolved.update(graph_resolution_ids(features))
    return resolved, all_ids


def graph_resolution_ids(features: list[ConfirmedFeature]) -> set[str]:
    quotes = [span.quote for feature in features if not feature.private_profile for span in feature.evidence
              if not re.search(r"\b(no|not|never|maybe|might|probably|unless|except)\b|\?", span.quote, re.I)]
    return {node.id for node in load_dependency_graph().nodes
            if any(re.search(pattern, quote, re.I) for pattern in node.resolution_patterns for quote in quotes)}

