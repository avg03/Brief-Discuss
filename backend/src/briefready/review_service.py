"""Run review work outside database transactions and commit versioned snapshots."""

from uuid import UUID
from hashlib import sha256
from time import monotonic

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine

from briefready.db import session_scope
from briefready.brief_store import bound_audit, brief_validation_status, create_initial_brief_snapshot
from briefready.brief_store import current_brief_contents, project_brief_context, publication_blockers
from briefready.config import intelligence_upgrade_enabled
from briefready.brief_synthesis import (
    VALIDATION_CONFIG_VERSION, DocumentVerdict, StructuredBrief, check_document, fallback_document,
    propose_document, render_document, verify_document,
)
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.capability_classifier import DecisionsClassifier
from briefready.freelancer_v3 import ENGINE_VERSION, SimulationContext, refresh_known_findings, simulate_v3
from briefready.dependency_graph import graph_fingerprint
from briefready.models import BriefVersionRecord, ProjectRecord, QualityRunRecord, RequirementRecord, SimulationRunRecord
from briefready.quality_store import build_quality_report, save_quality_report, semantic_inputs
from briefready.extraction_store import apply_review_repairs
from briefready.workflow_metrics import measure_stage, logger
from briefready.repository import ConflictError, get_project
from briefready.scope_events import record_scope_change
from briefready.scope_dependencies import workflow_identities
from briefready.project_context import load_project_context
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.semantic_validation import request_semantic_review
from briefready.simulation_store import (
    confirmed_features, discovery_route, existing_simulation, graph_decisions, prior_decision_ids, save_simulation,
    scope_fingerprint, simulation_context,
)
from briefready.secondary import SecondaryPolicy
from briefready.simulation import ConfirmedFeature, SimulationResult
from briefready.workflow_clauses import inventory_clauses
from briefready.workflow_compilation import WorkflowCompilation, compile_changed_workflows, symbolic_workflow_enabled
from briefready.workflow_discovery import discover_novel_workflows, novel_workflow_enabled, rank_workflow_findings, workflow_risk_weights
from briefready.workflow_scenarios import ExplorationLimits, explore_workflows
from briefready.workflow_solver import SolverExecution, verify_constraints
from briefready.workflow_templates import load_workflow_templates
from briefready.workflow_execution import assert_stage_lease


