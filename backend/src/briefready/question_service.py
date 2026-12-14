"""Persist eligible primary questions and explicit deferrals."""

from collections import Counter
import os
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from briefready.capabilities import derive_capabilities
from briefready.models import BriefVersionRecord, DecisionRecord, ProjectRecord, QuestionRecord, RequirementRecord, SourceRecord
from briefready.planner import DecisionRule, PrimaryPolicy, load_domain_rules
from briefready.question_scoring import ScoredDecision, score_questions
from briefready.decision_coverage import Coverage, catalog_coverage
from briefready.project_context import ProjectContext, load_project_context
from briefready.repository import ConflictError, NotFoundError, add_question
from briefready.question_forms import text_form
from briefready.primary_catalog import PrimaryQuestion, load_questions
from briefready.primary_selection import PREFIX, business_context_profile, rank_questions, simulation_ready
from briefready.primary_state import defer_slots, reconciled_slots
from briefready.workflow_metrics import logger

QuestionMode = Literal["initial", "details", "refine", "legacy"]
INITIAL_LIMIT = 5
PRIMARY_SKIPPED = "primary_skipped"
ESSENTIAL = {"project_goal", "target_audience", "primary_action", "site_pages", "ordering_method",
             "booking_process", "registration_process", "scope_exclusions"}
JOURNEY_DECISIONS = {"primary_action", "ordering_method", "booking_process", "registration_process"}
JOURNEY_CAPABILITIES = {"checkout", "whatsapp_only", "booking", "registration", "contact_form"}


def _initial_question(rule: DecisionRule, capabilities: set[str], answered: set[str]) -> DecisionRule:
    if rule.id == "ordering_method":
        return rule.model_copy(update={
            "prompt": "How should customers go from choosing a product to placing and receiving their order?",
            "form": text_form(help_text="Describe where customers place the order and how it reaches them. Include payment details if you’ve decided them."),
        })
    if rule.id == "project_goal" and "target_audience" not in answered:
        return rule.model_copy(update={"prompt": "Who is this website for, and what should it help them do?"})
    if rule.id == "primary_action" and not capabilities & JOURNEY_CAPABILITIES:
        return rule.model_copy(update={"prompt": "What should a visitor be able to do from arriving on the site to completing their main task?"})
    return rule


class PrimaryPlan(BaseModel):
    catalog_version: int
    groups: dict[str, str]
    project_version: int
    policy: PrimaryPolicy
    questions_asked: int
    profile_questions_asked: int = 0
    stop_reason: str | None = None
    selected: list[DecisionRule] = Field(default_factory=list)
    candidates: list[ScoredDecision] = Field(default_factory=list)
    coverage: Coverage
    confirmed_scope: list[str] = Field(default_factory=list)
    ranking_ms: float = 0.0


def contextualize_primary_question(
    selected: PrimaryQuestion,
    decision: DecisionRule | None,
    state: dict,
    reconciled: dict,
) -> tuple[str, str | None]:
    """Adapt client-facing wording to business context and focus on missing parts of partial slots."""
    base_prompt = selected.prompt or (decision.prompt if decision else "")
    help_text = decision.form.help_text if decision else None
    profile = business_context_profile(state)
    singular = profile["offering_singular"]
    plural = profile["offering_plural"]
    mode = profile["mode"]

    primary_target = selected.targets[0].slot
    slot_data = reconciled.get(primary_target, {})
    remaining = [item.strip().rstrip(".") for item in slot_data.get("remaining", []) if isinstance(item, str) and item.strip()]
    if slot_data.get("status") == "partial" and remaining:
        if primary_target == "payment_preferences":
            return (
                f"You have already outlined the payment schedule. Which payment methods (such as UPI, cards, or net banking) should customers use for {plural}?",
                "Name only the payment options you want to support; skip if undecided.",
            )
        if primary_target == "service_enquiries":
            return (
                "You have already described what an enquiry should collect. Who on your team should receive these enquiries, and how should they be notified?",
                help_text,
            )
        return (f"To complete this detail, please clarify: {'; '.join(remaining)}.", help_text)

    if selected.id == "catalogue" and mode == "service":
        return (
            f"What {plural} will customers browse at launch, what options matter, and who will keep them up to date?",
            "List the initial packages or services, any variations, and who updates them.",
        )
    if selected.id == "payments" and mode == "service":
        return (
            f"How and where should customers pay for {plural}, and which payment methods should be supported?",
            help_text,
        )
    if selected.id == "booking_policies" and singular not in {"service", "product", "service or product"}:
        return (
            f"When can customers cancel or reschedule {singular} bookings, and what refund or fee rules apply?",
            "Include notice periods, fee deductions, or rescheduling limits if applicable.",
        )
    if selected.id == "visitor_journey" and mode == "service":
        return (
            f"What should a visitor be able to do from exploring your {plural} to submitting or confirming a request?",
            help_text,
        )
    return base_prompt, help_text


