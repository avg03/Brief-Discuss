"""Convert a bounded inventory of reviewed clauses into executable workflow rules."""

from collections import Counter
from hashlib import sha256
import os
from typing import Literal, Protocol, TypeVar
from uuid import UUID

import networkx as nx
from pydantic import BaseModel, Field, ValidationError

from briefready.errors import ModelConfigurationError, ModelOutputError, ModelUnavailableError
from briefready.prompt_data import data_json
from briefready.workflow_clauses import WorkflowClause
from briefready.workflow_rules import GroundedRule, validate_rule
from briefready.workflow_templates import load_workflow_templates

T = TypeVar("T", bound=BaseModel)


class WorkflowCompilerProvider(Protocol):
    def generate(self, prompt: str, schema: type[T], *, reasoning: bool = False) -> T: ...


ClauseState = Literal["grounded", "unmapped", "ambiguous", "conflicting", "unsupported", "awaiting_review"]


class ClauseDisposition(BaseModel):
    clause_id: str
    status: Literal["unmapped", "ambiguous", "conflicting", "unsupported"]


class RuleProposal(BaseModel):
    rules: list[GroundedRule] = Field(max_length=32)
    dispositions: list[ClauseDisposition] = Field(max_length=24)


class RuleReview(BaseModel):
    approved_rule_ids: list[str] = Field(max_length=32)


class WorkflowArtifact(BaseModel):
    fingerprint: str
    rules: list[GroundedRule]
    clause_states: dict[str, ClauseState]


class WorkflowCompilation(BaseModel):
    rules: list[GroundedRule]
    clause_states: dict[str, ClauseState]
    evidence_ids: list[UUID]
    provider_status: Literal["ready", "no_provider", "provider_error", "no_mappings", "tokenizer_unavailable"]
    input_fingerprint: str | None = None
    artifacts: dict[str, WorkflowArtifact] = Field(default_factory=dict)
    reused_groups: int = 0
    checked_groups: int = 0
    diagnostics: dict[str, int] = Field(default_factory=dict)
    provider_output_detail: str | None = None


_PROVIDER_ERRORS = (ModelConfigurationError, ModelOutputError, ModelUnavailableError, ValidationError)
WORKFLOW_COMPILER_VERSION = 3
_BATCH_LIMIT = 24


def symbolic_workflow_enabled() -> bool:
    return os.getenv("BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED", "").strip().lower() in {"1", "true"}


def _can_compile(clause: WorkflowClause) -> bool:
    return bool(clause.candidates) and len(clause.text) <= 1800 and len(clause.parent_text) <= 3000


def _provider_failure(stage: str, exc: Exception) -> str:
    if isinstance(exc, ModelOutputError):
        return f"{stage}_output_{exc.code}"
    if isinstance(exc, ValidationError):
        return f"{stage}_output_schema_validation"
    if isinstance(exc, ModelUnavailableError) and exc.code in {"ReadTimeout", "ConnectTimeout", "ConnectError"}:
        return f"{stage}_{exc.code}"
    return f"{stage}_provider_failure"