def generate_project_brief(engine: Engine, project_id: UUID, version: int) -> BriefVersionRecord:
    with session_scope(engine) as session:
        data = load_project_context(session, project_id)
        project = data.project
        if project.version != version:
            raise ConflictError("Project version changed; refresh before rendering")
        compilation = (project.primary_dialogue or {}).get("compilation")
        if project.primary_dialogue is not None and compilation is None:
            raise ConflictError("Complete conversation review before preparing the brief")
        if project.primary_dialogue is not None:
            from briefready.workflow_status import workflow_status

            action = workflow_status(session, project_id, projection=data).next_action
            if action in {"run_simulation", "plan_secondary", "answer_secondary"}:
                raise ConflictError("Complete freelancer review before preparing the brief")
        context = project_brief_context(session, project_id, projection=data)
        from briefready.incremental_quality import run_incremental_quality

        run_incremental_quality(
            session, project_id, checkpoint="before_brief_synthesis",
            projection=data, persist_doubts=False,
        )
        initial_fingerprint = context.fingerprint
        prior_runs = session.scalars(select(QualityRunRecord).where(QualityRunRecord.project_id == project_id))
        correction_used = any(
            info.get("correction") in {"passed", "failed"} and
            initial_fingerprint in {info.get("input_fingerprint"), info.get("context_fingerprint")}
            for run in prior_runs if (info := run.result_json.get("reliability"))
        )
    diagnostics = {"synthesis": "skipped", "fallback_reason": None, "correction": "not_needed"}
    failures: list[str] = []
    synthesis_provider = _post_primary_provider("synthesis")
    verifier_provider = _post_primary_provider("verification")
    if synthesis_provider is None:
        diagnostics["fallback_reason"] = "provider_unavailable"

    candidate = None
    verdict = DocumentVerdict(status="partial")
    verified_markdown = None
    initial_issues = []
    validation_attempts = []
    for attempt in range(1 if correction_used else 2):
        if attempt:
            diagnostics["correction"] = "attempted"
        candidate = None
        attempt_info = {"attempt": attempt + 1, "deterministic_issues": []}
        validation_attempts.append(attempt_info)
        if synthesis_provider and context.facts:
            try:
                with measure_stage("synthesize_document", project_id):
                    diagnostics["synthesis"] = "attempted"
                    proposed = propose_document(context, synthesis_provider, issues=failures)
                with measure_stage("validate_document", project_id):
                    failures = check_document(proposed, context)
                attempt_info["deterministic_issues"] = failures
                attempt_info["candidate_digest"] = sha256(proposed.model_dump_json().encode()).hexdigest()
                if failures:
                    diagnostics["synthesis"] = "invalid"
                    diagnostics["fallback_reason"] = "deterministic_validation"
                else:
                    candidate = proposed
                    diagnostics["synthesis"] = "succeeded"
            except (ValueError, ModelOutputError, ModelUnavailableError) as exc:
                diagnostics["synthesis"] = "failed"
                diagnostics["fallback_reason"] = type(exc).__name__
                attempt_info["synthesis_error"] = type(exc).__name__
        if candidate is None and context.facts:
            try:
                candidate = fallback_document(context)
                failures = check_document(candidate, context)
                if failures:
                    candidate = None
            except ValueError:
                failures = ["The deterministic document exceeds supported structural limits"]
        if candidate is None or verifier_provider is None:
            break
        verified_markdown = render_document(candidate)
        attempt_info["reviewed_content_digest"] = sha256(verified_markdown.encode()).hexdigest()
        for verification_attempt in range(2 if attempt == 0 else 1):
            try:
                with measure_stage("verify_document", project_id):
                    verdict = verify_document(candidate, context, verifier_provider, canonical_markdown=verified_markdown,
                                              output_retry=verification_attempt > 0)
                attempt_info["verification_outcome"] = f"semantic_{verdict.status}"
                break
            except (ValueError, ModelOutputError, ModelUnavailableError) as exc:
                attempt_info.setdefault("verification_errors", []).append(type(exc).__name__)
                if isinstance(exc, ModelOutputError):
                    failure = {"category": "output_contract", "reason": exc.code, "detail": exc.detail}
                elif isinstance(exc, ModelUnavailableError):
                    failure = {"category": "provider_failure",
                               "reason": "read_timeout" if exc.code == "ReadTimeout" else "provider_unavailable"}
                else:
                    failure = {"category": "local_validation", "reason": "invalid_verification_input"}
                attempt_info.setdefault("verification_failures", []).append(failure)
                if isinstance(exc, ModelUnavailableError) and exc.code == "ReadTimeout":
                    attempt_info["verification_transport_error"] = exc.code
                verdict = DocumentVerdict(status="partial")
                if not (isinstance(exc, ModelOutputError) and exc.retryable):
                    break
        failures = [issue.description for issue in verdict.issues]
        if verdict.status != "failed":
            break
        if attempt == 0:
            initial_issues = [issue.model_dump(mode="json") for issue in verdict.issues]
        if correction_used:
            diagnostics["correction"] = "budget_used"
            break
        reconcile_ids = {key for issue in verdict.issues if issue.kind == "decision" or issue.action == "reconcile_decision"
                         for key in issue.decision_ids if key in context.pending or key in context.resolved}
        if attempt == 0 and (verdict.repairs or reconcile_ids):
            previous_version = version
            with session_scope(engine) as session:
                project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
                assert_stage_lease(session, project_id)
                if project is None or project.version != version:
                    raise ConflictError("Project changed before correcting decision state")
                if verdict.repairs:
                    version = apply_review_repairs(session, project_id, version, verdict.repairs, context)
                reconciled = refresh_recorded_decisions(session, project_id, reconcile_ids)
                if reconciled:
                    record_scope_change(session, project, "decision_repair", decisions=reconciled)
                    version = project.version
            if version != previous_version and compilation and compilation["status"] == "complete":
                run_freelancer_review(engine, project_id, version, refresh_only=True)
            with session_scope(engine) as session:
                context = project_brief_context(session, project_id)
        elif attempt == 0 and not failures:
            break

    uncovered_objectives = (compilation or {}).get("uncovered_objectives", [])
    if any(not any(
        span["message_id"] == item["message_id"]
        and (span["quote"] in item["quote"] or item["quote"] in span["quote"])
        for fact in context.facts.values() if fact["metadata"].get("kind") == "objective"
        for span in fact["evidence"]
    ) for item in uncovered_objectives):
        failures.append("Accepted business objectives still lack reviewed evidence in the brief")
    if any(item.get("review_pending") for item in context.unconfirmed):
        failures.append("Some saved client statements still need evidence review before final export")
    passed = candidate is not None and verdict.status == "passed" and not failures and not (
        compilation and compilation["status"] == "failed")
    if diagnostics["correction"] == "attempted":
        diagnostics["correction"] = "passed" if passed else "failed"
    retry_verification = candidate is not None and verdict.status == "partial" and not failures and not (
        compilation and compilation["status"] == "failed")
    if not passed and not retry_verification:
        try:
            candidate = fallback_document(context) if context.facts else None
        except ValueError:
            candidate = None
        diagnostics["fallback_reason"] = diagnostics["fallback_reason"] or "verification_not_passed"
    if not passed and not failures:
        failures = ["Independent document verification did not pass"]
    with session_scope(engine) as session:
        blockers = publication_blockers(session, project_id, context)
        if candidate is None:
            markdown, incomplete = current_brief_contents(session, project_id, context=context, clean_handoff=True)
        else:
            markdown = verified_markdown if passed else render_document(candidate)
            incomplete = bool(context.pending)
        digest = sha256(markdown.encode()).hexdigest()
        snapshot = create_initial_brief_snapshot(session, project_id, expected_project_version=version,
                                                checked_document=(markdown, incomplete or bool(blockers)))
        if project_brief_context(session, project_id).fingerprint != context.fingerprint:
            raise ConflictError("Authoritative brief inputs changed before publication")
        report = build_quality_report(session, project_id,
            document_result=("passed", []) if passed else ("failed", failures),
            semantic_review_status="complete" if passed else verdict.status,
            outstanding=context.pending if compilation is not None else None).model_dump(mode="json")
        report.update(finalization_allowed=False, reliability={
                          **diagnostics, "brief_id": str(snapshot.id), "brief_version": snapshot.version, "source_revision": version,
                          "input_fingerprint": initial_fingerprint,
                          "context_fingerprint": context.fingerprint,
                          "content_digest": digest, "validated": passed, "validation_config": VALIDATION_CONFIG_VERSION,
                          "verified_content_digest": digest if passed else None,
                          "verification_retry_available": retry_verification,
                          "verification": verdict.status, "initial_issues": initial_issues,
                          "publication_blockers": blockers,
                          "attempts": validation_attempts,
                          "outstanding_decisions": context.pending,
                          "issues": [issue.model_dump(mode="json") for issue in verdict.issues],
                          "document": candidate.model_dump(mode="json") if candidate else None,
                      })
        session.add(QualityRunRecord(project_id=project_id, project_version=version + 1, result_json=report))
        logger.info("brief_reliability project_id=%s facts=%s resolved=%s synthesis=%s fallback=%s verification=%s correction=%s",
                    project_id, len(context.facts), len(context.resolved), diagnostics["synthesis"],
                    diagnostics["fallback_reason"], verdict.status, diagnostics["correction"])
        return snapshot


