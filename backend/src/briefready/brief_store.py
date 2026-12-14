"""Append immutable initial brief snapshots from PostgreSQL records."""

from uuid import UUID
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from briefready.brief import assemble_initial_brief
from briefready.brief_synthesis import SUPPORTED_VALIDATION_CONFIGS, document_fact_issues, document_matches
from briefready.contracts import Decision, EvidenceSpan, Requirement, Source
from briefready.models import (
    BriefVersionRecord,
    AnswerRecord,
    DecisionRecord,
    EvidenceRecord,
    ProjectRecord,
    QualityRunRecord,
    RequirementRecord,
    SourceRecord,
)
from briefready.repository import ConflictError, NotFoundError
from briefready.simulation_store import confirmed_features
from briefready.question_service import explain_primary_questions, unasked_primary_gaps
from briefready.decision_coverage import Coverage, catalog_coverage
from briefready.dependency_graph import normalized_question
from briefready.secondary_store import outstanding_secondary
from briefready.prompt_data import data_json
from briefready.simulation_store import current_findings, current_simulation
from briefready.config import intelligence_upgrade_enabled
from briefready.planner import load_domain_rules
from briefready.primary_catalog import load_questions, PRIMARY_DECISION_PREFIX
from briefready.project_context import ProjectContext, load_project_context
from briefready.dependency_graph import load_dependency_graph


@dataclass(frozen=True)
class ProjectBriefContext:
    revision: int
    facts: dict[str, dict]
    conversation: list[dict]
    resolved: set[str]
    pending: dict[str, str]
    decisions: list[dict]
    findings: list[dict]
    title: str
    unconfirmed: tuple[dict, ...] = ()
    capabilities: tuple[str, ...] = ()

    @property
    def fingerprint(self) -> str:
        content = [self.facts, self.conversation, sorted(self.resolved), self.pending, self.decisions,
                   self.findings, self.title, self.unconfirmed, self.capabilities]
        return sha256(data_json(content).encode()).hexdigest()


