"""Translate validated symbolic workflow rules into bounded consistency checks."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from operator import eq, ge, gt, le, lt, ne
from time import monotonic, perf_counter
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from briefready.workflow_rules import (
    Compare, Expression, FieldReference, FieldSpec, GroundedRule, Junction, LiteralValue, MemberOf, Negation, Operand,
    validate_rule,
)


class ScopeCondition(BaseModel):
    rule_id: str
    applies: bool


class SolverResult(BaseModel):
    status: Literal["sat", "unsat", "unknown"]
    rule_ids: tuple[str, ...] = ()
    evidence_ids: tuple[UUID, ...] = ()
    reason: str | None = None
    conflict_kind: Literal["global", "scope_overlap"] | None = None
    scope_conditions: tuple[ScopeCondition, ...] = ()
    checked_regions: int = 0
    checks: int = 0
    duration_ms: float = 0


class SolverExecution(BaseModel):
    state: Literal["executed", "skipped", "reused", "unavailable"]
    reason: str | None = None
    checks: int = 0
    duration_ms: float = 0
    outcome: Literal["sat", "unsat", "unknown"] | None = None


def verify_constraints(rules: Iterable[GroundedRule], fields: Mapping[str, FieldSpec], evidence_ids: set[UUID],
                       *, timeout_ms: int = 1000, max_scope_regions: int = 32) -> SolverResult:
    start = perf_counter()
    checks = 0

    def result(**kwargs) -> SolverResult:
        return SolverResult(**kwargs, checks=checks, duration_ms=round((perf_counter() - start) * 1000, 3))

    active = tuple(rule for rule in rules if rule.modality == "mandatory")
    if not active:
        return result(status="sat", reason="no_mandatory_rules")
    if timeout_ms < 1 or len(active) > 128:
        return result(status="unknown", reason="budget")
    if len({rule.id for rule in active}) != len(active):
        raise ValueError("Workflow rule IDs must be unique")
    for rule in active:
        validate_rule(rule, fields, evidence_ids)
    try:
        import z3
    except ImportError:
        return result(status="unknown", reason="solver_unavailable")

    # Both solvers use a single wall-clock budget and remain isolated from other requests.
    deadline = monotonic() + min(timeout_ms, 1000) / 1000
    context = z3.Context()
    solver = z3.Solver(ctx=context)
    regions = z3.Solver(ctx=context)
    constructors = {"boolean": z3.Bool, "integer": z3.Int, "number": z3.Real, "text": z3.String}
    variables = {key: constructors[field.value_type](key, ctx=context) for key, field in fields.items()}
    comparisons = {"eq": eq, "ne": ne, "lt": lt, "le": le, "gt": gt, "ge": ge}

    def operand(node: Operand):
        if isinstance(node, FieldReference):
            return variables[node.id]
        if isinstance(node, LiteralValue):
            literal = node.value
            if isinstance(literal, bool):
                return z3.BoolVal(literal, ctx=context)
            if isinstance(literal, int):
                return z3.IntVal(literal, ctx=context)
            if isinstance(literal, float):
                return z3.RealVal(format(Decimal(str(literal)), "f"), ctx=context)
            return z3.StringVal(literal, ctx=context)
        left, right = operand(node.left), operand(node.right)
        return left + right if node.op == "add" else left - right

    def expression(node: Expression):
        if isinstance(node, Junction):
            combine = z3.And if node.kind == "and" else z3.Or
            return combine(*(expression(child) for child in node.operands))
        if isinstance(node, Negation):
            return z3.Not(expression(node.operand))
        if isinstance(node, MemberOf):
            subject = operand(node.subject)
            return z3.Or(*(subject == operand(option) for option in node.options))
        return comparisons[node.op](operand(node.left), operand(node.right))

    def references(node: Expression) -> set[UUID]:
        if isinstance(node, (Compare, MemberOf)):
            return set(node.evidence_ids)
        if isinstance(node, Negation):
            return references(node.operand)
        return set().union(*(references(child) for child in node.operands))

    labels = {}
    scopes = {}
    for rule in active:
        assertion = expression(rule.expression)
        if rule.scope is not None:
            predicate = z3.simplify(expression(rule.scope))
            key = predicate.sexpr()
            if key not in scopes:
                marker = z3.FreshBool("workflow_scope", ctx=context)
                scopes[key] = marker, rule
                solver.add(marker == predicate)
                regions.add(marker == predicate)
            assertion = z3.Implies(scopes[key][0], assertion)
        label = z3.FreshBool("workflow_rule", ctx=context)
        labels[label.get_id()] = rule
        solver.assert_and_track(assertion, label)

    def check(target, assumptions=()):
        nonlocal checks
        remaining = int((deadline - monotonic()) * 1000)
        if remaining < 1:
            return z3.unknown, "budget"
        target.set(timeout=remaining)
        checks += 1
        status = target.check(*assumptions)
        return status, target.reason_unknown() if status == z3.unknown else None

    def conflict(checked: int, signature=()) -> SolverResult:
        core = {item.get_id() for item in solver.unsat_core()}
        contradicted = [rule for key, rule in labels.items() if key in core]
        related = set().union(*(references(rule.expression) | (references(rule.scope) if rule.scope else set())
                                for rule in contradicted))
        conditions = []
        for (marker, rule), term in zip(scopes.values(), signature):
            if term.get_id() in core:
                conditions.append(ScopeCondition(rule_id=rule.id, applies=term.eq(marker)))
                related.update(references(rule.scope))
        return result(status="unsat", rule_ids=tuple(rule.id for rule in contradicted),
                            evidence_ids=tuple(sorted(related, key=str)), scope_conditions=tuple(conditions),
                            checked_regions=checked, conflict_kind="scope_overlap" if signature else "global")

    status, reason = check(solver)
    if status == z3.unsat:
        return conflict(0)
    if status == z3.unknown:
        return result(status="unknown", reason=reason)
    if not scopes:
        return result(status="sat")

    checked = 0
    while True:
        status, reason = check(regions)
        if status == z3.unsat:
            return result(status="sat", checked_regions=checked)
        if status == z3.unknown:
            return result(status="unknown", reason=reason, checked_regions=checked)
        if checked >= min(max_scope_regions, 128):
            return result(status="unknown", reason="scope_region_budget", checked_regions=checked)
        model = regions.model()
        signature = tuple(marker if z3.is_true(model.eval(marker, model_completion=True)) else z3.Not(marker)
                          for marker, _ in scopes.values())
        checked += 1
        status, reason = check(solver, signature)
        if status == z3.unsat:
            return conflict(checked, signature)
        if status == z3.unknown:
            return result(status="unknown", reason=reason, checked_regions=checked)
        regions.add(z3.Not(z3.And(*signature)))