def retry_brief_verification(engine: Engine, project_id: UUID, version: int) -> BriefVersionRecord:
    """Verify the same saved Markdown and attach the result without regenerating it."""
    def current(session):
        project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
        if project is None or project.version != version:
            raise ConflictError("Project changed. Refresh the brief before trying again.")
        snapshot = session.scalar(select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id)
                                  .order_by(BriefVersionRecord.version.desc()).limit(1))
        audit = bound_audit(session, snapshot) if snapshot else None
        info = audit.result_json["reliability"] if audit else {}
        if snapshot is None or not info.get("verification_retry_available") or (
            brief_validation_status(session, snapshot, report=audit) != "unvalidated_draft"
        ):
            raise ConflictError("This draft is no longer available for verification retry.")
        return snapshot, audit, info

    with session_scope(engine) as session:
        snapshot, audit, info = current(session)
        context = project_brief_context(session, project_id)
        try:
            document = StructuredBrief.model_validate(info["document"])
        except (KeyError, ValidationError) as exc:
            raise ConflictError("This draft needs to be regenerated before verification.") from exc
        markdown = snapshot.content_markdown
        if render_document(document) != markdown or check_document(document, context):
            raise ConflictError("This draft needs to be regenerated before verification.")

    provider = _post_primary_provider("verification")
    if provider is None:
        raise ModelUnavailableError("Independent verification is unavailable.")
    with measure_stage("verify_saved_document", project_id):
        verdict = verify_document(document, context, provider, canonical_markdown=markdown)
    if verdict.status != "passed":
        raise ConflictError("Independent verification could not approve the draft. The saved draft is still available.")

    with session_scope(engine) as session:
        latest, row, saved_info = current(session)
        assert_stage_lease(session, project_id)
        if latest.id != snapshot.id or row.id != audit.id or latest.content_markdown != markdown:
            raise ConflictError("The saved draft changed during verification.")
        blockers = publication_blockers(session, project_id, context)
        row.result_json = {**row.result_json,
            "document_audit_status": "passed", "document_issues": [], "semantic_review_status": "complete",
            "finalization_allowed": latest.review_status == "reviewed_draft" and not blockers,
            "reliability": {**saved_info, "validated": True, "verification": "passed",
                "verified_content_digest": sha256(markdown.encode()).hexdigest(),
                "verification_retry_available": False, "publication_blockers": blockers},
        }
        return latest


