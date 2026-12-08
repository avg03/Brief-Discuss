"""Deterministic question eligibility, independent of model routing."""

import json
import re
import networkx as nx
from importlib.resources import files

from pydantic import BaseModel, Field, model_validator

from briefready.question_forms import QuestionFormSchema


class DecisionRule(BaseModel):
    id: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    owner: str
    priority: int = Field(default=50, ge=0, le=100)  # Historical catalogs only; not used for selection.
    requires_all: list[str]
    requires_any: list[str]
    excludes_any: list[str]
    after_answered: list[str]
    form: QuestionFormSchema = Field(default_factory=QuestionFormSchema)
    groups: list[str] = Field(default_factory=lambda: ["scope_content"], min_length=1)
    keywords: list[str] = Field(default_factory=list)
    impact: float = Field(default=0.5, ge=0, le=1)
    burden: float = Field(default=0.3, ge=0, le=1)
    critical: bool = False
    core: bool = True
    resolution_guidance: str = "An explicit complete answer, not just a related mention."
    variants: dict[str, str] = Field(default_factory=dict)
    coverage_patterns: list[str] = Field(default_factory=list)
    profile: bool = False
    profile_order: int = Field(default=0, ge=0)
    brief_label: str | None = None
    brief_section: str = "Project Scope"


class ScoreWeights(BaseModel):
    relevance: float = Field(default=0.30, ge=0, le=1)
    uncertainty: float = Field(default=0.16, ge=0, le=1)
    impact: float = Field(default=0.25, ge=0, le=1)
    dependency_value: float = Field(default=0.12, ge=0, le=1)
    coverage_gain: float = Field(default=0.17, ge=0, le=1)
    burden: float = Field(default=0.08, ge=0, le=1)
    redundancy: float = Field(default=0.12, ge=0, le=1)


class SimulationQuestionWeights(BaseModel):
    importance: float = Field(default=0.35, ge=0, le=1)
    information_gain: float = Field(default=0.30, ge=0, le=1)
    scope_impact: float = Field(default=0.20, ge=0, le=1)
    business_relevance: float = Field(default=0.15, ge=0, le=1)


class PrimaryPolicy(BaseModel):
    max_questions: int = Field(default=12, ge=1, le=30)
    max_profile_questions: int = Field(default=6, ge=0, le=6)
    group_size: int = Field(default=3, ge=1, le=3)
    minimum_score: float = Field(default=0.20, ge=0, le=1)
    weights: ScoreWeights = Field(default_factory=ScoreWeights)
    simulation_weights: SimulationQuestionWeights = Field(default_factory=SimulationQuestionWeights)


class DomainRules(BaseModel):
    version: int = Field(ge=1)
    decisions: list[DecisionRule]
    groups: dict[str, str] = Field(default_factory=dict)
    policy: PrimaryPolicy = Field(default_factory=PrimaryPolicy)

    @model_validator(mode="after")
    def validate_references(self) -> "DomainRules":
        ids = [rule.id for rule in self.decisions]
        if len(ids) != len(set(ids)):
            raise ValueError("Domain decision IDs must be unique")
        known = set(ids)
        graph = nx.DiGraph()
        graph.add_nodes_from(ids)
        for rule in self.decisions:
            if not set(rule.after_answered) <= known:
                raise ValueError(f"Unknown dependency for {rule.id}")
            if rule.id in rule.after_answered:
                raise ValueError(f"Self dependency for {rule.id}")
            if self.groups and not set(rule.groups) <= set(self.groups):
                raise ValueError("Unknown catalog group")
            if len(set(rule.groups)) != len(rule.groups):
                raise ValueError("Duplicate catalog group")
            graph.add_edges_from((parent, rule.id) for parent in rule.after_answered)
            for pattern in rule.coverage_patterns:
                re.compile(pattern)
        if not nx.is_directed_acyclic_graph(graph):
            raise ValueError("Catalog dependencies must be acyclic")
        return self


def load_domain_rules() -> DomainRules:
    path = files("briefready.domain").joinpath("decisions.v4.json")
    return DomainRules.model_validate(json.loads(path.read_text(encoding="utf-8")))


def compact_catalog() -> list[dict[str, str]]:
    return [{"id": rule.id, "decision": rule.prompt, "resolved_only_when": rule.resolution_guidance}
            for rule in load_domain_rules().decisions]


def eligible_questions(
    rules: DomainRules,
    *,
    capabilities: set[str],
    answered: set[str],
    deferred: set[str] | None = None,
    already_open: set[str] | None = None,
) -> list[DecisionRule]:
    """Return client/joint decisions that are active and not already handled."""
    from briefready.question_scoring import exclusion

    candidates = [rule for rule in rules.decisions if exclusion(
        rule, capabilities, answered, deferred or set(), already_open or set()) is None]
    return sorted(candidates, key=lambda rule: rule.id)


def next_group(eligible: list[DecisionRule], *, max_questions: int = 3) -> list[DecisionRule]:
    """Group a few independent decisions; later dependent ones wait for replanning."""
    if max_questions < 1:
        raise ValueError("max_questions must be positive")
    selected: list[DecisionRule] = []
    for rule in eligible:
        if any(rule.id in other.after_answered or other.id in rule.after_answered for other in selected):
            continue
        selected.append(rule)
        if len(selected) == max_questions:
            break
    return selected