def project_brief_context(session: Session, project_id: UUID, *, projection: ProjectContext | None = None,
                          coverage: Coverage | None = None) -> ProjectBriefContext:
    data = projection or load_project_context(session, project_id)
    project = data.project
    coverage = coverage or catalog_coverage(session, project_id, projection=data)
    from briefready.review_doubt import review_doubt_marks

    prompts = {mark.get("answer_id"): mark["prompt"] for mark in review_doubt_marks(project.primary_dialogue or {})
               if mark.get("prompt")}
    conversation = [{
        "id": str(row.id), "text": row.raw_text, "type": "source",
        **({"question": prompts[str(row.id)]} if str(row.id) in prompts else {}),
    } for row in data.sources]
    conversation.extend({"id": str(row.id), "text": row.raw_text, "type": "answer"} for row in data.answers)
    rows = sorted(data.requirements, key=lambda row: row.id)
    by_id = {row.id: row for row in rows}
    spans: dict[UUID, list[dict]] = {}
    for (requirement_id, _), evidence in data.evidence.items():
        spans[requirement_id] = [{"id": str(span.id), "message_id": str(span.source_id or span.answer_id),
                                  "start": span.start_offset, "end": span.end_offset, "quote": span.quote}
                                 for span in evidence]
    facts = {}
    active_capabilities: set[str] = set()
    for feature in sorted(confirmed_features(session, project_id, projection=data), key=lambda item: item.requirement_id):
        row = by_id[feature.requirement_id]
        metadata = row.decision_coverage or {}
        if metadata.get("superseded"):
            continue
        facts[str(row.id)] = {"text": row.text, "version": row.version, "metadata": metadata,
                             "evidence": spans.get(row.id, [])}
        active_capabilities.update(feature.capabilities)
    decisions = [{"id": row.rule_id or str(row.id), "topic": row.topic, "state": row.state, "owner": row.owner}
                 for row in sorted(data.decisions, key=lambda item: item.id)]
    findings = [item.model_dump(mode="json") for item in current_findings(session, project_id, projection=data)]
    def unique_value(keys: list[str], metadata_keys: set[str] | None = None) -> str | None:
        values: dict[str, str] = {}
        if metadata_keys:
            for fact in facts.values():
                metadata = fact["metadata"]
                value = metadata.get("value")
                if (metadata.get("kind") == "metadata" and metadata.get("fact_key") in metadata_keys
                        and not metadata.get("conditional") and isinstance(value, str) and value.strip()
                        and any(re.search(r"(?<!\w)" + re.escape(value.strip()) + r"(?!\w)", span["quote"], re.I)
                                for span in fact["evidence"])):
                    values.setdefault(value.strip().casefold(), value.strip())
        for key in keys:
            fact = facts.get(key)
            if not fact:
                continue
            value = fact["metadata"].get("value") or re.sub(
                r"^(?:project|business|company|organization)[ _](?:name|title)\s*(?:is|:)\s*",
                "", fact["text"], flags=re.I)
            if value.strip():
                values.setdefault(value.strip().casefold(), value.strip())
        return next(iter(values.values())) if len(values) == 1 else None

    project_name = unique_value([str(key) for key in coverage.resolved.get("project_name", [])], {"project_name"})
    business_name = unique_value([str(key) for key in coverage.resolved.get("business_name", [])],
                                 {"business_name", "company_name", "organization_name"})
    project_type = unique_value([key for key, fact in facts.items()
                                 if fact["metadata"].get("fact_key") in {"project_type", "business_type"}
                                 and fact["metadata"].get("value")])
    type_title = "Website Project"
    if project_type:
        type_title = (project_type[0].upper() + project_type[1:] if re.search(r"\bweb\s?site\b", project_type, re.I)
                      else f"{project_type} Website")
    title = project_name or (f"{business_name} Website" if business_name else type_title)
    pending = material_decisions(session, project, facts, coverage, decisions, findings, projection=data)
    unconfirmed = tuple({"id": str(row.id), "text": row.text, "version": row.version, "status": row.status,
                         **({"review_pending": True} if (row.decision_coverage or {}).get("review_pending") else {}),
                         "evidence": spans.get(row.id, [])} for row in rows
                        if row.status != "confirmed" and not (row.decision_coverage or {}).get("superseded")
                        and row.id not in coverage.resolved_gap_ids)
    exclusions = {key.removeprefix("exclude:") for key in active_capabilities if key.startswith("exclude:")}
    capabilities = tuple(sorted(key for key in active_capabilities if key not in exclusions and not key.startswith("exclude:")))
    return ProjectBriefContext(project.version, facts, conversation, set(coverage.resolved), pending, decisions,
                               findings, title, unconfirmed, capabilities)


def bound_audits(session: Session, project_id: UUID, brief_ids: list[UUID]) -> dict[str, QualityRunRecord]:
    if not brief_ids:
        return {}
    reports = session.scalars(select(QualityRunRecord).where(
        QualityRunRecord.project_id == project_id,
        QualityRunRecord.result_json["reliability"]["brief_id"].as_string().in_(list(map(str, brief_ids))),
    ).order_by(QualityRunRecord.project_version.desc()))
    bound: dict[str, QualityRunRecord] = {}
    for report in reports:
        bound.setdefault(report.result_json["reliability"]["brief_id"], report)
    return bound


def bound_audit(session: Session, brief: BriefVersionRecord) -> QualityRunRecord | None:
    return bound_audits(session, brief.project_id, [brief.id]).get(str(brief.id))


def snapshot_audit_status(brief: BriefVersionRecord, report: QualityRunRecord | None) -> str:
    """Check the immutable snapshot's audit independently of today's project scope."""
    if report is None:
        return "unverified"
    reliability = report.result_json.get("reliability", {})
    if not isinstance(reliability, dict):
        return "mismatch"
    digest = sha256(brief.content_markdown.encode()).hexdigest()
    if (report.project_id != brief.project_id or reliability.get("brief_id") != str(brief.id)
            or reliability.get("brief_version", brief.version) != brief.version
            or reliability.get("content_digest") != digest
            or reliability.get("source_revision") != brief.source_project_version
            or reliability.get("validation_config") not in SUPPORTED_VALIDATION_CONFIGS
            or not isinstance(reliability.get("context_fingerprint"), str)
            or not reliability["context_fingerprint"]
            or (reliability.get("validated") is True and reliability.get("verified_content_digest") != digest)):
        return "mismatch"
    return "validated" if reliability.get("validated") is True and report.result_json.get("document_audit_status") == "passed" else "unverified"


