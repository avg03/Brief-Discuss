"""Load the versioned, authored workflow template catalog."""

from functools import lru_cache
from importlib.resources import files

from pydantic import Field, model_validator

from briefready.scope_dependencies import workflow_identities
from briefready.workflow_rules import FieldSpec, RuleModel, Scalar, _compatible, _literal_type


class Transition(RuleModel):
    from_state: str
    to_state: str
    actor: str
    event: str
    guards: dict[str, Scalar] = Field(default_factory=dict)
    effects: dict[str, Scalar] = Field(default_factory=dict)


class WorkflowTemplate(RuleModel):
    id: str
    version: int = Field(ge=1)
    initial: str
    terminal: tuple[str, ...] = Field(min_length=1)
    actors: tuple[str, ...] = Field(min_length=1)
    fields: tuple[FieldSpec, ...] = Field(min_length=1)
    scenarios: tuple[str, ...] = Field(min_length=1)
    prerequisites: tuple[str, ...] = ()
    transitions: tuple[Transition, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_references(self) -> "WorkflowTemplate":
        fields = {field.id: field for field in self.fields}
        if len(fields) != len(self.fields) or any(not key.startswith(f"{self.id}.") for key in fields):
            raise ValueError("Workflow fields must be unique and qualified by template ID")
        sources = {transition.from_state for transition in self.transitions}
        targets = {transition.to_state for transition in self.transitions}
        if self.initial not in sources or set(self.terminal) & sources or not set(self.terminal) <= targets:
            raise ValueError("Invalid initial or terminal workflow state")
        operations = {(edge.from_state, edge.actor, edge.event) for edge in self.transitions}
        if len(operations) != len(self.transitions):
            raise ValueError("Duplicate workflow event for a state and actor")
        for edge in self.transitions:
            if edge.actor not in self.actors:
                raise ValueError("Unknown workflow actor")
            for key, value in (*edge.guards.items(), *edge.effects.items()):
                if key not in fields or not _compatible(fields[key].value_type, _literal_type(value)):
                    raise ValueError("Workflow transition has an unknown or incompatible field")
            if any(fields[key].source != "runtime" for key in edge.effects):
                raise ValueError("Workflow effects must target runtime fields")
        return self


class TemplateCatalog(RuleModel):
    version: int = Field(ge=1)
    templates: tuple[WorkflowTemplate, ...]

    @model_validator(mode="after")
    def validate_registry(self) -> "TemplateCatalog":
        ids = {template.id for template in self.templates}
        identities = {entry.id: entry for entry in workflow_identities()}
        if len(ids) != len(self.templates) or ids != identities.keys():
            raise ValueError("The workflow catalog must cover the canonical registry")
        for template in self.templates:
            identity = identities[template.id]
            slot = next((spec for spec in template.fields if spec.id == f"{template.id}.{identity.slot}"), None)
            if (template.version != identity.template_version or not set(template.prerequisites) <= ids - {template.id}
                    or identity.scenario not in template.scenarios or slot is None or slot.source != "policy"
                    or slot.value_type != identity.value_type or slot.unit != identity.unit):
                raise ValueError("Workflow template disagrees with its canonical identity")
        return self


@lru_cache(maxsize=1)
def load_workflow_templates() -> TemplateCatalog:
    raw = files("briefready.domain").joinpath("workflows.v1.json").read_text(encoding="utf-8")
    return TemplateCatalog.model_validate_json(raw)