def _dialogue_plan(data: ProjectContext) -> PrimaryPlan:
    project = data.project
    state = project.primary_dialogue
    questions = [row for row in data.questions if row.phase == "primary"]
    asked = [row.planning_metadata for row in questions if "adaptive_question" in row.planning_metadata]
    rules = load_domain_rules()
    policy = rules.policy.model_copy(update={"max_questions": max(1, min(5, int(os.getenv("PRIMARY_QUESTION_CAP", "5")))),
                                               "max_profile_questions": 0, "group_size": 1})
    minimum = float(os.getenv("PRIMARY_MINIMUM_GAIN", "1.0"))
    selected, candidates, ranking_ms = rank_questions(state, asked, minimum=minimum,
                                                     strategy=state.get("strategy", "adaptive"))
    stop_reason = None
    if state.get("compilation"):
        stop_reason = "already_compiled"
    elif not state["messages"]:
        stop_reason = "intake_pending"
    elif any(question.state == "open" for question in questions):
        stop_reason = "open_question_group"
    elif project.status == PRIMARY_SKIPPED:
        stop_reason = "client_continued"
    elif simulation_ready(state):
        stop_reason = "simulation_ready"
    elif len(asked) >= policy.max_questions:
        stop_reason = "question_budget_reached"
    elif selected is None:
        stop_reason = "no_eligible_questions"
    selected_rules = []
    if stop_reason is None and selected is not None:
        decision = next((rule for rule in rules.decisions if rule.id == selected.decision), None)
        reconciled = reconciled_slots(state)
        prompt, help_text = contextualize_primary_question(selected, decision, state, reconciled)
        form = decision.form if decision and not selected.prompt and prompt == decision.prompt else text_form(
            help_text=help_text)
        rule_id = PREFIX + selected.id
        next(row for row in candidates if row.rule_id == rule_id).selected = True
        selected_rules.append(DecisionRule(id=rule_id, prompt=prompt,
            owner="client", form=form, requires_all=[], requires_any=[], excludes_any=[], after_answered=[],
            groups=[selected.group]))
    return PrimaryPlan(catalog_version=load_questions().version, groups={}, project_version=project.version,
                       policy=policy, questions_asked=len(asked), stop_reason=stop_reason,
                       selected=selected_rules, candidates=candidates, coverage=Coverage(),
                       ranking_ms=ranking_ms)


