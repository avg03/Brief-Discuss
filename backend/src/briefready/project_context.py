"""Operation-scoped, revision-bound read projection for project evidence."""

from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from briefready.models import AnswerRecord, DecisionRecord, EvidenceRecord, ProjectRecord, QuestionRecord, RequirementRecord, SourceRecord


@dataclass(frozen=True)
class ProjectContext:
    project: ProjectRecord
    revision: int
    requirements: tuple[RequirementRecord, ...]
    sources: tuple[SourceRecord, ...]
    answers: tuple[AnswerRecord, ...]
    decisions: tuple[DecisionRecord, ...]
    questions: tuple[QuestionRecord, ...]
    evidence: dict[tuple[UUID, int], list[EvidenceRecord]]
    messages_by_id: dict[UUID, SourceRecord | AnswerRecord]
    questions_by_id: dict[UUID, QuestionRecord]
    decisions_by_id: dict[UUID, DecisionRecord]

    def origin(self, span: EvidenceRecord) -> SourceRecord | AnswerRecord | None:
        row = self.messages_by_id.get(span.source_id or span.answer_id)
        return row if isinstance(row, SourceRecord if span.source_id else AnswerRecord) else None


def load_project_context(session: Session, project_id: UUID) -> ProjectContext:
    from briefready.repository import ConflictError, NotFoundError

    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id)
                             .execution_options(populate_existing=True))
    if project is None:
        raise NotFoundError("Project not found")
    revision = project.version
    requirements = tuple(session.scalars(select(RequirementRecord).where(RequirementRecord.project_id == project_id)
                                          .order_by(RequirementRecord.created_at, RequirementRecord.id)))
    sources = tuple(session.scalars(select(SourceRecord).where(SourceRecord.project_id == project_id)
                                    .order_by(SourceRecord.created_at, SourceRecord.id)))
    answers = tuple(session.scalars(select(AnswerRecord).where(AnswerRecord.project_id == project_id)
                                    .order_by(AnswerRecord.created_at, AnswerRecord.id)))
    decisions = tuple(session.scalars(select(DecisionRecord).where(DecisionRecord.project_id == project_id)
                                      .order_by(DecisionRecord.created_at, DecisionRecord.id)))
    questions = tuple(session.scalars(select(QuestionRecord).where(QuestionRecord.project_id == project_id)
                                      .order_by(QuestionRecord.created_at, QuestionRecord.id)))
    evidence: dict[tuple[UUID, int], list[EvidenceRecord]] = defaultdict(list)
    spans = session.scalars(select(EvidenceRecord).join(RequirementRecord, RequirementRecord.id == EvidenceRecord.requirement_id)
                            .where(RequirementRecord.project_id == project_id,
                                   RequirementRecord.version == EvidenceRecord.requirement_version)
                            .order_by(EvidenceRecord.id))
    for span in spans:
        evidence[span.requirement_id, span.requirement_version].append(span)
    if session.scalar(select(ProjectRecord.version).where(ProjectRecord.id == project_id)) != revision:
        raise ConflictError("Project changed while loading evidence; refresh and retry")
    return ProjectContext(project, revision, requirements, sources, answers, decisions, questions, dict(evidence),
                          {row.id: row for row in (*sources, *answers)},
                          {row.id: row for row in questions}, {row.id: row for row in decisions})
