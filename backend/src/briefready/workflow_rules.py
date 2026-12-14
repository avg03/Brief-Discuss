"""Typed, evidence-addressable predicates shared by the workflow compiler and simulator."""

from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from enum import StrEnum
from math import isfinite
from operator import eq, ge, gt, le, lt, ne
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr


Scalar = StrictBool | StrictInt | StrictFloat | StrictStr
ValueType = Literal["boolean", "integer", "number", "text"]
Comparison = Literal["eq", "ne", "lt", "le", "gt", "ge"]


class RuleModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FieldSpec(RuleModel):
    id: str
    source: Literal["policy", "runtime"]
    value_type: ValueType
    unit: str | None = None
    description: str = ""


class FieldReference(RuleModel):
    kind: Literal["field"]
    id: str


class LiteralValue(RuleModel):
    kind: Literal["literal"]
    value: Scalar
    unit: str | None = None


class Arithmetic(RuleModel):
    kind: Literal["arithmetic"]
    op: Literal["add", "subtract"]
    left: "Operand"
    right: "Operand"


Operand = Annotated[FieldReference | LiteralValue | Arithmetic, Field(discriminator="kind")]


class Compare(RuleModel):
    kind: Literal["compare"]
    op: Comparison
    left: Operand
    right: Operand
    evidence_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)


class MemberOf(RuleModel):
    kind: Literal["membership"]
    subject: Operand
    options: tuple[LiteralValue, ...] = Field(min_length=1, max_length=16)
    evidence_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)


class Junction(RuleModel):
    kind: Literal["and", "or"]
    operands: tuple["Expression", ...] = Field(min_length=2, max_length=8)


class Negation(RuleModel):
    kind: Literal["not"]
    operand: "Expression"


Expression = Annotated[Compare | MemberOf | Junction | Negation, Field(discriminator="kind")]


class GroundedRule(RuleModel):
    id: str
    workflow_id: str
    clause_ids: tuple[str, ...] = Field(min_length=1, max_length=16)
    expression: Expression
    modality: Literal["mandatory", "preference"]
    scope: Expression | None = None


Arithmetic.model_rebuild()
Junction.model_rebuild()
Negation.model_rebuild()