def run_freelancer_review(engine: Engine, project_id: UUID, version: int, *, refresh_only: bool = False) -> SimulationRunRecord:
    timings: dict[str, int] = {}
    with measure_stage("simulation_db_read", project_id, timings=timings), session_scope(engine) as session:
        data = load_project_context(session, project_id)
        project = data.project
        if project.version != version:
            raise ConflictError("Project version changed; refresh before simulation")
        if project.primary_dialogue is not None and (project.primary_dialogue.get("compilation") or {}).get("status") != "complete":
            raise ConflictError("Complete conversation review before starting freelancer review")
        prior = existing_simulation(session, project_id, version)
        if prior is not None:
            return prior
        scope = confirmed_features(session, project_id, projection=data)
        conditional_or_future = {
            row.id for row in data.requirements
            if ((metadata := row.decision_coverage or {}).get("conditional") and metadata.get("kind") == "preference")
            or metadata.get("kind") == "future_enhancement"
            or metadata.get("phase") == "future"
            or (metadata.get("fact_key") or "").startswith(("future_", "deferred_", "future.", "later_phase.", "scope.later_phase"))
        }
        scope = [feature for feature in scope if feature.requirement_id not in conditional_or_future]
        if not scope:
            raise ConflictError("No evidenced Confirmed scope is available")
        resolved_ids, prior_ids = prior_decision_ids(session, project_id, scope)
        decisions = graph_decisions(session, project_id)
        context = simulation_context(session, project)
        input_fingerprint = scope_fingerprint(session, project_id, projection=data)
        route = discovery_route()
        classifier = DecisionsClassifier.from_env()
        policy = SecondaryPolicy()
        review_doubt_answered = any(
            item.get("answer_id") and item.get("stage") in {"run_simulation", "run_quality"}
            for item in (project.primary_dialogue or {}).get("review_doubts", [])
        )
        refresh = project.primary_dialogue is not None and (
            project.secondary_stopped or project.secondary_rounds_used >= policy.max_rounds
            or project.secondary_questions_asked >= policy.max_questions or review_doubt_answered
        )
        previous_row = None
        if (refresh or classifier is not None or symbolic_workflow_enabled()
                or intelligence_upgrade_enabled() or any(item.conversation_reviewed for item in scope)):
            previous_row = session.scalar(select(SimulationRunRecord).where(SimulationRunRecord.project_id == project_id)
                                          .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc()).limit(1))

    previous = SimulationResult.model_validate(previous_row.result_json) if previous_row is not None else None
    cached = previous.capability_classifications if previous is not None else ()
    prior_recognition = previous if (previous is not None and previous.discovery_route == route
                                     and previous.graph_fingerprint == graph_fingerprint()
                                     and previous.engine_version == ENGINE_VERSION) else None
    prior_scenarios = previous.workflow_scenarios if previous else None
    # The same inputs cannot resolve absent policies or fill unmodeled paths.
    # Only exhausted exploration needs another run with the same inputs.
    exploration_finished = (prior_scenarios is not None
                            and not any(run.stop_reasons for run in prior_scenarios.workflows.values())
                            and not (prior_scenarios.cross_workflow and prior_scenarios.cross_workflow.stop_reasons)
                            and not (prior_scenarios.shared_resource and prior_scenarios.shared_resource.outcome == "limited"))
    if (prior_recognition is not None and previous_row.scope_fingerprint == input_fingerprint
            and (previous.discovery_status in {"complete", "refreshed"}
                 or (intelligence_upgrade_enabled() and previous.discovery_status == "graph_only"))
            and (not symbolic_workflow_enabled() or previous.workflow_compilation is not None
                 and previous.workflow_compilation.provider_status in {"ready", "no_mappings"}
                 and "awaiting_review" not in previous.workflow_compilation.clause_states.values()
                 and (previous.workflow_consistency is None or previous.workflow_consistency.status != "unknown")
                 and exploration_finished)):
        result = previous.model_copy(update={"timings_ms": timings,
                                             "diagnostics": {"unchanged_inputs_reused": 1}})
        if previous.workflow_consistency and previous.workflow_consistency.checks:
            result.solver_execution = SolverExecution(state="reused", outcome=previous.workflow_consistency.status)
        if compilation := result.workflow_compilation:
            result.workflow_compilation = compilation.model_copy(update={
                "checked_groups": 0, "reused_groups": len(compilation.artifacts),
                "diagnostics": {"rules_saved": len(compilation.rules)},
            })
        if scenarios := result.workflow_scenarios:
            result.workflow_scenarios = scenarios.model_copy(update={
                "scenarios_rerun": 0, "reused_workflows": len(scenarios.workflows),
            })
        with measure_stage("simulation_db_write", project_id), session_scope(engine) as session:
            return save_simulation(session, project_id, result, expected_project_version=version,
                                   expected_scope_fingerprint=input_fingerprint)
    if previous is not None and refresh:
        with measure_stage("refresh_graph", project_id, timings=timings):
            refreshed = simulate_v3(scope, resolved_decisions=resolved_ids, primary_decisions=prior_ids,
                                    decisions=decisions, context=context, classifier=classifier,
                                    cached_classifications=cached, source_revision=version, classification_network=False,
                                    previous_recognition=prior_recognition)
        prior_findings = {finding.decision_id: finding for finding in previous.findings}
        review_topics = {
            item["decision_id"] for item in (project.primary_dialogue or {}).get("review_doubts", [])
            if item.get("answer_id") and item.get("decision_id")
        }
        review_sources = {
            UUID(item["answer_id"]): item["decision_id"]
            for item in (project.primary_dialogue or {}).get("review_doubts", [])
            if item.get("answer_id") and item.get("decision_id")
        }
        answered_topics = {data.decisions_by_id[question.decision_id].rule_id for question in data.questions
                           if question.phase == "secondary" and question.state != "open"} | review_topics
        affected = {prior_findings[key].capability for key in answered_topics & prior_findings.keys()}
        prior_caps = {value for values in previous.capabilities.values() for value in values}
        now_caps = {value for values in refreshed.capabilities.values() for value in values}
        new_ids = refreshed.scope_versions.keys() - previous.scope_versions.keys()
        # A reviewed policy answer may add facts without changing the implementation scope.
        scoped_answers = {answer.id: data.decisions_by_id[question.decision_id].rule_id
                          for answer in data.answers if (question := data.questions_by_id.get(answer.question_id))
                          and question.phase == "secondary"}
        bounded_updates = all(
            bool(links := set((row.decision_coverage or {}).get("links", {})))
            and links <= (answered_topics & prior_findings.keys()) | review_topics
            and all((scoped_answers.get(span.answer_id) or review_sources.get(span.source_id)) in links
                    for span in data.evidence.get((row.id, row.version), []))
            for row in data.requirements if row.id in new_ids
        )
        if (previous.discovery_route == route and previous.graph_fingerprint == refreshed.graph_fingerprint
                and previous.engine_version == refreshed.engine_version and previous.scope_versions
                and all(refreshed.scope_versions.get(key) == value for key, value in previous.scope_versions.items())
                and bounded_updates and prior_caps == now_caps
                and (refresh_only or not any(item.conversation and item.status in {"deferred", "provider_unavailable"}
                                            for item in refreshed.capability_discovery.values()))
                and previous.excluded_capabilities == refreshed.excluded_capabilities):
            result = refresh_known_findings(previous, refreshed, covered=resolved_ids | prior_ids, affected=affected)
            result.discovery_route = route
            result.timings_ms.update(timings)
            _attach_workflow_compilation(project_id, scope, result, previous, context=context,
                                         covered=resolved_ids | prior_ids, allow_novel=False)
            with measure_stage("simulation_db_write", project_id), session_scope(engine) as session:
                return save_simulation(session, project_id, result, expected_project_version=version,
                                       expected_scope_fingerprint=input_fingerprint)

    provider = None if refresh_only else _post_primary_provider("freelancer")
    with measure_stage("freelancer_graph_and_discovery", project_id, timings=timings):
        result = simulate_v3(scope, resolved_decisions=resolved_ids, primary_decisions=prior_ids,
                             provider=provider, decisions=decisions, context=context, classifier=classifier,
                             cached_classifications=cached, source_revision=version, classification_network=not refresh_only,
                             previous_recognition=prior_recognition)
    result.timings_ms.update(timings)
    if refresh and previous is not None:
        result.diagnostics.update(refresh_full_discovery=1, refresh_unbounded_updates=int(not bounded_updates),
                                  refresh_capabilities_changed=int(prior_caps != now_caps))
    result.discovery_route = route
    _attach_workflow_compilation(project_id, scope, result, previous, context=context,
                                 covered=resolved_ids | prior_ids, allow_novel=not refresh_only and not refresh)
    with measure_stage("simulation_db_write", project_id), session_scope(engine) as session:
        return save_simulation(session, project_id, result, expected_project_version=version,
                               expected_scope_fingerprint=input_fingerprint)