def brief_validation_status(session: Session, brief: BriefVersionRecord, *, projection: ProjectContext | None = None,
                            coverage: Coverage | None = None, report: QualityRunRecord | None = None) -> str:
    project = projection.project if projection else session.get(ProjectRecord, brief.project_id)
    if project is None or (project.living_revision is not None and brief.source_project_version < project.living_revision):
        return "stale"
    report = report or bound_audit(session, brief)
    if report is None:
        return "generated_draft" if brief.origin == "generated" else "unvalidated_draft"
    status = snapshot_audit_status(brief, report)
    if status == "mismatch":
        return "stale"
    try:
        context = project_brief_context(session, brief.project_id, projection=projection, coverage=coverage)
    except ConflictError:
        return "stale"
    if context.fingerprint != report.result_json["reliability"].get("context_fingerprint"):
        return "stale"
    if status == "validated" and publication_blockers(session, brief.project_id, context, projection=projection):
        return "unvalidated_draft"
    return "validated" if status == "validated" else "unvalidated_draft"


def publication_blockers(session: Session, project_id: UUID, context: ProjectBriefContext, *,
                         projection: ProjectContext | None = None) -> list[str]:
    if not intelligence_upgrade_enabled():
        return []
    rules = {item.id for item in load_domain_rules().decisions if item.critical}
    rules.update(item["decision_id"] for item in context.findings if item["critical"] and not item["blocked_by"]
                 and item["owner"] in {"client", "joint"})
    unresolved_findings = any(item["decision_id"] in rules and item["decision_id"] not in context.resolved
                              and item["critical"] and not item["blocked_by"] for item in context.findings)
    issues = ["A critical project decision is still unresolved."] if context.pending.keys() & rules or unresolved_findings else []
    result = current_simulation(session, project_id, projection=projection)
    if result and result.workflow_consistency and result.workflow_consistency.status == "unsat":
        issues.append("Some current project policies contradict each other.")
    if any(item.get("review_pending") for item in context.unconfirmed):
        issues.append("Some client evidence still needs review.")
    return issues


def carry_audit(session: Session, previous: BriefVersionRecord, snapshot: BriefVersionRecord, version: int) -> None:
    report = bound_audit(session, previous)
    if report is None:
        return
    payload = dict(report.result_json)
    payload["reliability"] = {**payload["reliability"], "brief_id": str(snapshot.id), "brief_version": snapshot.version}
    payload["finalization_allowed"] = (payload["reliability"]["validated"]
        and not payload["reliability"].get("publication_blockers") and snapshot.review_status == "reviewed_draft")
    session.add(QualityRunRecord(project_id=snapshot.project_id, project_version=version, result_json=payload))


