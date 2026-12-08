"""Run review work outside database transactions and commit versioned snapshots."""

from uuid import UUID
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.engine import Engine

from briefready.db import session_scope
from briefready.brief_store import bound_audit, brief_validation_status, create_initial_brief_snapshot
from briefready.brief_store import current_brief_contents, project_brief_context
from briefready.brief_synthesis import (
    VALIDATION_CONFIG_VERSION, DocumentVerdict, check_document, fallback_document,
    propose_document, render_document, verify_document,
)
from briefready.errors import ModelOutputError, ModelUnavailableError
from briefready.capability_classifier import DecisionsClassifier
from briefready.freelancer_v3 import refresh_known_findings, simulate_v3
from briefready.models import BriefVersionRecord, QualityRunRecord, RequirementRecord, SimulationRunRecord
from briefready.quality_store import build_quality_report, save_quality_report, semantic_inputs
from briefready.extraction_store import apply_review_repairs
from briefready.workflow_metrics import measure_stage, logger
from briefready.repository import ConflictError, get_project
from briefready.project_context import load_project_context
from briefready.decision_coverage import refresh_recorded_decisions
from briefready.semantic_validation import request_semantic_review
from briefready.simulation_store import (
    confirmed_features, discovery_route, existing_simulation, graph_decisions, prior_decision_ids, save_simulation,
    scope_fingerprint, simulation_context,
)
from briefready.secondary import SecondaryPolicy
from briefready.simulation import SimulationResult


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
                    verdict = verify_document(candidate, context, verifier_provider, canonical_markdown=verified_markdown)
                break
            except (ValueError, ModelOutputError, ModelUnavailableError) as exc:
                attempt_info.setdefault("verification_errors", []).append(type(exc).__name__)
                if isinstance(exc, ModelUnavailableError) and exc.code == "ReadTimeout":
                    attempt_info["verification_transport_error"] = exc.code
                verdict = DocumentVerdict(status="partial")
                if not isinstance(exc, ModelOutputError) and not (
                    isinstance(exc, ModelUnavailableError) and exc.retryable and exc.code != "ReadTimeout"
                ):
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
                if verdict.repairs:
                    version = apply_review_repairs(session, project_id, version, verdict.repairs, context)
                project = get_project(session, project_id)
                if project.version != version:
                    raise ConflictError("Project changed before correcting decision state")
                if refresh_recorded_decisions(session, project_id, reconcile_ids):
                    project.version += 1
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
    if not passed:
        try:
            candidate = fallback_document(context) if context.facts else None
        except ValueError:
            candidate = None
        diagnostics["fallback_reason"] = diagnostics["fallback_reason"] or "verification_not_passed"
    if not passed and not failures:
        failures = ["Independent document verification did not pass"]
    with session_scope(engine) as session:
        if candidate is None:
            markdown, incomplete = current_brief_contents(session, project_id, context=context, clean_handoff=True)
        else:
            markdown = verified_markdown if passed else render_document(candidate)
            incomplete = bool(context.pending)
        digest = sha256(markdown.encode()).hexdigest()
        snapshot = create_initial_brief_snapshot(session, project_id, expected_project_version=version,
                                                checked_document=(markdown, incomplete))
        if project_brief_context(session, project_id).fingerprint != context.fingerprint:
            raise ConflictError("Authoritative brief inputs changed before publication")
        report = build_quality_report(session, project_id,
            document_result=("passed", []) if passed else ("failed", failures),
            semantic_review_status="complete" if passed else verdict.status,
            outstanding=context.pending if compilation is not None else None).model_dump(mode="json")
        report.update(finalization_allowed=False, reliability={
                          **diagnostics, "brief_id": str(snapshot.id), "source_revision": version,
                          "input_fingerprint": initial_fingerprint,
                          "context_fingerprint": context.fingerprint,
                          "content_digest": digest, "validated": passed, "validation_config": VALIDATION_CONFIG_VERSION,
                          "verified_content_digest": digest if passed else None,
                          "verification": verdict.status, "initial_issues": initial_issues,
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


def run_freelancer_review(engine: Engine, project_id: UUID, version: int, *, refresh_only: bool = False) -> SimulationRunRecord:
    with session_scope(engine) as session:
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
        conditional = {row.id for row in data.requirements if (row.decision_coverage or {}).get("conditional")}
        scope = [feature for feature in scope if feature.requirement_id not in conditional]
        if not scope:
            raise ConflictError("No evidenced Confirmed scope is available")
        resolved_ids, prior_ids = prior_decision_ids(session, project_id, scope)
        decisions = graph_decisions(session, project_id)
        context = simulation_context(session, project)
        input_fingerprint = scope_fingerprint(session, project_id, projection=data)
        route = discovery_route()
        classifier = DecisionsClassifier.from_env()
        policy = SecondaryPolicy()
        refresh = project.primary_dialogue is not None and (
            project.secondary_stopped or project.secondary_rounds_used >= policy.max_rounds
            or project.secondary_questions_asked >= policy.max_questions
        )
        previous_row = None
        if refresh or classifier is not None:
            previous_row = session.scalar(select(SimulationRunRecord).where(SimulationRunRecord.project_id == project_id)
                                          .order_by(SimulationRunRecord.created_at.desc(), SimulationRunRecord.id.desc()).limit(1))

    previous = SimulationResult.model_validate(previous_row.result_json) if previous_row is not None else None
    cached = previous.capability_classifications if previous is not None else ()
    if previous is not None and refresh:
        refreshed = simulate_v3(scope, resolved_decisions=resolved_ids, primary_decisions=prior_ids,
                                decisions=decisions, context=context, classifier=classifier,
                                cached_classifications=cached, source_revision=version, classification_network=False)
        prior_findings = {finding.decision_id: finding for finding in previous.findings}
        answered_topics = {data.decisions_by_id[question.decision_id].rule_id for question in data.questions
                           if question.phase == "secondary" and question.state != "open"}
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
            and links <= answered_topics & prior_findings.keys()
            and all(scoped_answers.get(span.answer_id) in links
                    for span in data.evidence.get((row.id, row.version), []))
            for row in data.requirements if row.id in new_ids
        )
        if (previous.discovery_route == route and previous.graph_fingerprint == refreshed.graph_fingerprint
                and previous.engine_version == refreshed.engine_version and previous.scope_versions
                and all(refreshed.scope_versions.get(key) == value for key, value in previous.scope_versions.items())
                and bounded_updates and prior_caps == now_caps
                and previous.excluded_capabilities == refreshed.excluded_capabilities):
            result = refresh_known_findings(previous, refreshed, covered=resolved_ids | prior_ids, affected=affected)
            result.discovery_route = route
            with session_scope(engine) as session:
                return save_simulation(session, project_id, result, expected_project_version=version,
                                       expected_scope_fingerprint=input_fingerprint)

    provider = None if refresh_only else _post_primary_provider("freelancer")
    result = simulate_v3(scope, resolved_decisions=resolved_ids, primary_decisions=prior_ids,
                         provider=provider, decisions=decisions, context=context, classifier=classifier,
                         cached_classifications=cached, source_revision=version, classification_network=not refresh_only)
    result.discovery_route = route
    with session_scope(engine) as session:
        return save_simulation(session, project_id, result, expected_project_version=version,
                               expected_scope_fingerprint=input_fingerprint)


def _post_primary_provider(stage: str):
    from briefready.model_provider import post_primary_provider

    try:
        return post_primary_provider(stage)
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
