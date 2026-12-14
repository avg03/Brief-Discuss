"""Validated domain DAG; traversal discovers decisions, never approved scope."""

import hashlib
import json
import re
from functools import lru_cache
from importlib.resources import files
from typing import Literal

import networkx as nx
from pydantic import BaseModel, Field, model_validator


class DecisionImpact(BaseModel):
    scope: int = Field(default=3, ge=1, le=5)
    implementation: int = Field(default=3, ge=1, le=5)
    timeline: int = Field(default=3, ge=1, le=5)
    operational: int = Field(default=3, ge=1, le=5)
    rework: int = Field(default=3, ge=1, le=5)
    business: int = Field(default=3, ge=1, le=5)
    answering_effort: int = Field(default=2, ge=1, le=5)


class GraphNode(BaseModel):
    id: str
    kind: Literal["capability", "module", "decision"]
    label: str
    question: str = ""
    owner: Literal["client", "joint", "freelancer"] = "client"
    severity: Literal["high", "medium", "low"] = "medium"
    scenario: Literal["happy", "alternate", "failure", "boundary", "operational"] = "happy"
    answer_rule: str | None = None
    answer_values: list[str] = Field(default_factory=list)
    excludes_any: list[str] = Field(default_factory=list)
    category: str = ""
    capability: str | None = None
    review_dimension: str = "business_rules"
    description: str = ""
    aliases: list[str] = Field(default_factory=list)
    positive_examples: list[str] = Field(default_factory=list)
    negative_examples: list[str] = Field(default_factory=list)
    requires_capabilities: list[str] = Field(default_factory=list)
    resolution_values: list[str] = Field(default_factory=list)
    resolution_criteria: str = ""
    resolution_patterns: list[str] = Field(default_factory=list)
    reason: str = ""
    tasks: list[str] = Field(default_factory=list)
    scenario_details: list[str] = Field(default_factory=list)
    source: str | None = None
    impact: DecisionImpact = Field(default_factory=DecisionImpact)
    critical: bool = False


class GraphDefinition(BaseModel):
    version: int = Field(ge=1)
    nodes: list[GraphNode]
    edges: list[tuple[str, str]]

    @model_validator(mode="after")
    def validate_graph(self) -> "GraphDefinition":
        ids = {node.id for node in self.nodes}
        if len(ids) != len(self.nodes):
            raise ValueError("Duplicate graph node ID")
        if len(self.edges) != len(set(self.edges)):
            raise ValueError("Duplicate graph edge")
        if any(left not in ids or right not in ids for left, right in self.edges):
            raise ValueError("Unknown graph edge endpoint")
        graph = self.network()
        if not nx.is_directed_acyclic_graph(graph):
            raise ValueError("Dependency graph must be acyclic")
        by_id = {node.id: node for node in self.nodes}
        for node in self.nodes:
            if node.kind == "capability" and graph.in_degree(node.id):
                raise ValueError("Capabilities must be graph roots")
            if node.kind != "capability" and not graph.in_degree(node.id):
                raise ValueError("Non-capability node requires a parent")
            if node.kind == "decision" and not node.question.strip():
                raise ValueError("Decision requires a question")
            if any(key not in by_id or by_id[key].kind != "capability" for key in node.requires_capabilities):
                raise ValueError("Unknown required capability")
            if self.version >= 3 and node.kind == "capability" and not (
                node.category and node.description and node.aliases and node.positive_examples and node.negative_examples
            ):
                raise ValueError("Capability metadata is incomplete")
            if self.version >= 3 and node.kind == "decision" and not (
                node.category and node.description and node.resolution_values and node.resolution_criteria
                and node.reason and node.tasks and node.scenario_details
            ):
                raise ValueError("Decision metadata is incomplete")
            if self.version >= 3 and node.kind == "decision" and not (
                node.capability in nx.ancestors(graph, node.id) and by_id[node.capability].kind == "capability"
            ):
                raise ValueError("Decision must identify its triggering capability")
            for pattern in node.resolution_patterns:
                re.compile(pattern)
            if bool(node.answer_rule) != bool(node.answer_values):
                raise ValueError("Answer guard requires rule and values")
            if node.answer_rule and (
                node.answer_rule not in ids or by_id[node.answer_rule].kind != "decision"
                or node.answer_rule not in nx.ancestors(graph, node.id)
            ):
                raise ValueError("Answer guard must reference an ancestor decision")
        return self

    def network(self) -> nx.DiGraph:
        graph = nx.DiGraph()
        graph.add_nodes_from(node.id for node in self.nodes)
        graph.add_edges_from(self.edges)
        return graph