def material_decisions(session: Session, project: ProjectRecord, facts: dict[str, dict], coverage: Coverage,
                       decisions: list[dict], findings: list[dict], *,
                       projection: ProjectContext | None = None) -> dict[str, str]:
    resolved = set(coverage.resolved)
    rules = {rule.id: rule for rule in load_domain_rules().decisions}
    graph = {node.id: node for node in load_dependency_graph().nodes if node.kind == "decision"}
    primary = {PRIMARY_DECISION_PREFIX + item.id: item for item in load_questions().questions}
    blocked: set[str] = set()
    pending: dict[str, str] = {}
    if facts:
        plan = explain_primary_questions(session, project.id, expected_project_version=project.version,
                                         projection=projection, coverage=coverage)
        for candidate in plan.candidates:
            rule = rules[candidate.rule_id]
            if candidate.eligibility in {"excluded_scope", "inactive_scope"}:
                blocked.add(rule.id)
            if (candidate.eligibility in {"eligible", "question_budget_reached"}
                and not rule.profile and rule.owner in {"client", "joint"}
                and (rule.critical or rule.impact >= .65)):
                pending[rule.id] = rule.brief_label or rule.prompt
    for finding in findings:
        if (finding["owner"] in {"client", "joint"} and not finding["deferred"] and not finding["blocked_by"]
            and (finding["critical"] or finding["severity"] in {"high", "critical"})):
            pending[finding["decision_id"]] = finding["question"]
    for decision in decisions:
        key = decision["id"]
        rule = rules.get(key)
        if decision["state"] != "answered" and decision["owner"] in {"client", "joint"}:
            definition = primary.get(key)
            if definition and definition.decision in resolved:
                continue
            wording = (rule.brief_label or rule.prompt if rule else graph[key].question if key in graph
                       else definition.prompt or rules[definition.decision].prompt if definition else decision["topic"])
            pending[key] = wording or "Confirm the remaining project decision"
    for fact in facts.values():
        metadata = fact["metadata"]
        if metadata.get("remaining_aspects"):
            for key, state in metadata.get("links", {}).items():
                if key in (pending.keys() | rules.keys() | graph.keys()) and state in {"partial", "conditional", "uncertain"}:
                    pending[key] = "; ".join(dict.fromkeys(metadata["remaining_aspects"]))
    for key, aspects in coverage.unresolved_aspects.items():
        if key in pending and aspects:
            pending[key] = " ".join(aspects)
    aliases = {"shipping_regions": "delivery_regions", "shipping_coverage": "delivery_regions",
               "primary_slot:objective": "project_goal"}
    seen: set[str] = set()
    selection = {}
    closed = {aliases.get(key, key) for key in resolved}
    for key, wording in pending.items():
        canonical = aliases.get(key, key)
        if canonical in blocked or (canonical == "scope_exclusions" and
                "primary_slot:scope_boundaries" in resolved and not any(item["id"] == canonical for item in decisions)):
            continue
        if re.search(r"\bprimary_slot:[\w-]+|\bv3_[0-9a-f]{24}\b", wording):
            wording = "Confirm the remaining project decision"
        if key == "primary_slot:audience_and_goal":
            aspects = {
                "target_audience": "Who should the website serve?",
                "project_goal": "What business outcome should the website help achieve?",
                "primary_action": "What should visitors be able to do on the website?",
            }
            remaining = {rule: prompt for rule, prompt in aspects.items() if rule not in closed}
            if not remaining:
                continue
            if len(remaining) == 1:
                canonical, wording = next(iter(remaining.items()))
        if canonical == "cart_behavior" and any(
            "shopping cart" in fact["text"].casefold() for fact in facts.values()
        ):
            wording = "Whether customers can combine multiple items in one cart"
        normalized = normalized_question(wording)
        if canonical not in closed and canonical not in selection and normalized not in seen:
            selection[canonical] = wording
            seen.add(normalized)
    return selection


def current_atomic_statements(session: Session, project_id: UUID) -> list[str]:
    rows = session.execute(select(RequirementRecord.text, RequirementRecord.decision_coverage).where(
        RequirementRecord.project_id == project_id, RequirementRecord.status == "confirmed",
    ))
    return [text for text, metadata in rows if (metadata or {}).get("atomic_answer")
            and not (metadata or {}).get("superseded")]


