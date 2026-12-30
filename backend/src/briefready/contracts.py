"""Typed business records. PostgreSQL, not LangGraph state, will own these facts."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from briefready.client_input import ClientText
from briefready.question_forms import QuestionFormSchema


class Record(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SpokenAnswer(BaseModel):
    session_id: UUID
    recognized_text: ClientText = Field(min_length=1, max_length=30000)


class ConversationDoubtProof(BaseModel):
    session_id: UUID
    doubt_id: UUID


class ProjectStatus(StrEnum):
    DRAFT = "draft"
    EXTRACTING = "extracting"
    CLARIFYING_PRIMARY = "clarifying_primary"
    INITIAL_BRIEF = "initial_brief"
    CLARIFYING_SECONDARY = "clarifying_secondary"
    REVIEW = "review"
    REVIEWED_DRAFT = "reviewed_draft"
    FINALIZED_DRAFT = "finalized_draft"
    FINALIZED = "finalized"


class RequirementStatus(StrEnum):
    CONFIRMED = "confirmed"
    UNCLEAR = "unclear"
    MISSING = "missing"


class RequirementOrigin(StrEnum):
    EXPLICIT = "explicit_requirement"
    CANDIDATE_GAP = "candidate_gap"


class DecisionState(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    DEFERRED = "deferred"


class DecisionOwner(StrEnum):
    CLIENT = "client"
    FREELANCER = "freelancer"
    JOINT = "joint"


class QuestionPhase(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"


class QuestionState(StrEnum):
    OPEN = "open"
    ANSWERED = "answered"
    DEFERRED = "deferred"


class ValidationOutcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class Project(Record):
    id: UUID
    status: ProjectStatus
    version: int = Field(ge=1)
    secondary_rounds_used: int = Field(default=0, ge=0)
    secondary_questions_asked: int = Field(default=0, ge=0)
    secondary_stopped: bool = False
    created_at: datetime
    updated_at: datetime


class Source(Record):
    id: UUID
    project_id: UUID
    raw_text: str = Field(min_length=1)
    kind: str = "original"
    created_at: datetime


class EvidenceSpan(Record):
    source_id: UUID | None = None
    answer_id: UUID | None = None
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote: str = Field(min_length=1)
    requirement_version: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def validate_origin_and_range(self) -> "EvidenceSpan":
        if (self.source_id is None) == (self.answer_id is None):
            raise ValueError("Evidence must reference exactly one source or answer")
        if self.end <= self.start:
            raise ValueError("Evidence end must follow start")
        return self


class Requirement(Record):
    id: UUID
    project_id: UUID
    text: str = Field(min_length=1)
    status: RequirementStatus
    origin: RequirementOrigin
    version: int = Field(ge=1)
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class Decision(Record):
    id: UUID
    project_id: UUID
    topic: str = Field(min_length=1)
    rule_id: str | None = None
    owner: DecisionOwner
    state: DecisionState
    answer: str | None = None
    version: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime


class Question(Record):
    id: UUID
    project_id: UUID
    decision_id: UUID
    prompt: str = Field(min_length=1)
    form_schema: QuestionFormSchema
    phase: QuestionPhase
    state: QuestionState
    created_at: datetime


class Answer(Record):
    id: UUID
    project_id: UUID
    question_id: UUID
    raw_text: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    created_at: datetime


class Finding(Record):
    id: UUID
    project_id: UUID
    triggering_requirement_id: UUID
    scenario: str
    rationale: str
    owner: DecisionOwner
    provisional: bool = True
    created_at: datetime


class ValidationResult(Record):
    id: UUID
    requirement_id: UUID
    characteristic: str
    outcome: ValidationOutcome
    reason: str
    created_at: datetime


class BriefVersion(Record):
    id: UUID
    project_id: UUID
    version: int = Field(ge=1)
    source_project_version: int = Field(ge=1)
    content_markdown: str
    incomplete: bool
    origin: str
    review_status: str
    created_at: datetime

