"""Canonical graph keys and reverse lookups for material scope changes."""

from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from hashlib import sha256
import re
from types import MappingProxyType
from typing import Literal, Mapping

import networkx as nx
from pydantic import BaseModel, ConfigDict

from briefready.capabilities import simulation_capabilities
from briefready.dependency_graph import load_dependency_graph
from briefready.extraction import decision_definitions
from briefready.models import ScopeEventRecord
from briefready.prompt_data import data_json

_POLICY_ROUTING = {
    "quotation": re.compile(r"\binspection fee\b|\brepair (?:balance|cost)\b.{0,50}\bpayment link\b", re.I),
    "appointment_booking": re.compile(r"\bqualified mechanic\b|\bscheduling conflicts?\b|\breschedul\w*\b.{0,35}\bapproval\b", re.I),
    "delivery": re.compile(r"\bdriver availability\b|\bpick[ -]?up and drop[ -]?off\b", re.I),
    "equipment_rental": re.compile(r"\brental extensions?\b|\bextend.{0,28}\brental\b|\bextension.{0,45}\breturn deadline\b", re.I),
    "inventory": re.compile(r"\bequipment\b.{0,45}\b(?:reserved by another|availability|double.booked)\b|"
                            r"\b(?:another|other) customer\b.{0,40}\b(?:reserved|booked)\b.{0,24}\bequipment\b|"
                            r"\b(?:inventory|stock) availability\b", re.I),
    "payment_refund": re.compile(r"\b(?:rental|extension|security deposit)\b.{0,55}\b(?:paid|payments?|refund\w*)\b|"
                                 r"\brefund\w*\b.{0,42}\bsecurity deposits?\b", re.I),
}


@lru_cache(maxsize=1)
def canonical_decision_aliases() -> Mapping[str, str]:
    """Keep current graph and catalog decision IDs stable for persisted records."""
    ids = {node.id for node in load_dependency_graph().nodes if node.kind == "decision"}
    ids.update(row["id"] for row in decision_definitions())
    return MappingProxyType({alias: f"decision:{key}" for key in sorted(ids)
                             for alias in (key, f"decision:{key}")})


def canonical_decision(value: str) -> str | None:
    return canonical_decision_aliases().get(value)


class WorkflowIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    capabilities: tuple[str, ...]
    primary_decision: str
    slot: str
    value_type: Literal["boolean", "integer", "text"]
    unit: str | None = None
    scenario: str
    section: str
    template_version: int = 1


@lru_cache(maxsize=1)
def workflow_identities() -> tuple[WorkflowIdentity, ...]:
    """Register the canonical identity of each authored workflow."""
    workflows = (
        WorkflowIdentity(id="quotation", capabilities=("quotation_approval", "inspection_pricing", "inspection_fee"), primary_decision="inspection_quote_workflow",
                         slot="approval_required", value_type="boolean", scenario="approve_quote", section="pricing"),
        WorkflowIdentity(id="payment_refund", capabilities=("payments", "checkout"), primary_decision="refund_policy",
                         slot="refund_allowed", value_type="boolean", scenario="refund_after_payment", section="payment"),
        WorkflowIdentity(id="appointment_booking", capabilities=("booking", "scheduled_services"),
                         primary_decision="booking_capacity", slot="capacity", value_type="integer", unit="bookings",
                         scenario="concurrent_booking", section="booking"),
        WorkflowIdentity(id="checkout", capabilities=("checkout", "online_ordering"), primary_decision="payment_method",
                         slot="payment_method", value_type="text", scenario="submit_order", section="ordering"),
        WorkflowIdentity(id="inventory", capabilities=("inventory_tracking", "product_variants"),
                         primary_decision="stock_record_owner", slot="record_owner", value_type="text",
                         scenario="stock_unavailable", section="inventory"),
        WorkflowIdentity(id="delivery", capabilities=("delivery",), primary_decision="delivery_regions",
                         slot="service_area", value_type="text", scenario="address_outside_area", section="fulfilment"),
        WorkflowIdentity(id="subscription", capabilities=("paid_subscription",), primary_decision="paid_plan_validity",
                         slot="auto_renew", value_type="boolean", scenario="automatic_renewal", section="payment"),
        WorkflowIdentity(id="equipment_rental", capabilities=("equipment_rental",), primary_decision="rental_late_return",
                         slot="late_fee_applies", value_type="boolean", scenario="late_return", section="booking"),
        WorkflowIdentity(id="production_management", capabilities=("production_management",),
                         primary_decision="production_handoff", slot="handoff_signoff_required", value_type="boolean",
                         scenario="handoff_with_signoff", section="fulfilment"),
    )
    capabilities = {node.id for node in load_dependency_graph().nodes if node.kind == "capability"}
    if len({workflow.id for workflow in workflows}) != len(workflows) or any(
        not set(workflow.capabilities) <= capabilities or canonical_decision(workflow.primary_decision) is None
        for workflow in workflows
    ):
        raise ValueError("Workflow registry contains duplicate IDs or unknown references")
    return workflows