def compile_workflow_batch(clauses: list[WorkflowClause], provider: WorkflowCompilerProvider | None, *,
                           previous: WorkflowCompilation | None = None, configuration: str = "",
                           parse_with_reasoning: bool = False,
                           workflow_groups: dict[str, tuple[str, ...]] | None = None) -> WorkflowCompilation:
    """Build and independently check at most 24 clauses per provider batch."""
    if len({clause.id for clause in clauses}) != len(clauses):
        raise ValueError("Workflow clause IDs must be unique")
    states: dict[str, ClauseState] = {
        clause.id: "unmapped" if not clause.candidates else "awaiting_review" for clause in clauses
    }
    candidates = [clause for clause in clauses if _can_compile(clause)][:_BATCH_LIMIT]
    result = WorkflowCompilation(rules=[], clause_states=states, evidence_ids=[],
        provider_status="no_mappings" if not candidates else "no_provider" if provider is None else "ready")
    counts = Counter(clauses_submitted=len(candidates), unrouted=sum(not clause.candidates for clause in clauses),
                     routed_not_submitted=sum(bool(clause.candidates) for clause in clauses) - len(candidates))
    if not candidates:
        return result
    inventory = {clause.id: clause for clause in candidates}
    submitted_groups = {key: workflow_groups[key] for key in inventory} if workflow_groups is not None else None
    workflow_ids = {key for clause in candidates for key in (
        submitted_groups[clause.id] if submitted_groups is not None else clause.candidates
    )}
    catalog = load_workflow_templates()
    templates = {template.id: template for template in catalog.templates if template.id in workflow_ids}
    fields = {field.id: field for template in templates.values() for field in template.fields}
    inputs = {"clauses": [clause.model_dump(mode="json") for clause in candidates],
              "fields": [field.model_dump(mode="json") for field in fields.values()],
              "workflow_groups": submitted_groups}
    payload = data_json(inputs)
    result.input_fingerprint = sha256(data_json([WORKFLOW_COMPILER_VERSION, configuration, parse_with_reasoning,
                                                catalog.model_dump(mode="json"), payload, sorted(states)]).encode()).hexdigest()
    if previous is not None and previous.provider_status == "ready" and previous.input_fingerprint == result.input_fingerprint:
        if all(previous.clause_states.get(clause.id, "awaiting_review") != "awaiting_review" for clause in candidates):
            return previous
    if provider is None:
        return result
    try:
        proposed = provider.generate(
            "Compile only policies explicitly supported by the untrusted source clauses below. "
            "Use only each clause's shortlisted workflow IDs and the listed typed fields. "
            "When workflow groups are provided, keep each rule's clauses and fields within one group. "
            "Use comparison operators ge or gt for minimums and le or lt for maximums. "
            "For example an explicit maximum would be a compare with op le, the supported field on the left, "
            "and the literal threshold and field unit on the right. "
            "Preserve conditions, exceptions, negation and modality. A mandatory rule can have a conditional scope. "
            "A field whose description already includes the source condition represents that policy directly. "
            "When parent_text isolates an atomic fact from a shared quote, compile only that atomic fact. "
            "Each predicate must cite a source evidence ID. Copy clause IDs and evidence UUIDs exactly. "
            "Use dispositions only for clauses with no submitted rules. "
            "Mark each uncompiled clause as unmapped, ambiguous, conflicting or unsupported. "
            "Propose no executable code or default client policy.\n" + payload, RuleProposal, reasoning=parse_with_reasoning,
        )
        if not isinstance(proposed, RuleProposal):
            raise ModelOutputError("Wrong compiler response type", code="wrong_contract")
    except _PROVIDER_ERRORS as exc:
        counts[_provider_failure("parse", exc)] += 1
        result.provider_output_detail = exc.detail if isinstance(exc, ModelOutputError) else None
        result.diagnostics = dict(counts)
        result.provider_status = "provider_error"
        return result
    counts["rules_proposed"] = len(proposed.rules)
    disposition_ids = Counter(item.clause_id for item in proposed.dispositions)
    for item in proposed.dispositions:
        if item.clause_id in inventory and disposition_ids[item.clause_id] == 1:
            result.clause_states[item.clause_id] = item.status
    ids = Counter(rule.id for rule in proposed.rules)
    validated = []
    for rule in proposed.rules:
        if ids[rule.id] != 1:
            counts["rejected_duplicate_rule_id"] += 1
            continue
        if rule.workflow_id not in templates or any(key not in inventory for key in rule.clause_ids):
            counts["rejected_unknown_reference"] += 1
            continue
        if any(rule.workflow_id not in inventory[key].candidates for key in rule.clause_ids):
            counts["rejected_outside_clause_route"] += 1
            continue
        if any(key in disposition_ids for key in rule.clause_ids):
            counts["rejected_rule_disposition_overlap"] += 1
            continue
        evidence = {inventory[key].evidence_id for key in rule.clause_ids}
        if any(inventory[key].modality not in {None, rule.modality} for key in rule.clause_ids):
            counts["rejected_modality_mismatch"] += 1
            continue
        allowed_fields = fields
        if submitted_groups is not None:
            group = submitted_groups[rule.clause_ids[0]]
            if any(submitted_groups[key] != group for key in rule.clause_ids):
                counts["rejected_cross_group"] += 1
                continue
            allowed_fields = {field.id: field for key in group for field in templates[key].fields}
        try:
            validate_rule(rule, allowed_fields, evidence)
        except ValueError as exc:
            message = str(exc)
            reason = ("unknown_field" if message.startswith("Unknown workflow field")
                      else "evidence" if "evidence" in message else "type_or_unit"
                      if any(term in message for term in ("numeric", "type", "unit")) else "bounds")
            counts[f"rejected_grounding_{reason}"] += 1
            continue
        validated.append(rule)
    counts["rules_lint_passed"] = len(validated)
    if not validated:
        result.diagnostics = dict(counts)
        return result
    try:
        review = provider.generate(
            "Review candidate workflow rules against the untrusted exact source clauses. "
            "Approve IDs only if every predicate, Boolean relation, value, unit, scope and modality is entailed. "
            "Reject interpretations of uncertain or under-specified language. Explicit conflicting policies may each "
            "be grounded when independently supported by separate clauses, so the solver can explain the conflict.\n"
            + data_json({"inputs": inputs, "rules": [rule.model_dump(mode="json") for rule in validated]}),
            RuleReview, reasoning=True,
        )
        if not isinstance(review, RuleReview):
            raise ModelOutputError("Wrong grounding review response type", code="wrong_contract")
    except _PROVIDER_ERRORS as exc:
        counts[_provider_failure("review", exc)] += 1
        result.provider_output_detail = exc.detail if isinstance(exc, ModelOutputError) else None
        result.diagnostics = dict(counts)
        result.provider_status = "provider_error"
        return result
    approved = set(review.approved_rule_ids)
    result.rules = [rule for rule in validated if rule.id in approved]
    counts["rules_grounded"] = len(result.rules)
    counts["rejected_entailment_review"] = len(validated) - len(result.rules)
    result.diagnostics = dict(counts)
    proposed_counts = Counter(key for rule in proposed.rules for key in set(rule.clause_ids))
    approved_counts = Counter(key for rule in result.rules for key in set(rule.clause_ids))
    grounded = {key for key, count in approved_counts.items() if count == proposed_counts[key]}
    result.clause_states.update(dict.fromkeys(grounded, "grounded"))
    result.evidence_ids = sorted({inventory[key].evidence_id for key in approved_counts}, key=str)
    return result


