"""Lightweight, continuous incremental quality checks and doubt routing."""

from collections import defaultdict
from hashlib import sha256
from time import perf_counter
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.brief_synthesis import _future_phase, _semantically_equivalent, fact_intent
from briefready.capabilities import derive_capabilities, has_branch_evidence
from briefready.decision_coverage import Coverage, catalog_coverage, refresh_recorded_decisions
from briefready.dependency_graph import load_dependency_graph
from briefready.models import DecisionRecord, ProjectRecord, QuestionRecord, RequirementRecord, WorkflowDoubtRecord
from briefready.planner import load_domain_rules
from briefready.primary_selection import business_context_profile
from briefready.primary_state import reconciled_slots
from briefready.project_context import ProjectContext, load_project_context
from briefready.secondary import SecondaryPolicy
from briefready.workflow_doubts import shown_review_decisions
from briefready.workflow_metrics import logger

QualityKind = Literal[
    "answered_unresolved",
    "missing_evidence",
    "applicable_unanswered",
    "contradiction",
    "duplicate_requirement",
    "duplicate_question",
    "unsupported_capability",
    "missing_workflow_dependency",
    "misclassified_conditional",
]
QualityDisposition = Literal[
    "resolve_from_evidence",
    "ask_client",
    "recommend_default",
    "resolve_contradiction",
    "not_applicable",
    "defer_non_critical",
]
_DEFAULT_RECOMMENDATIONS = frozenset({"site_pages", "responsive_acceptance"})


class IncrementalQualityFinding(BaseModel):
    id: str
    kind: QualityKind
    severity: Literal["critical", "material", "minor"] = "material"
    disposition: QualityDisposition
    decision_id: str | None = None
    requirement_ids: list[str] = Field(default_factory=list)
    question_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    prompt: str | None = None
    description: str
    priority: float = 0.0


class IncrementalQualityReport(BaseModel):
    checkpoint: str
    revision: int
    elapsed_ms: float
    findings: list[IncrementalQualityFinding] = Field(default_factory=list)
    auto_resolved: int = 0
    doubts_queued: int = 0
    doubts_retired: int = 0
    recommended: int = 0
    deferred: int = 0
    failed_checks: list[str] = Field(default_factory=list)


def _fast_primary_dialogue_check(
    session: Session, project: ProjectRecord, *, checkpoint: str, start: float, persist_doubts: bool,
) -> IncrementalQualityReport:
    """Sub-millisecond check over primary_dialogue without full graph or context reconstruction."""
    state = project.primary_dialogue or {}
    slots = reconciled_slots(state)
    caps = state.get("capabilities") or {}
    profile = business_context_profile(state)
    findings: list[IncrementalQualityFinding] = []
    auto_resolved = 0

    for slot_id, slot_data in slots.items():
        if slot_data.get("status") == "conflicting":
            findings.append(IncrementalQualityFinding(
                id=f"contradiction:{slot_id}",
                kind="contradiction",
                severity="critical",
                disposition="resolve_contradiction",
                decision_id=f"primary_slot:{slot_id}",
                description=f"Conflicting client statements exist for {slot_id}.",
                priority=0.95,
            ))

    if profile["mode"] == "service" and caps.get("fulfilment", {}).get("status") == "active":
        findings.append(IncrementalQualityFinding(
            id="unsupported_capability:fulfilment",
            kind="unsupported_capability",
            severity="material",
            disposition="not_applicable",
            description="Physical order fulfilment is active without supporting product delivery evidence.",
            priority=0.5,
        ))

    # Check open primary questions targeting already-filled reconciled slots.
    open_qs = list(session.scalars(select(QuestionRecord).where(
        QuestionRecord.project_id == project.id, QuestionRecord.state == "open",
    )))
    for q in open_qs:
        targets = (q.planning_metadata or {}).get("targets", [])
        if targets and all(slots.get(t, {}).get("status") in {"filled", "excluded"} for t in targets):
            findings.append(IncrementalQualityFinding(
                id=f"duplicate_question:{q.id}",
                kind="duplicate_question",
                severity="minor",
                disposition="resolve_from_evidence",
                question_id=str(q.id),
                description="An open primary question targets slots already resolved by accepted evidence.",
            ))
            auto_resolved += 1

    elapsed_ms = round((perf_counter() - start) * 1000, 3)
    report = IncrementalQualityReport(
        checkpoint=checkpoint, revision=project.version, elapsed_ms=elapsed_ms,
        findings=findings, auto_resolved=auto_resolved,
    )
    if persist_doubts and project.primary_dialogue is not None:
        _save_checkpoint_summary(project, report)
    return report