def current_brief_contents(session: Session, project_id: UUID, *, projection: ProjectContext | None = None,
                           context: ProjectBriefContext | None = None,
                           clean_handoff: bool = False) -> tuple[str, bool]:
    """Reconstruct the exact generated brief from authoritative current records."""
    data = projection or load_project_context(session, project_id)
    project = data.project
    if context is None:
        confirmed_features(session, project_id, projection=data)
    source_row = next((row for row in data.sources if row.kind == "original"), None)
    if source_row is None:
        raise ConflictError("Project has no source request")
    requirement_rows, decision_rows = data.requirements, data.decisions
    evidence_rows = sorted((span for spans in data.evidence.values() for span in spans),
                           key=lambda span: (span.start_offset, span.end_offset, span.id))
    evidence_by_requirement: dict[UUID, list[EvidenceSpan]] = {}
    for row in evidence_rows:
        evidence_by_requirement.setdefault(row.requirement_id, []).append(EvidenceSpan(
            source_id=row.source_id,
            answer_id=row.answer_id,
            start=row.start_offset,
            end=row.end_offset,
            quote=row.quote,
            requirement_version=row.requirement_version,
        ))
    requirements = [
        Requirement.model_validate({**row.__dict__, "evidence": evidence_by_requirement.get(row.id, [])})
        for row in requirement_rows if not (row.decision_coverage or {}).get("superseded")
    ]
    decisions = [Decision.model_validate(row) for row in decision_rows]
    coverage = catalog_coverage(session, project_id, projection=data)
    canonical_pending = None
    if clean_handoff or project.primary_dialogue is not None:
        projected = context or project_brief_context(session, project_id, projection=data, coverage=coverage)
        canonical_pending = list(projected.pending.values())
    resolved_gaps = set(coverage.resolved_gap_ids)
    requirements = [item for item in requirements if item.id not in resolved_gaps]
    unasked = unasked_primary_gaps(session, project_id) if canonical_pending is None else []
    if canonical_pending is None:
        primary_prompts = {normalized_question(prompt) for prompt in unasked}
        unasked += [prompt for prompt in outstanding_secondary(session, project)
                    if normalized_question(prompt) not in primary_prompts]
    first_snapshot = session.scalar(select(BriefVersionRecord).where(
        BriefVersionRecord.project_id == project_id).order_by(BriefVersionRecord.version).limit(1))
    prepared_date = (first_snapshot.created_at if first_snapshot else datetime.now(timezone.utc)).date().isoformat()
    topics = {row.id: [key for key, value in (row.decision_coverage or {}).get("links", {}).items()
                      if value == "resolved"] for row in requirement_rows
              if (row.decision_coverage or {}).get("requirement_version") == row.version}
    content, has_pending = assemble_initial_brief(
        source=Source.model_validate(source_row),
        requirements=requirements,
        decisions=decisions,
        objective=project.draft_objective,
        domain=project.draft_domain,
        unasked_decisions=unasked,
        requirement_topics=topics,
        atomic_requirements={row.id for row in requirement_rows if
                             (row.decision_coverage or {}).get("atomic_answer")},
        resolved_decisions=set(coverage.resolved),
        prepared_date=prepared_date,
        canonical_pending=canonical_pending,
        clean_handoff=clean_handoff,
    )
    incomplete = (
        not any(item.status.value == "confirmed" for item in requirements)
        or any(item.status.value != "confirmed" for item in requirements)
        or any(item.state.value != "answered" and item.rule_id not in coverage.resolved for item in decisions)
        or bool(unasked)
        or has_pending
        or any("To be confirmed" in line and not line.startswith("Items marked")
               for line in content.splitlines())
    )
    return content, incomplete


