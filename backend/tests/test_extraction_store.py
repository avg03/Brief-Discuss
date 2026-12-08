from types import SimpleNamespace

from briefready.extraction import ExtractionResult, ExtractedItem, ProposedStatus, TextEvidence
from briefready.extraction_store import apply_extraction


class StubSession:
    def __init__(self, project: SimpleNamespace, source: SimpleNamespace) -> None:
        self.project = project
        self.source = source
        self.added: list[object] = []
        self._scalar_results = iter([project, source, None])

    def scalar(self, _statement: object) -> object:
        return next(self._scalar_results)

    def add(self, record: object) -> None:
        self.added.append(record)

    def flush(self) -> None:
        return None


def test_apply_extraction_persists_draft_objective_and_domain() -> None:
    project_id = SimpleNamespace()
    source_id = SimpleNamespace()
    raw_text = "Customers can place orders online."
    project = SimpleNamespace(version=1, status="draft")
    source = SimpleNamespace(raw_text=raw_text)
    session = StubSession(project, source)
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

    apply_extraction(
        session, project_id, source_id, result, expected_project_version=1
    )

    assert project.draft_objective == "Enable online ordering"
    assert project.draft_domain == "e-commerce"
    assert project.version == 2