def _attach_workflow_compilation(project_id: UUID, scope: list[ConfirmedFeature], result: SimulationResult,
                                 previous: SimulationResult | None, *, context: SimulationContext,
                                 covered: set[str], allow_novel: bool) -> None:
    if not symbolic_workflow_enabled():
        return
    with measure_stage("workflow_compilation", project_id, timings=result.timings_ms):
        reviewed_capabilities: dict[UUID, set[str]] = {}
        for discovery in result.capability_discovery.values():
            for capability, witness in discovery.verified_mappings.items():
                reviewed_capabilities.setdefault(witness, set()).add(capability)
        try:
            clauses = inventory_clauses(scope, verified_capabilities=reviewed_capabilities)
        except ImportError:
            result.workflow_compilation = WorkflowCompilation(
                rules=[], clause_states={}, evidence_ids=[], provider_status="tokenizer_unavailable",
            )
            result.solver_execution = SolverExecution(state="unavailable", reason="tokenizer_unavailable")
            return
        provider = _post_primary_provider("workflow_compilation", request_timeout=20)
        compilation = compile_changed_workflows(clauses, provider, configuration=result.discovery_route or "",
                                                 previous=previous.workflow_compilation if previous else None,
                                                 parse_with_reasoning=True)
        result.workflow_compilation = compilation
    deadline = monotonic() + 5
    if any(rule.modality == "mandatory" for rule in compilation.rules):
        if (previous and previous.workflow_consistency and previous.workflow_consistency.status in {"sat", "unsat"}
                and previous.workflow_consistency.checks
                and previous.discovery_route == result.discovery_route and previous.workflow_compilation
                and previous.workflow_compilation.rules == compilation.rules):
            result.workflow_consistency = previous.workflow_consistency
            result.solver_execution = SolverExecution(state="reused", outcome=previous.workflow_consistency.status)
            result.diagnostics["solver_reused"] = 1
        else:
            fields = {spec.id: spec for template in load_workflow_templates().templates for spec in template.fields}
            with measure_stage("workflow_solver", project_id, timings=result.timings_ms):
                result.workflow_consistency = verify_constraints(compilation.rules, fields, set(compilation.evidence_ids))
            check = result.workflow_consistency
            result.solver_execution = SolverExecution(
                state="executed" if check.checks else "unavailable",
                outcome=check.status, checks=check.checks, duration_ms=check.duration_ms, reason=check.reason,
            )
    else:
        result.solver_execution = SolverExecution(
            state="skipped", reason="no_grounded_rules" if not compilation.rules else "no_mandatory_rules")
    with measure_stage("workflow_scenarios", project_id, timings=result.timings_ms):
        workflow_evidence = {}
        identities = workflow_identities()
        for workflow in identities:
            caps = set(workflow.capabilities)
            evidence = {span.id for feature in scope if not feature.private_profile
                        and caps.intersection(result.capabilities.get(feature.requirement_id, ()))
                        for span in feature.evidence}
            if evidence:
                workflow_evidence[workflow.id] = tuple(sorted(evidence, key=str))[:32]
        scenarios = explore_workflows(set(workflow_evidence), compilation.rules,
            limits=ExplorationLimits(milliseconds=max(0, int((deadline - monotonic()) * 1000))),
            previous=previous.workflow_scenarios if previous else None, scope_evidence=workflow_evidence)
        result.workflow_scenarios = scenarios
        traces_by_decision = {}
        for workflow in identities:
            exploration = scenarios.workflows.get(workflow.id)
            if exploration is None:
                continue
            missing = next((trace for trace in exploration.traces if trace.outcome == "missing_policy"
                            and f"{workflow.id}.{workflow.slot}" in trace.fields), None)
            if missing is not None:
                traces_by_decision[workflow.primary_decision] = missing.scenario_id
        for finding in result.findings:
            trace_id = traces_by_decision.get(finding.decision_id)
            finding.scenario_trace_id = trace_id if finding.owner in {"client", "joint"} and finding.evidence_ids else None
        rank_workflow_findings(result, workflow_risk_weights())
    if novel_workflow_enabled() and (allow_novel or previous and previous.novel_workflow_review is not None):
        with measure_stage("novel_workflow_discovery", project_id):
            novel_provider = _post_primary_provider("novel_workflow_discovery", request_timeout=20) if allow_novel else None
            result.novel_workflow_review = discover_novel_workflows(
                result, scope, context, covered, novel_provider,
                previous=previous.novel_workflow_review if previous else None,
            )


