"""Load evidenced scope and append provisional simulation snapshots."""

import hashlib
import json
import os
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.capabilities import derive_capabilities
from briefready.config import load_settings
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
        private_profile = bool(profile_ids.intersection((requirement.decision_coverage or {}).get("links", {})))
        for span in evidence:
            origin = data.origin(span)
            if origin is None or origin.project_id != project_id:
                raise ConflictError("Confirmed evidence origin is missing")
            if (span.start_offset < 0 or span.end_offset <= span.start_offset or span.end_offset > len(origin.raw_text)
                or origin.raw_text[span.start_offset:span.end_offset] != span.quote):
                raise ConflictError("Confirmed evidence span no longer matches")
            if isinstance(origin, AnswerRecord):
                question = data.questions_by_id.get(origin.question_id)
                decision = data.decisions_by_id.get(question.decision_id) if question else None
                private_profile |= bool(decision and decision.rule_id in profile_ids)
        metadata = requirement.decision_coverage or {}
        reviewed = metadata.get("reviewed_capabilities", []) if metadata.get("requirement_version") == requirement.version else []
        features.append(
            ConfirmedFeature(
                requirement_id=requirement.id,
                requirement_version=requirement.version,
                text=requirement.text,
                capabilities=set() if metadata.get("conditional") else derive_capabilities([requirement]) | set(reviewed),
                capability_reviewed=bool(metadata.get("capability_reviewed") and
                                         metadata.get("requirement_version") == requirement.version),
                private_profile=private_profile,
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
    digest.update(discovery_route().encode())
    digest.update(graph_fingerprint().encode())
    digest.update(load_domain_rules().model_dump_json().encode())
    for row in sorted(data.requirements, key=lambda item: item.id):
        if row.status != "confirmed":
            continue
        digest.update(f"{row.id}:{row.version}:{row.text}\n".encode("utf-8"))
        digest.update(json.dumps(row.decision_coverage or {}, sort_keys=True).encode())
        spans = data.evidence.get((row.id, row.version), [])
        for span in spans:
            digest.update(json.dumps([str(span.id), str(span.source_id), str(span.answer_id),
                                      span.start_offset, span.end_offset, span.quote]).encode())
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
        "MICROSOFT_DECISIONS_MIN_CONFIDENCE", "MICROSOFT_DECISIONS_MAX_QUESTIONS")]
    return hashlib.sha256(json.dumps(selection).encode()).hexdigest()


def simulation_context(session: Session, project: ProjectRecord) -> SimulationContext:
    rules = load_domain_rules()
    profile = {rule.id for rule in rules.decisions if rule.profile}
    rows = session.execute(select(QuestionRecord, DecisionRecord).join(
        DecisionRecord, QuestionRecord.decision_id == DecisionRecord.id
    ).where(QuestionRecord.project_id == project.id).order_by(QuestionRecord.created_at.desc(), QuestionRecord.id))
    questions = [
        PriorQuestion(rule_id=decision.rule_id, prompt=question.prompt[:600], state=question.state,
                      answer=decision.answer if decision.answer and len(decision.answer) <= 600 else None)
        for question, decision in rows if decision.rule_id not in profile
    ]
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
        if rule_id not in result:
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
    confirmed_ids = {feature.requirement_id for feature in confirmed_features(session, project_id)}
    if any(finding.triggering_requirement_id not in confirmed_ids for finding in result.findings):
        raise ConflictError("Simulation cites a requirement that is no longer confirmed")
    if any(module.triggering_requirement_id not in confirmed_ids for module in result.modules):
        raise ConflictError("Simulation module cites a requirement that is no longer confirmed")
    run = SimulationRunRecord(
        project_id=project_id,
        project_version=expected_project_version,
        scope_fingerprint=current_fingerprint,
        result_json=result.model_dump(mode="json"),
    )
    session.add(run)
    session.flush()
    return run


def current_findings(session: Session, project_id: UUID, *, projection: ProjectContext | None = None) -> list[Finding]:
    run = session.scalar(select(SimulationRunRecord).where(
        SimulationRunRecord.project_id == project_id,
    ).order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc()).limit(1))
    if run is None or run.scope_fingerprint != scope_fingerprint(session, project_id, projection=projection):
        return []
    return SimulationResult.model_validate(run.result_json).findings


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
    quotes = [span.quote for feature in features if not feature.private_profile for span in feature.evidence
              if not re.search(r"\b(no|not|never|maybe|might|probably|unless|except)\b|\?", span.quote, re.I)]
    for node in load_dependency_graph().nodes:
        if any(re.search(pattern, quote, re.I) for pattern in node.resolution_patterns for quote in quotes):
            resolved.add(node.id)
    return resolved, all_ids