def create_initial_brief_snapshot(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    synthesized: str | None = None,
    checked_document: tuple[str, bool] | None = None,
) -> BriefVersionRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    from briefready.workflow_execution import assert_stage_lease

    assert_stage_lease(session, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before rendering")
    if checked_document is not None:
        content, incomplete = checked_document
    else:
        content, incomplete = current_brief_contents(session, project_id)
        if synthesized and document_matches(synthesized, content):
            content = synthesized

    next_version = session.scalar(
        select(func.coalesce(func.max(BriefVersionRecord.version), 0) + 1).where(BriefVersionRecord.project_id == project_id)
    )
    snapshot = BriefVersionRecord(
        project_id=project_id,
        version=int(next_version or 1),
        source_project_version=expected_project_version,
        content_markdown=content,
        incomplete=incomplete,
        origin="generated",
        review_status="unreviewed",
    )
    session.add(snapshot)
    project.version += 1
    project.status = "initial_brief"
    session.flush()
    return snapshot


def save_manual_brief_snapshot(
    session: Session,
    project_id: UUID,
    content_markdown: str,
    *,
    expected_project_version: int,
) -> BriefVersionRecord:
    """Append a draft edit; its content is not automatically approved scope."""
    if not content_markdown.strip():
        raise ValueError("Brief content cannot be empty")
    if len(content_markdown) > 100000:
        raise ValueError("Brief content is too long")
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before editing")
    latest = session.scalar(
        select(BriefVersionRecord)
        .where(BriefVersionRecord.project_id == project_id)
        .order_by(BriefVersionRecord.version.desc())
        .limit(1)
    )
    if latest is None:
        raise ConflictError("Generate an initial brief before editing")
    snapshot = BriefVersionRecord(
        project_id=project_id,
        version=latest.version + 1,
        source_project_version=expected_project_version,
        content_markdown=content_markdown,
        incomplete=True,
        origin="owner_edit",
        review_status="unreviewed",
    )
    session.add(snapshot)
    project.version += 1
    project.status = "review"
    session.flush()
    return snapshot


def review_generated_brief(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    allow_incomplete: bool,
) -> BriefVersionRecord:
    """Append an explicitly reviewed draft; do not call it a final audit."""
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before review")
    latest = session.scalar(
        select(BriefVersionRecord)
        .where(BriefVersionRecord.project_id == project_id)
        .order_by(BriefVersionRecord.version.desc())
        .limit(1)
    )
    if latest is None or latest.origin != "generated":
        raise ConflictError("Generate a brief from reviewed requirements before approval")
    if latest.source_project_version != project.version - 1:
        raise ConflictError("Brief is stale; regenerate it before review")
    if brief_validation_status(session, latest) == "stale":
        raise ConflictError("Brief is stale; regenerate it before review")
    if latest.incomplete and not allow_incomplete:
        raise ConflictError("Acknowledge unresolved items to review this incomplete draft")
    snapshot = BriefVersionRecord(
        project_id=project_id,
        version=latest.version + 1,
        source_project_version=latest.source_project_version,
        content_markdown=latest.content_markdown,
        incomplete=latest.incomplete,
        origin="generated",
        review_status="reviewed_draft",
    )
    session.add(snapshot)
    project.version += 1
    project.status = "reviewed_draft"
    session.flush()
    carry_audit(session, latest, snapshot, project.version)
    return snapshot


def finalize_reviewed_draft(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    allow_incomplete: bool,
    acknowledge_unknown_quality: bool,
    require_validated: bool = False,
) -> BriefVersionRecord:
    """Append a final draft snapshot without implying resolved scope or feasibility."""
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before finalizing")
    latest = session.scalar(
        select(BriefVersionRecord)
        .where(BriefVersionRecord.project_id == project_id)
        .order_by(BriefVersionRecord.version.desc())
        .limit(1)
    )
    if latest is None or latest.review_status != "reviewed_draft" or latest.origin != "generated":
        raise ConflictError("Review the current generated brief before finalizing")
    if project.living_revision is not None and latest.source_project_version < project.living_revision:
        raise ConflictError("Brief is stale; regenerate and review it")
    if intelligence_upgrade_enabled() or require_validated or bound_audit(session, latest) is not None:
        if brief_validation_status(session, latest) != "validated":
            raise ConflictError("A current independently validated brief is required")
    else:
        expected_content, expected_incomplete = current_brief_contents(session, project_id)
        if not document_matches(latest.content_markdown, expected_content) or latest.incomplete != expected_incomplete:
            raise ConflictError("Brief is stale; regenerate and review it")
        issues = document_fact_issues(latest.content_markdown, current_atomic_statements(session, project_id),
                                     set(catalog_coverage(session, project_id).resolved))
        if issues:
            raise ConflictError(issues[0])
    run = bound_audit(session, latest) or session.scalar(select(QualityRunRecord).where(
        QualityRunRecord.project_id == project_id,
        QualityRunRecord.project_version == project.version,
    ))
    if run is None or run.result_json.get("document_audit_status") != "passed":
        raise ConflictError("Run the current quality audit before finalizing")
    report = run.result_json
    if not report.get("finalization_allowed"):
        raise ConflictError("Quality report does not permit draft finalization")
    unresolved = bool(report.get("summary", {}).get("blockers")) or latest.incomplete
    if unresolved and not allow_incomplete:
        raise ConflictError("Acknowledge unresolved items before finalizing this incomplete draft")
    if (
        report.get("semantic_review_status") != "complete"
        or report.get("summary", {}).get("unknown_count", 0) > 0
    ) and not acknowledge_unknown_quality:
        raise ConflictError("Acknowledge unknown quality results before finalizing")
    snapshot = BriefVersionRecord(
        project_id=project_id,
        version=latest.version + 1,
        source_project_version=latest.source_project_version,
        content_markdown=latest.content_markdown,
        incomplete=unresolved,
        origin="generated",
        review_status="finalized_draft",
    )
    session.add(snapshot)
    project.version += 1
    project.status = "finalized_draft"
    session.flush()
    carry_audit(session, latest, snapshot, project.version)
    return snapshot