class Truth(StrEnum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


def _literal_type(value: Scalar | Decimal) -> ValueType:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("Workflow numbers must be finite")
        return "number"
    if isinstance(value, Decimal):
        return "number"
    return "text"


def _compatible(left: ValueType, right: ValueType) -> bool:
    return left == right or {left, right} == {"integer", "number"}


def conjunction_terms(expression: Expression) -> Iterator[Expression]:
    if isinstance(expression, Junction) and expression.kind == "and":
        for operand in expression.operands:
            yield from conjunction_terms(operand)
    else:
        yield expression


def referenced_fields(expression: Expression) -> set[str]:
    pending: list[Expression | Operand] = [expression]
    fields = set()
    while pending:
        node = pending.pop()
        if isinstance(node, FieldReference):
            fields.add(node.id)
        elif isinstance(node, (Compare, Arithmetic)):
            pending.extend((node.left, node.right))
        elif isinstance(node, MemberOf):
            pending.append(node.subject)
        elif isinstance(node, Negation):
            pending.append(node.operand)
        elif isinstance(node, Junction):
            pending.extend(node.operands)
    return fields


def mandatory_comparisons(rules: Iterable[GroundedRule]) -> Iterator[Compare]:
    """Return direct assertions inside unconditional, mandatory conjunctions."""
    for rule in rules:
        if rule.modality == "mandatory" and rule.scope is None:
            yield from (term for term in conjunction_terms(rule.expression) if isinstance(term, Compare))


def validate_rule(rule: GroundedRule, fields: Mapping[str, FieldSpec], evidence_ids: set[UUID]) -> None:
    """Fence evidence, types, units, and rule size before interpretation or solving."""
    budget = 96

    def visit(depth: int) -> None:
        nonlocal budget
        budget -= 1
        if depth > 12 or budget < 0:
            raise ValueError("Workflow expression exceeds its size budget")

    def operand_type(operand: Operand, depth: int) -> tuple[ValueType, str | None]:
        visit(depth)
        if isinstance(operand, FieldReference):
            field = fields.get(operand.id)
            if field is None:
                raise ValueError(f"Unknown workflow field: {operand.id}")
            return field.value_type, field.unit
        if isinstance(operand, LiteralValue):
            return _literal_type(operand.value), operand.unit
        left, left_unit = operand_type(operand.left, depth + 1)
        right, right_unit = operand_type(operand.right, depth + 1)
        if left not in {"integer", "number"} or right not in {"integer", "number"} or left_unit != right_unit:
            raise ValueError("Arithmetic requires numeric inputs with matching units")
        return ("number" if "number" in (left, right) else "integer"), left_unit

    def validate(expression: Expression, depth: int) -> None:
        visit(depth)
        if isinstance(expression, Junction):
            for operand in expression.operands:
                validate(operand, depth + 1)
            return
        if isinstance(expression, Negation):
            validate(expression.operand, depth + 1)
            return
        if not set(expression.evidence_ids) <= evidence_ids:
            raise ValueError("Workflow predicate cites evidence outside its source clauses")
        left, left_unit = operand_type(expression.left if isinstance(expression, Compare) else expression.subject, depth + 1)
        others = (expression.right,) if isinstance(expression, Compare) else expression.options
        for other in others:
            right, right_unit = operand_type(other, depth + 1)
            if not _compatible(left, right) or left_unit != right_unit:
                raise ValueError("Workflow operand types or units do not match")
        if isinstance(expression, Compare) and expression.op not in {"eq", "ne"} and left not in {"integer", "number"}:
            raise ValueError("Ordered comparisons require numeric inputs")

    validate(rule.expression, 0)
    if rule.scope is not None:
        validate(rule.scope, 0)


def evaluate(expression: Expression, values: Mapping[str, Scalar]) -> Truth:
    def value(operand: Operand) -> Scalar | Decimal | None:
        if isinstance(operand, FieldReference):
            result = values.get(operand.id)
        elif isinstance(operand, LiteralValue):
            result = operand.value
        else:
            left, right = value(operand.left), value(operand.right)
            if left is None or right is None or {_literal_type(left), _literal_type(right)} - {"integer", "number"}:
                return None
            return left + right if operand.op == "add" else left - right
        return Decimal(str(result)) if isinstance(result, float) and isfinite(result) else (
            None if isinstance(result, float) else result)

    if isinstance(expression, Junction):
        decisive = Truth.FALSE if expression.kind == "and" else Truth.TRUE
        neutral = Truth.TRUE if expression.kind == "and" else Truth.FALSE
        result = neutral
        for operand in expression.operands:
            outcome = evaluate(operand, values)
            if outcome == decisive:
                return decisive
            if outcome == Truth.UNKNOWN:
                result = Truth.UNKNOWN
        return result
    if isinstance(expression, Negation):
        return {Truth.TRUE: Truth.FALSE, Truth.FALSE: Truth.TRUE, Truth.UNKNOWN: Truth.UNKNOWN}[
            evaluate(expression.operand, values)]
    if isinstance(expression, MemberOf):
        subject = value(expression.subject)
        if subject is None or not _compatible(_literal_type(subject), _literal_type(expression.options[0].value)):
            return Truth.UNKNOWN
        return Truth.TRUE if any(subject == value(option) for option in expression.options) else Truth.FALSE
    left, right = value(expression.left), value(expression.right)
    if left is None or right is None or not _compatible(_literal_type(left), _literal_type(right)):
        return Truth.UNKNOWN
    comparison = {"eq": eq, "ne": ne, "lt": lt, "le": le, "gt": gt, "ge": ge}
    return Truth.TRUE if comparison[expression.op](left, right) else Truth.FALSE