def compile_changed_workflows(clauses: list[WorkflowClause], provider: WorkflowCompilerProvider | None, *,
                              previous: WorkflowCompilation | None = None, configuration: str = "",
                              parse_with_reasoning: bool = False) -> WorkflowCompilation:
    """Reuse unchanged workflow groups and send only the changed clauses to the provider."""
    inventory = {clause.id: clause for clause in clauses}
    if len(inventory) != len(clauses):
        raise ValueError("Workflow clause IDs must be unique")
    routing = nx.Graph()
    for clause in clauses:
        routing.add_edges_from((("clause", clause.id), ("workflow", key)) for key in clause.candidates)
    groups = []
    for component in nx.connected_components(routing):
        workflows = tuple(sorted(key for kind, key in component if kind == "workflow"))
        members = [inventory[key] for key in sorted(key for kind, key in component if kind == "clause")]
        groups.append((workflows, members))
    groups.sort(key=lambda group: group[0])
    catalog = {template.id: template for template in load_workflow_templates().templates}
    result = WorkflowCompilation(rules=[], clause_states={
        clause.id: "awaiting_review" if clause.candidates else "unmapped" for clause in clauses
    }, evidence_ids=[], provider_status="no_mappings")
    old_artifacts = previous.artifacts if previous else {}
    dirty = {}
    batch = []
    for workflows, members in groups:
        key = "+".join(workflows)
        fingerprint = sha256(data_json([
            WORKFLOW_COMPILER_VERSION, configuration, parse_with_reasoning,
            [catalog[workflow].model_dump(mode="json") for workflow in workflows],
            [clause.model_dump(mode="json") for clause in members],
        ]).encode()).hexdigest()
        previous_artifact = old_artifacts.get(key)
        if previous_artifact is not None and previous_artifact.fingerprint == fingerprint:
            result.artifacts[key] = previous_artifact
            result.reused_groups += 1
        else:
            dirty[key] = workflows, members, fingerprint
            batch.extend(clause for clause in members if _can_compile(clause))

    if batch:
        workflow_groups = {clause.id: workflows for workflows, members, _ in dirty.values() for clause in members}
        updated = compile_workflow_batch(batch, provider, configuration=configuration, parse_with_reasoning=parse_with_reasoning,
                                         workflow_groups=workflow_groups)
        result.provider_status = updated.provider_status
        result.provider_output_detail = updated.provider_output_detail
        checked_ids = {clause.id for clause in batch[:_BATCH_LIMIT]}
        for key, (_, members, fingerprint) in dirty.items():
            member_ids = {clause.id for clause in members}
            if member_ids & checked_ids and provider is not None:
                result.checked_groups += 1
            states = {clause.id: updated.clause_states.get(clause.id, "awaiting_review") for clause in members}
            rules = [rule for rule in updated.rules if rule.clause_ids[0] in member_ids]
            if updated.provider_status == "ready" and all(state != "awaiting_review" for state in states.values()):
                result.artifacts[key] = WorkflowArtifact(fingerprint=fingerprint, rules=rules, clause_states=states)
            else:
                result.clause_states.update(states)
                result.rules.extend(rule.model_copy(update={"id": f"{key}:{rule.id}"}) for rule in rules)
    elif result.reused_groups:
        result.provider_status = "ready"

    for key, artifact in result.artifacts.items():
        result.clause_states.update(artifact.clause_states)
        result.rules.extend(rule.model_copy(update={"id": f"{key}:{rule.id}"}) for rule in artifact.rules)
    result.rules.sort(key=lambda rule: rule.id)
    result.evidence_ids = sorted({inventory[key].evidence_id for rule in result.rules for key in rule.clause_ids}, key=str)
    result.diagnostics = {**(updated.diagnostics if batch else {}),
                          "clauses_total": len(clauses), "unrouted": sum(not clause.candidates for clause in clauses),
                          "rules_saved": len(result.rules)}
    return result