def shortlist_workflows(statement: str, evidence: list[str], *, active_capabilities: Iterable[str] = (),
                        decision_ids: Iterable[str] = ()) -> tuple[str, ...]:
    """Provide candidates to the compiler without making a scope or evidence decision."""
    discovered, excluded = simulation_capabilities(statement, evidence, load_dependency_graph())
    decisions = {canonical_decision(key) for key in decision_ids}
    context = set(active_capabilities)
    matches: list[tuple[int, str]] = []
    for workflow in workflow_identities():
        capabilities = set(workflow.capabilities)
        if capabilities <= excluded:
            continue
        direct = f"decision:{workflow.primary_decision}" in decisions
        policy = _POLICY_ROUTING.get(workflow.id)
        policy_match = policy is not None and any(policy.search(text) for text in evidence)
        supported = capabilities & (discovered - excluded)
        if direct or supported or policy_match:
            weight = 4 * direct + 3 * policy_match + 2 * len(supported) + len(capabilities & (context - excluded))
            matches.append((weight, workflow.id))
    return tuple(key for _, key in sorted(matches, key=lambda item: (-item[0], item[1])))


class DependencyIndex:
    """Map each input to the artifacts that consume it."""

    def __init__(self) -> None:
        self._dependents: dict[str, set[str]] = defaultdict(set)
        self._inputs: dict[str, set[str]] = {}

    def replace_inputs(self, artifact: str, inputs: Iterable[str]) -> None:
        previous = self._inputs.get(artifact, set())
        current = set(inputs)
        for key in previous - current:
            self._dependents[key].remove(artifact)
            if not self._dependents[key]:
                del self._dependents[key]
        for key in current - previous:
            self._dependents[key].add(artifact)
        if current:
            self._inputs[artifact] = current
        else:
            self._inputs.pop(artifact, None)

    def direct(self, key: str) -> frozenset[str]:
        return frozenset(self._dependents.get(key, ()))

    def affected(self, keys: Iterable[str]) -> set[str]:
        roots = set(keys)
        reached = set(roots)
        queue = list(roots)
        while queue:
            for artifact in self._dependents.get(queue.pop(), ()):
                if artifact not in reached:
                    reached.add(artifact)
                    queue.append(artifact)
        return reached

    def fingerprint(self, artifact: str, input_versions: Mapping[str, str], *, configuration: str) -> str:
        inputs = [(key, input_versions.get(key)) for key in sorted(self._inputs.get(artifact, ()))]
        return sha256(data_json([artifact, configuration, inputs]).encode()).hexdigest()


def capability_dependencies() -> DependencyIndex:
    definition = load_dependency_graph()
    graph: nx.DiGraph = definition.network()
    keys = {node.id: f"{node.kind}:{node.id}" for node in definition.nodes}
    index = DependencyIndex()
    for node in definition.nodes:
        inputs = set(graph.predecessors(node.id)) | set(node.requires_capabilities)
        index.replace_inputs(keys[node.id], (keys[key] for key in inputs))
    section_inputs: dict[str, set[str]] = defaultdict(set)
    for workflow in workflow_identities():
        workflow_key = f"workflow:{workflow.id}"
        slot_key = f"slot:{workflow.id}.{workflow.slot}"
        scenario_key = f"scenario:{workflow.id}.{workflow.scenario}"
        index.replace_inputs(workflow_key, (keys[key] for key in workflow.capabilities))
        index.replace_inputs(slot_key, [workflow_key, f"decision:{workflow.primary_decision}"])
        index.replace_inputs(scenario_key, [slot_key])
        section_inputs[f"brief_section:{workflow.section}"].add(scenario_key)
    for section, inputs in section_inputs.items():
        index.replace_inputs(section, inputs)
    return index


def affected_scope(event: ScopeEventRecord, index: DependencyIndex) -> set[str]:
    changes = event.changes
    return index.affected([
        *changes["old_keys"],
        *changes["new_keys"],
        *(f"requirement:{key}" for key in changes["requirement_versions"]),
    ])