@lru_cache(maxsize=3)
def load_dependency_graph(version: Literal[2, 3, 4] = 4) -> GraphDefinition:
    payload = files("briefready.domain").joinpath(f"freelancer.v{version}.json").read_text(encoding="utf-8")
    if version == 4:
        additions = json.loads(payload)
        baseline = load_dependency_graph(3).model_dump(mode="json")
        baseline["version"] = version
        baseline["nodes"].extend(additions["nodes"])
        baseline["edges"].extend(additions["edges"])
        checkout = next(node for node in baseline["nodes"] if node["id"] == "checkout")
        checkout["aliases"].extend(additions["checkout_aliases"])
        for node_id, aliases in additions.get("additional_aliases", {}).items():
            node = next(node for node in baseline["nodes"] if node["id"] == node_id)
            node["aliases"].extend(aliases)
        return GraphDefinition.model_validate(baseline)
    return _parse_graph(payload)


@lru_cache(maxsize=4)
def _parse_graph(payload: str) -> GraphDefinition:
    return GraphDefinition.model_validate_json(payload)


def graph_fingerprint(version: Literal[2, 3, 4] = 4) -> str:
    definition = load_dependency_graph(version)
    return hashlib.sha256(definition.model_dump_json().encode()).hexdigest()


def answer_value(rule_id: str, answer: str) -> str | None:
    """Conservative allowlist: compound, uncertain and unfamiliar answers stay unknown."""
    value = " ".join(answer.casefold().strip().rstrip(".!?").split())
    if rule_id == "payment_method":
        if value in {"stripe", "paypal", "online payment", "online payments", "credit card", "card", "upi"}:
            return "online"
        if value in {"cash on delivery", "cod", "cash only"}:
            return "cod"
    return None


def coverage_answer_value(rule_id: str, statements: list[str]) -> str | None:
    """Read only explicit supported payment phrases; mixed/uncertain values stay unknown."""
    values: set[str] = set()
    for statement in statements:
        if re.search(r"\b(no|not|never|maybe|might|probably|unless|except)\b|\?", statement, re.I):
            return None
        exact = answer_value(rule_id, statement)
        if exact:
            values.add(exact)
        if rule_id == "payment_method":
            if re.search(r"\b(?:use|accept|pay (?:by|with|via)) (?:the )?(?:Stripe|PayPal|credit cards?|cards?|UPI)\b", statement, re.I):
                values.add("online")
            if re.search(r"\bcash on delivery\b", statement, re.I):
                values.add("cod")
    return next(iter(values)) if len(values) == 1 else None


class GraphDecision(BaseModel):
    state: str
    value: str | None = None


class GraphVisit(BaseModel):
    node: GraphNode
    path: list[str]
    blocked_by: list[str] = Field(default_factory=list)


def traverse(
    capabilities: set[str], decisions: dict[str, GraphDecision],
    definition: GraphDefinition | None = None,
) -> list[GraphVisit]:
    definition = definition or load_dependency_graph()
    graph = definition.network()
    by_id = {node.id: node for node in definition.nodes}
    visits: dict[str, GraphVisit] = {}
    # NetworkX topological traversal guarantees prerequisites are inspected first.
    for node_id in nx.lexicographical_topological_sort(graph):
        node = by_id[node_id]
        if set(node.excludes_any).intersection(capabilities):
            continue
        if not set(node.requires_capabilities) <= capabilities:
            continue
        if node.kind == "capability":
            if node_id in capabilities and f"exclude:{node_id}" not in capabilities:
                visits[node_id] = GraphVisit(node=node, path=[node_id])
            continue
        parents = sorted(graph.predecessors(node_id))
        if any(parent not in visits for parent in parents):
            continue
        blocked = set().union(*(set(visits[parent].blocked_by) for parent in parents))
        for parent in parents:
            if by_id[parent].kind == "decision" and decisions.get(parent, GraphDecision(state="open")).state != "answered":
                blocked.add(parent)
        if node.answer_rule:
            decision = decisions.get(node.answer_rule)
            if decision and decision.state == "answered" and decision.value is not None:
                if decision.value not in node.answer_values:
                    continue
            else:
                blocked.add(node.answer_rule)
        # A deterministic path is retained for explanation; all parents gate activation.
        path = min((visits[parent].path for parent in parents), key=lambda value: (len(value), value))
        visits[node_id] = GraphVisit(node=node, path=[*path, node_id], blocked_by=sorted(blocked))
    return list(visits.values())


def normalized_question(question: str) -> str:
    return " ".join(re.findall(r"\w+", question.casefold()))