def explain_primary_questions(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    mode: QuestionMode = "legacy",
    projection: ProjectContext | None = None,
    coverage: Coverage | None = None,
) -> PrimaryPlan:
    data = projection or load_project_context(session, project_id)
    project = data.project
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before planning questions")
    if mode == "initial" and project.primary_dialogue is not None:
        return _dialogue_plan(data)
    requirements = data.requirements
    if not requirements:
        raise ConflictError("Extract or review requirements before planning questions")
    decisions = data.decisions
    coverage = coverage or catalog_coverage(session, project_id, projection=data)
    answered = set(coverage.resolved)
    deferred = {row.rule_id for row in decisions if row.rule_id and row.state == "deferred"}
    # An edited answer can lose its coverage. Retain the decision as unresolved, not auto-resolved.
    deferred |= {row.rule_id for row in decisions if row.rule_id and row.state == "answered" and row.rule_id not in answered}
    already_open = {row.rule_id for row in decisions if row.rule_id and row.state == "open"}
    evidenced_ids = set(coverage.evidenced_requirement_ids)
    capabilities = derive_capabilities([row for row in requirements if row.id in evidenced_ids])
    if "ordering_method" not in coverage.uncertain and ("whatsapp_only" in capabilities or "checkout" in capabilities):
        answered.add("ordering_method")
    rules = load_domain_rules()
    source = next((row for row in data.sources if row.kind == "original"), None)
    profile_ids = {rule.id for rule in rules.decisions if rule.profile}
    asked_ids = [data.decisions_by_id[row.decision_id].rule_id for row in data.questions
                 if row.phase == "primary" and row.decision_id in data.decisions_by_id]
    profile_count = sum(rule_id in profile_ids for rule_id in asked_ids)
    asked_count = len(asked_ids) - profile_count
    policy = rules.policy
    permitted = None
    ready = False
    if mode == "initial":
        policy = policy.model_copy(update={"max_questions": INITIAL_LIMIT, "max_profile_questions": 0, "group_size": 1})
        permitted = ESSENTIAL
        confirmed = [row for row in requirements if row.id in evidenced_ids
                     and not set((row.decision_coverage or {}).get("links", {})) & profile_ids]
        known_journey = bool((answered & JOURNEY_DECISIONS) or (capabilities & JOURNEY_CAPABILITIES))
        known_objective = bool("project_goal" in answered or project.draft_objective)
        ready = bool(confirmed and known_journey and (known_objective or len(confirmed) >= 3))
    elif mode == "details":
        permitted = profile_ids
    elif mode == "refine":
        permitted = {rule.id for rule in rules.decisions if not rule.profile}
        policy = policy.model_copy(update={"max_questions": 30, "group_size": 1})
    selected, candidates = score_questions(rules, capabilities=capabilities, answered=answered,
        deferred=deferred, already_open=already_open, intent_text="\n".join(
            [source.raw_text if source else "", *(row.text for row in requirements if row.status != "missing")]),
        uncertain=set(coverage.uncertain), asked_count=asked_count if mode != "refine" else 0,
        profile_asked_count=profile_count, policy=policy, permitted=permitted,
        simulation_first=mode == "initial")
    stop_reason = None
    if any(row.state == "open" for row in decisions):
        selected, stop_reason = [], "open_question_group"
    elif mode == "initial" and project.status == PRIMARY_SKIPPED:
        selected, stop_reason = [], "client_continued"
    elif ready:
        selected, stop_reason = [], "simulation_ready"
    elif not selected and mode != "details" and asked_count >= policy.max_questions:
        selected, stop_reason = [], "question_budget_reached"
    elif not selected:
        stop_reason = "no_eligible_questions"
    if not selected:
        for row in candidates:
            row.selected = False
    context = [row.text for row in requirements if row.id in evidenced_ids and not any(
        key in profile_ids for key in (row.decision_coverage or {}).get("links", {}))
        and row.text.partition(":")[0].strip() not in profile_ids][:20]
    if mode == "initial":
        selected = [_initial_question(rule, capabilities, answered) for rule in selected]
    return PrimaryPlan(catalog_version=rules.version, groups=rules.groups, project_version=project.version, policy=policy,
        questions_asked=asked_count, profile_questions_asked=profile_count,
        stop_reason=stop_reason, selected=selected, candidates=candidates,
        coverage=coverage, confirmed_scope=context)


def preview_primary_questions(session: Session, project_id: UUID, *, expected_project_version: int
                              ) -> tuple[list[DecisionRule], list[str]]:
    plan = explain_primary_questions(session, project_id, expected_project_version=expected_project_version)
    return plan.selected, plan.confirmed_scope


def unasked_primary_gaps(session: Session, project_id: UUID) -> list[str]:
    if session.scalar(select(RequirementRecord.id).where(RequirementRecord.project_id == project_id).limit(1)) is None:
        return []
    project = session.get(ProjectRecord, project_id)
    plan = explain_primary_questions(session, project_id, expected_project_version=project.version)
    by_id = {rule.id: rule for rule in load_domain_rules().decisions}
    return [by_id[row.rule_id].prompt for row in plan.candidates
            if not by_id[row.rule_id].profile
            and row.eligibility in {"eligible", "prerequisite_pending", "question_budget_reached"}]