def _post_primary_provider(stage: str, *, request_timeout: float | None = None):
    from briefready.model_provider import post_primary_provider

    try:
        if request_timeout is None:
            return post_primary_provider(stage)
        return post_primary_provider(stage, request_timeout=request_timeout)
    except (ValueError, ModelUnavailableError, ModelOutputError):
        return None


def run_quality_audit(engine: Engine, project_id: UUID, version: int) -> QualityRunRecord:
    with session_scope(engine) as session:
        if get_project(session, project_id).version != version:
            raise ConflictError("Project version changed; refresh before validation")
        latest = session.scalar(select(BriefVersionRecord).where(BriefVersionRecord.project_id == project_id)
                                .order_by(BriefVersionRecord.version.desc()).limit(1))
        if latest is not None:
            document_report = bound_audit(session, latest)
            if document_report is not None:
                if brief_validation_status(session, latest) == "stale":
                    raise ConflictError("Regenerate the stale brief before validation")
                return document_report
        existing = session.scalar(select(QualityRunRecord).where(
            QualityRunRecord.project_id == project_id, QualityRunRecord.project_version == version,
        ))
        if existing is not None:
            return existing
        items = semantic_inputs(session, project_id)

    proposal = None
    if items:
        try:
            from briefready.model_provider import model_provider_from_env

            proposal = request_semantic_review(items, model_provider_from_env())
        except (ImportError, ValueError, ModelOutputError, ModelUnavailableError):
            pass
    with session_scope(engine) as session:
        return save_quality_report(session, project_id, expected_project_version=version,
                                   semantic_proposal=proposal,
                                   semantic_review_status="submitted" if proposal is not None else "unavailable")
