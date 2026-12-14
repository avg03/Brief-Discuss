"""Versioned business information slots for the initial client dialogue."""

import json
from functools import lru_cache
from importlib.resources import files
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from briefready.planner import load_domain_rules

DOMAINS = frozenset({"business", "ecommerce", "services", "membership", "fitness", "portfolio",
                     "food", "education", "professional", "nonprofit", "informational"})
CAPABILITIES = frozenset({"catalog", "checkout", "booking", "membership", "portfolio", "enquiries",
                          "accounts", "inventory", "fulfilment", "cms", "notifications", "registration"})
PRIMARY_DECISION_PREFIX = "primary_slot:"


class Slot(BaseModel):
    id: str
    description: str
    value_type: Literal["text", "list"] = "text"
    importance: int = Field(ge=1, le=5)
    required_for_simulation: bool = False
    capabilities: list[str] = Field(default_factory=list)
    resolution: str
    positive_examples: list[str] = Field(default_factory=list)
    boundary_examples: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)


class SlotRegistry(BaseModel):
    version: int = Field(ge=1)
    slots: list[Slot]

    @model_validator(mode="after")
    def validate_registry(self) -> "SlotRegistry":
        if len(self.by_id) != len(self.slots):
            raise ValueError("Duplicate slot IDs")
        decisions = {rule.id for rule in load_domain_rules().decisions}
        for slot in self.slots:
            if not set(slot.capabilities) <= CAPABILITIES or not set(slot.decisions) <= decisions:
                raise ValueError(f"Invalid registry references for {slot.id}")
        return self

    @property
    def by_id(self) -> dict[str, Slot]:
        return {slot.id: slot for slot in self.slots}


@lru_cache(maxsize=1)
def load_slots() -> SlotRegistry:
    path = files("briefready.domain").joinpath("primary-slots.v1.json")
    return SlotRegistry.model_validate(json.loads(path.read_text(encoding="utf-8")))


class QuestionTarget(BaseModel):
    slot: str
    effectiveness: float = Field(gt=0, le=1)


class PrimaryQuestion(BaseModel):
    id: str
    prompt: str | None = None
    decision: str | None = None
    domains: list[str] = Field(default_factory=lambda: ["all"], min_length=1)
    excludes_domains: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    any_capability: list[str] = Field(default_factory=list)
    excludes: list[str] = Field(default_factory=list)
    requires_modes: list[Literal["product", "service", "hybrid", "general"]] = Field(default_factory=list)
    excludes_modes: list[Literal["product", "service", "hybrid", "general"]] = Field(default_factory=list)
    prerequisites: list[str] = Field(default_factory=list)
    targets: list[QuestionTarget] = Field(min_length=1)
    priority: float = Field(default=0.8, gt=0, le=1)
    effort: float = Field(default=1, ge=0.5, le=3)
    max_asks: Literal[1] = 1
    group: str = Field(min_length=1)
    resolution_aspects: dict[str, str] = Field(default_factory=dict)


class QuestionBank(BaseModel):
    version: int = Field(ge=1)
    questions: list[PrimaryQuestion]

    @model_validator(mode="after")
    def validate_questions(self) -> "QuestionBank":
        slots = load_slots().by_id
        rules = {rule.id: rule for rule in load_domain_rules().decisions}
        ids, applicability = set(), set()
        for question in self.questions:
            targets = {target.slot for target in question.targets}
            gates = {*question.requires, *question.any_capability, *question.excludes}
            if question.id in ids or len(targets) != len(question.targets):
                raise ValueError(f"Duplicate question or targets for {question.id}")
            ids.add(question.id)
            if not (question.prompt or question.decision) or (question.decision and question.decision not in rules):
                raise ValueError(f"Missing question wording for {question.id}")
            if not (targets | set(question.prerequisites)) <= slots.keys() or not gates <= CAPABILITIES:
                raise ValueError(f"Invalid question references for {question.id}")
            incompatible = set(question.excludes)
            if (not set(question.domains) <= DOMAINS | {"all"}
                    or not set(question.excludes_domains) <= DOMAINS
                    or set(question.excludes_domains) & set(question.domains)
                    or set(question.requires_modes) & set(question.excludes_modes)
                    or targets.intersection(question.prerequisites)
                    or incompatible.intersection(question.requires)
                    or (question.any_capability and set(question.any_capability) <= incompatible)
                    or any(slots[target].capabilities and set(slots[target].capabilities) <= incompatible
                           for target in targets)):
                raise ValueError(f"Unreachable question {question.id}")
            signature = tuple(frozenset(field) for field in (targets, question.domains, question.excludes_domains,
                              question.requires, question.any_capability, question.excludes,
                              question.requires_modes, question.excludes_modes, question.prerequisites))
            if signature in applicability:
                raise ValueError(f"Overlapping question coverage for {question.id}")
            applicability.add(signature)
        reachable: set[str] = set()
        pending = self.questions
        while pending:
            ready = [question for question in pending if set(question.prerequisites) <= reachable]
            if not ready:
                raise ValueError("Unreachable question prerequisites")
            reachable.update(target.slot for question in ready for target in question.targets)
            pending = [question for question in pending if question not in ready]
        if any(slot.required_for_simulation and slot.id not in reachable for slot in slots.values()):
            raise ValueError("An essential slot has no question")
        return self


@lru_cache(maxsize=1)
def load_questions() -> QuestionBank:
    path = files("briefready.domain").joinpath("primary-questions.v1.json")
    return QuestionBank.model_validate_json(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def primary_decision_aspects() -> dict[str, dict[str, str]]:
    return {PRIMARY_DECISION_PREFIX + question.id: question.resolution_aspects
            for question in load_questions().questions if question.resolution_aspects}