def plan_primary_questions(
    session: Session,
    project_id: UUID,
    *,
    expected_project_version: int,
    prompt_overrides: dict[str, str] | None = None,
    mode: QuestionMode = "legacy",
) -> list[QuestionRecord]:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    has_brief = session.scalar(select(BriefVersionRecord.id).where(
        BriefVersionRecord.project_id == project_id).limit(1)) is not None
    if (mode in {"details", "refine"} and not has_brief) or (mode == "initial" and has_brief):
        raise ConflictError("Question mode is unavailable at the current brief stage")
    plan = explain_primary_questions(
        session, project_id, expected_project_version=expected_project_version, mode=mode,
    )
    selected = plan.selected
    prompt_overrides = prompt_overrides or {}
    created = [
        add_question(
            session,
            project_id,
            rule.id,
            prompt_overrides.get(rule.id, rule.prompt),
            owner=rule.owner,
            phase="primary",
            rule_id=rule.id,
            form=rule.form,
        )
        for rule in selected
    ]
    if created:
        details = {row.rule_id: row for row in plan.candidates}
        for question, rule in zip(created, selected, strict=True):
            question.planning_metadata = {"catalog_version": plan.catalog_version,
                "policy": plan.policy.model_dump(), "selection": details[rule.id].model_dump()}
            if mode == "initial" and rule.id == "ordering_method":
                question.planning_metadata["require_explicit_coverage"] = True
            if rule.id.startswith(PREFIX):
                definition = next(item for item in load_questions().questions if PREFIX + item.id == rule.id)
                question.planning_metadata.update(adaptive_question=definition.id,
                    targets=[target.slot for target in definition.targets], catalog_decision=definition.decision)
                logger.info("primary_selection project_id=%s catalog=%d ranking_ms=%.3f selected=%s score=%.3f suppressed=%s",
                    project_id, plan.catalog_version, plan.ranking_ms, definition.id, details[rule.id].score,
                    dict(Counter(row.eligibility for row in plan.candidates if row.eligibility != "eligible")))
        project.status = "clarifying_primary"
        project.version += 1
        session.flush()
    return created


def stop_primary(session: Session, project_id: UUID, *, expected_project_version: int) -> None:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.status == PRIMARY_SKIPPED:
        return
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before continuing")
    rows = list(session.scalars(select(QuestionRecord).where(
        QuestionRecord.project_id == project_id, QuestionRecord.phase == "primary", QuestionRecord.state == "open",
    )))
    for question in rows:
        defer_question(session, project_id, question.id, expected_project_version=project.version)
    project.status = PRIMARY_SKIPPED
    if not rows:
        project.version += 1
    session.flush()


def defer_question(
    session: Session,
    project_id: UUID,
    question_id: UUID,
    *,
    expected_project_version: int,
) -> QuestionRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    question = session.scalar(
        select(QuestionRecord).where(QuestionRecord.id == question_id, QuestionRecord.project_id == project_id)
    )
    if question is None:
        raise NotFoundError("Question not found in project")
    if question.state == "deferred":
        return question  # A retry can repair a checkpoint failure after commit.
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before deferring")
    if question.state != "open":
        raise ConflictError("Question has already been resolved")
    decision = session.scalar(
        select(DecisionRecord).where(DecisionRecord.id == question.decision_id, DecisionRecord.project_id == project_id)
    )
    if decision is None:
        raise NotFoundError("Question decision not found in project")
    question.state = "deferred"
    decision.state = "deferred"
    decision.version += 1
    if project.primary_dialogue is not None and "adaptive_question" in question.planning_metadata:
        project.primary_dialogue = defer_slots(project.primary_dialogue, question.planning_metadata["targets"], str(question.id))
    project.version += 1
    session.flush()
    if question.planning_metadata.get("workflow_doubt_id"):
        from briefready.workflow_doubts import synchronize_workflow_doubts

        synchronize_workflow_doubts(session, project_id)
    return question