def _save_checkpoint_summary(project: ProjectRecord, report: IncrementalQualityReport) -> None:
    if project.primary_dialogue is None:
        return
    history = list((project.primary_dialogue.get("quality_checkpoints") or [])[-11:])
    history.append({
        "checkpoint": report.checkpoint,
        "revision": report.revision,
        "elapsed_ms": report.elapsed_ms,
        "finding_count": len(report.findings),
        "failed_checks": report.failed_checks,
        "auto_resolved": report.auto_resolved,
        "doubts_queued": report.doubts_queued,
        "doubts_retired": report.doubts_retired,
    })
    project.primary_dialogue = {
        **project.primary_dialogue,
        "quality_checkpoints": history,
        "latest_quality": report.model_dump(mode="json"),
    }


def run_incremental_quality(
    session: Session,
    project_id: UUID,
    *,
    checkpoint: str,
    projection: ProjectContext | None = None,
    coverage: Coverage | None = None,
    persist_doubts: bool = True,
) -> IncrementalQualityReport:
    """Evaluate affected requirements, decisions, and doubts deterministically."""
    start = perf_counter()
    project = session.get(ProjectRecord, project_id)
    if project is None:
        return IncrementalQualityReport(checkpoint=checkpoint, revision=0, elapsed_ms=0.0)

    # Fast primary-only path avoids graph/context reconstruction between primary questions.
    if checkpoint == "after_primary_answer" and project.primary_dialogue is not None and not (
        project.primary_dialogue.get("compilation")
    ):
        has_reqs = session.scalar(select(RequirementRecord.id).where(RequirementRecord.project_id == project_id).limit(1))
        if has_reqs is None:
            return _fast_primary_dialogue_check(
                session, project, checkpoint=checkpoint, start=start, persist_doubts=persist_doubts,
            )

    data = projection or load_project_context(session, project_id)
    coverage = coverage or catalog_coverage(session, project_id, projection=data)
    rules = {rule.id: rule for rule in load_domain_rules().decisions}
    graph_def = load_dependency_graph()
    graph_nodes = {node.id: node for node in graph_def.nodes if node.kind == "decision"}

    resolved = set(coverage.resolved)
    uncertain = set(coverage.uncertain)
    resolved_gaps = set(coverage.resolved_gap_ids)
    active_reqs = [
        row for row in data.requirements
        if row.id not in resolved_gaps and not (row.decision_coverage or {}).get("superseded")
    ]
    confirmed_reqs = [row for row in active_reqs if row.status == "confirmed"]
    caps = derive_capabilities(confirmed_reqs)
    for row in confirmed_reqs:
        caps.update((row.decision_coverage or {}).get("reviewed_capabilities", []))
    excluded_caps = {key.removeprefix("exclude:") for key in caps if key.startswith("exclude:")}
    active_caps = {key for key in caps if not key.startswith("exclude:") and key not in excluded_caps}

    findings: list[IncrementalQualityFinding] = []
    auto_resolved = 0
    recommended = 0
    deferred = 0

    # Evidence lookup for valid confirmed requirements.
    valid_evidence_by_req: dict[UUID, list[str]] = {}
    all_valid_evidence: set[str] = set()
    for row in confirmed_reqs:
        spans = data.evidence.get((row.id, row.version), [])
        valid = bool(spans)
        ids: list[str] = []
        for span in spans:
            origin = data.origin(span)
            if (origin is None or origin.project_id != project_id or span.start_offset < 0
                    or span.end_offset <= span.start_offset
                    or origin.raw_text[span.start_offset:span.end_offset] != span.quote):
                valid = False
            else:
                ids.append(str(span.id))
                all_valid_evidence.add(str(span.id))
        if not valid:
            findings.append(IncrementalQualityFinding(
                id=f"missing_evidence:{row.id}",
                kind="missing_evidence",
                severity="critical",
                disposition="resolve_contradiction",
                requirement_ids=[str(row.id)],
                description=f"Confirmed requirement lacks valid source evidence: {row.text[:120]}",
                priority=0.95,
            ))
        else:
            valid_evidence_by_req[row.id] = ids

    # Witness check for inspection_fee if active.
    if "inspection_fee" in active_caps:
        quotes = [span.quote for row in confirmed_reqs for span in data.evidence.get((row.id, row.version), [])]
        if not has_branch_evidence("inspection_fee", quotes, graph_def):
            findings.append(IncrementalQualityFinding(
                id="unsupported_capability:inspection_fee",
                kind="unsupported_capability",
                severity="material",
                disposition="not_applicable",
                description="Inspection fee capability lacks direct witness evidence.",
                priority=0.5,
            ))

    # Contradiction check: exclusion + active capability or conflicting fact_key values.
    if "online_ordering" in excluded_caps and active_caps & {"checkout", "online_ordering"}:
        findings.append(IncrementalQualityFinding(
            id="contradiction:ordering_exclusion",
            kind="contradiction",
            severity="critical",
            disposition="resolve_contradiction",
            decision_id="ordering_method",
            description="Online ordering is both excluded and marked active in confirmed scope.",
            priority=0.98,
        ))
    by_fact_key: dict[str, list[RequirementRecord]] = defaultdict(list)
    for row in active_reqs:
        fk = (row.decision_coverage or {}).get("fact_key")
        if fk:
            by_fact_key[fk].append(row)
    for fk, group in by_fact_key.items():
        if len({r.text.casefold().strip() for r in group if r.status == "confirmed"}) > 1 and any(
            r.status == "unclear" for r in group
        ):
            findings.append(IncrementalQualityFinding(
                id=f"contradiction:{fk}",
                kind="contradiction",
                severity="critical",
                disposition="resolve_contradiction",
                requirement_ids=[str(r.id) for r in group],
                description=f"Conflicting statements exist for {fk}.",
                priority=0.92,
            ))

    # Incorrect conditional requirement classifications (e.g. future phase tagged conditional preference).
    for row in confirmed_reqs:
        meta = row.decision_coverage or {}
        if meta.get("conditional") and meta.get("kind") == "preference" and _future_phase(meta, row.text):
            findings.append(IncrementalQualityFinding(
                id=f"misclassified_conditional:{row.id}",
                kind="misclassified_conditional",
                severity="minor",
                disposition="resolve_from_evidence",
                requirement_ids=[str(row.id)],
                description=f"Later-phase item was marked conditional preference: {row.text[:100]}",
            ))
            auto_resolved += 1

    # Duplicate confirmed requirements (flagged for consolidation without dropping canonical rows).
    failed_checks = []
    try:
        seen_confirmed: list[RequirementRecord] = []
        for row in confirmed_reqs:
            dup = next((
                prev for prev in seen_confirmed
                if fact_intent({"metadata": prev.decision_coverage or {}, "text": prev.text})
                == fact_intent({"metadata": row.decision_coverage or {}, "text": row.text})
                and _semantically_equivalent(prev.text, row.text)
            ), None)
            if dup is not None:
                findings.append(IncrementalQualityFinding(
                    id=f"duplicate_requirement:{row.id}",
                    kind="duplicate_requirement",
                    severity="minor",
                    disposition="resolve_from_evidence",
                    requirement_ids=[str(dup.id), str(row.id)],
                    description=f"Semantically equivalent requirements flagged for consolidation: {row.text[:100]}",
                ))
                auto_resolved += 1
            else:
                seen_confirmed.append(row)
    except Exception as exc:
        failed_checks.append("semantic_duplicate_detection")
        logger.info("incremental_quality_check_failed project_id=%s revision=%s check=%s category=%s",
                    project_id, project.version, failed_checks[0], type(exc).__name__)

    # Answered-but-unresolved decisions and duplicate/already-answered questions.
    answered_decisions = {row.rule_id: row for row in data.decisions if row.rule_id}
    reconciled_to_refresh: set[str] = set()
    for rule_id, dec in answered_decisions.items():
        if dec.state == "answered" and rule_id not in resolved and rule_id not in excluded_caps:
            # Check if existing confirmed facts match via rule_id link or graph pattern.
            matched_ev = [
                ev_id for row in confirmed_reqs
                if rule_id in (row.decision_coverage or {}).get("links", {})
                for ev_id in valid_evidence_by_req.get(row.id, [])
            ]
            if rule_id in uncertain:
                findings.append(IncrementalQualityFinding(
                    id=f"answered_unresolved:{rule_id}",
                    kind="answered_unresolved",
                    severity="material",
                    disposition="ask_client",
                    decision_id=rule_id,
                    evidence_ids=matched_ev,
                    prompt=(rules[rule_id].prompt if rule_id in rules else graph_nodes[rule_id].question if rule_id in graph_nodes else dec.topic),
                    description=f"Decision {rule_id} was answered but still has uncertain or partial coverage.",
                    priority=0.80,
                ))
            elif matched_ev:
                reconciled_to_refresh.add(rule_id)
                findings.append(IncrementalQualityFinding(
                    id=f"answered_unresolved:{rule_id}",
                    kind="answered_unresolved",
                    severity="minor",
                    disposition="resolve_from_evidence",
                    decision_id=rule_id,
                    evidence_ids=matched_ev,
                    description=f"Decision {rule_id} can be resolved from current confirmed evidence.",
                ))
                auto_resolved += 1

    # Duplicate or already-answered open questions.
    for q in data.questions:
        if q.state != "open":
            continue
        dec = data.decisions_by_id.get(q.decision_id)
        if dec and dec.rule_id and dec.rule_id in resolved:
            findings.append(IncrementalQualityFinding(
                id=f"duplicate_question:{q.id}",
                kind="duplicate_question",
                severity="minor",
                disposition="resolve_from_evidence",
                decision_id=dec.rule_id,
                question_id=str(q.id),
                description=f"Open question {dec.rule_id} is already covered by confirmed evidence.",
            ))
            auto_resolved += 1

    # Missing mandatory workflow dependencies & applicable unanswered decisions.
    handled = resolved | {row.rule_id for row in data.decisions if row.rule_id and row.state in {"answered", "deferred"}}
    handled.update(shown_review_decisions(project))
    budget_exhausted = project.secondary_stopped or (
        project.secondary_rounds_used >= SecondaryPolicy().max_rounds
        or project.secondary_questions_asked >= SecondaryPolicy().max_questions
    )
    fallback_ev = next(iter(valid_evidence_by_req.values()), [])
    for rule_id, rule in rules.items():
        if rule.profile or rule.owner not in {"client", "joint"} or rule_id in handled:
            continue
        if not set(rule.requires_all) <= active_caps:
            continue
        if rule.requires_any and not set(rule.requires_any) & active_caps:
            continue
        if set(rule.excludes_any) & (active_caps | excluded_caps):
            continue
        if not set(rule.after_answered) <= resolved:
            continue
        if rule_id in _DEFAULT_RECOMMENDATIONS:
            findings.append(IncrementalQualityFinding(
                id=f"applicable_unanswered:{rule_id}",
                kind="applicable_unanswered",
                severity="minor",
                disposition="recommend_default",
                decision_id=rule_id,
                prompt=rule.prompt,
                description=f"Default recommendation available for {rule_id}.",
                priority=rule.impact,
            ))
            recommended += 1
        elif rule.critical:
            findings.append(IncrementalQualityFinding(
                id=f"missing_workflow_dependency:{rule_id}",
                kind="missing_workflow_dependency",
                severity="critical",
                disposition="ask_client" if fallback_ev else "defer_non_critical",
                decision_id=rule_id,
                evidence_ids=fallback_ev,
                prompt=rule.prompt,
                description=f"Mandatory workflow decision {rule_id} remains unresolved.",
                priority=0.90,
            ))
            if not fallback_ev:
                deferred += 1
        elif rule.impact >= 0.65 and not budget_exhausted and fallback_ev:
            findings.append(IncrementalQualityFinding(
                id=f"applicable_unanswered:{rule_id}",
                kind="applicable_unanswered",
                severity="material",
                disposition="ask_client",
                decision_id=rule_id,
                evidence_ids=fallback_ev,
                prompt=rule.prompt,
                description=f"Applicable decision {rule_id} remains unresolved.",
                priority=rule.impact,
            ))
        else:
            findings.append(IncrementalQualityFinding(
                id=f"applicable_unanswered:{rule_id}",
                kind="applicable_unanswered",
                severity="minor",
                disposition="defer_non_critical",
                decision_id=rule_id,
                description=f"Non-critical decision {rule_id} deferred.",
                priority=rule.impact,
            ))
            deferred += 1

    # Sync actionable quality findings with WorkflowDoubtRecord without duplicating existing doubts/decisions.
    doubts_queued = 0
    doubts_retired = 0
    if persist_doubts:
        if reconciled_to_refresh:
            refresh_recorded_decisions(session, project_id, reconciled_to_refresh)
        existing_doubts = {
            row.decision_id: row
            for row in session.scalars(select(WorkflowDoubtRecord).where(WorkflowDoubtRecord.project_id == project_id))
        }
        # Retire pending doubts whose decision is now resolved or marked not_applicable.
        retired_ids = {f.decision_id for f in findings if f.decision_id and f.disposition in {"resolve_from_evidence", "not_applicable"}}
        for dec_id, doubt in existing_doubts.items():
            if doubt.state == "pending" and (dec_id in resolved or dec_id in retired_ids):
                doubt.state = "resolved" if dec_id in resolved else "stale"
                doubts_retired += 1

        # Queue high-value actionable doubts (contradictions, answered_unresolved, and critical post-primary dependencies)
        # without flooding WorkflowDoubtRecord with ordinary catalog rules better handled by simulation/ranking.
        pre_simulation_only = checkpoint in {"after_intake_extraction", "after_primary_answer"}
        queued_quality_cap = 3
        if not project.secondary_stopped and project.living_revision is None:
            open_decision_ids = {
                row.rule_id for row in data.decisions if row.rule_id and row.state in {"open", "deferred"}
            }
            for finding in sorted(findings, key=lambda item: (item.severity != "critical", -item.priority, item.id)):
                if finding.disposition not in {"ask_client", "resolve_contradiction"} or not finding.decision_id:
                    continue
                if pre_simulation_only and finding.kind not in {"contradiction", "answered_unresolved"}:
                    continue
                if finding.kind == "applicable_unanswered":
                    continue
                if doubts_queued >= queued_quality_cap:
                    break
                if finding.decision_id in resolved or finding.decision_id in open_decision_ids or finding.decision_id in shown_review_decisions(project):
                    continue
                if not finding.evidence_ids or not set(finding.evidence_ids) <= all_valid_evidence:
                    continue
                if finding.decision_id in existing_doubts:
                    existing_row = existing_doubts[finding.decision_id]
                    if existing_row.state in {"pending", "claimed", "resolved", "deferred"}:
                        continue
                    existing_row.state = "pending"
                    existing_row.source_revision = project.version
                    existing_row.evidence_ids = sorted(set(finding.evidence_ids))
                    existing_row.dependency_fingerprint = sha256(
                        f"{checkpoint}:{finding.decision_id}:{sorted(finding.evidence_ids)}".encode()
                    ).hexdigest()
                    existing_row.context = {
                        "origin": "incremental_quality",
                        "checkpoint": checkpoint,
                        "kind": finding.kind,
                        "disposition": finding.disposition,
                        "priority": finding.priority,
                        "prompt": finding.prompt or finding.description,
                    }
                    doubts_queued += 1
                else:
                    session.add(WorkflowDoubtRecord(
                        project_id=project_id,
                        decision_id=finding.decision_id,
                        simulation_id=None,
                        source_revision=project.version,
                        scenario_trace_id=None,
                        dependency_fingerprint=sha256(
                            f"{checkpoint}:{finding.decision_id}:{sorted(finding.evidence_ids)}".encode()
                        ).hexdigest(),
                        evidence_ids=sorted(set(finding.evidence_ids)),
                        state="pending",
                        context={
                            "origin": "incremental_quality",
                            "checkpoint": checkpoint,
                            "kind": finding.kind,
                            "disposition": finding.disposition,
                            "priority": finding.priority,
                            "prompt": finding.prompt or finding.description,
                        },
                    ))
                    existing_doubts[finding.decision_id] = None  # prevent duplicate insert in same batch
                    doubts_queued += 1

    elapsed_ms = round((perf_counter() - start) * 1000, 3)
    report = IncrementalQualityReport(
        checkpoint=checkpoint,
        revision=project.version,
        elapsed_ms=elapsed_ms,
        findings=findings,
        auto_resolved=auto_resolved,
        doubts_queued=doubts_queued,
        doubts_retired=doubts_retired,
        recommended=recommended,
        deferred=deferred,
        failed_checks=failed_checks,
    )
    if persist_doubts and project.primary_dialogue is not None:
        _save_checkpoint_summary(project, report)
    logger.info(
        "incremental_quality project_id=%s checkpoint=%s revision=%d elapsed_ms=%.3f findings=%d auto_resolved=%d doubts_queued=%d doubts_retired=%d",
        project_id, checkpoint, project.version, elapsed_ms, len(findings), auto_resolved, doubts_queued, doubts_retired,
    )
    return report
