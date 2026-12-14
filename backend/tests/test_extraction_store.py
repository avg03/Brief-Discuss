import pytest
from sqlalchemy import create_engine, select

from briefready.db import Base, session_scope
from briefready.extraction import ExtractionResult, ExtractedItem, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction
from briefready.models import EvidenceRecord, ProjectRecord, RequirementRecord
from briefready.repository import add_source, create_project
from briefready.scope_events import scope_events_after


def test_extraction_and_scope_event_commit_together() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    raw_text = "Customers can place orders online."
    result = ExtractionResult(
        objective="Enable online ordering",
        domain="e-commerce",
        items=[
            ExtractedItem(
                text="Customers can place orders online",
                status=ProposedStatus.CONFIRMED,
                evidence=TextEvidence(start=0, end=len(raw_text) - 1, quote=raw_text[:-1]),
                support_note="The source explicitly requests online orders.",
            )
        ],
    )

    with session_scope(engine) as session:
        project_id = create_project(session, "hashed-owner-token").id
        source_id = add_source(session, project_id, raw_text).id

    with pytest.raises(RuntimeError, match="rollback"):
        with session_scope(engine) as session:
            apply_extraction(session, project_id, source_id, result, expected_project_version=1)
            raise RuntimeError("rollback")

    with session_scope(engine) as session:
        assert session.get(ProjectRecord, project_id).version == 1
        assert session.scalar(select(RequirementRecord)) is None
        assert scope_events_after(session, project_id, 0) == []
        requirement_id = apply_extraction(session, project_id, source_id, result, expected_project_version=1)[0].id

    with session_scope(engine) as session:
        project = session.get(ProjectRecord, project_id)
        assert (project.draft_objective, project.draft_domain, project.version) == (
            "Enable online ordering", "e-commerce", 2,
        )
        event, = scope_events_after(session, project_id, 0)
        evidence = session.scalar(select(EvidenceRecord))
        assert event.revision == 2
        assert event.changes["requirement_versions"] == {str(requirement_id): 1}
        assert event.changes["evidence_ids"] == [str(evidence.id)]
        assert event.changes["origin_ids"] == [str(source_id)]
        assert scope_events_after(session, project_id, event.revision) == []
