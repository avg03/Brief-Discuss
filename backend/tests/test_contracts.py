from uuid import uuid4

import pytest
from pydantic import ValidationError

from briefready.contracts import EvidenceSpan, RequirementStatus
from briefready.db import database_url
from briefready.models import Base


def test_evidence_span_offsets_are_nonnegative() -> None:
    with pytest.raises(ValidationError):
        EvidenceSpan(source_id=uuid4(), start=-1, end=2, quote="hi")
    with pytest.raises(ValidationError):
        EvidenceSpan(source_id=uuid4(), answer_id=uuid4(), start=0, end=2, quote="hi")
    with pytest.raises(ValidationError):
        EvidenceSpan(source_id=uuid4(), start=2, end=2, quote="hi")


def test_statuses_remain_distinct() -> None:
    assert set(RequirementStatus) == {"confirmed", "unclear", "missing"}


def test_b1_tables_are_registered() -> None:
    assert {"projects", "sources", "requirements", "decisions", "questions", "answers", "evidence_spans", "brief_versions"} <= set(Base.metadata.tables)


def test_database_requires_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError):
        database_url()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///briefready.db")
    with pytest.raises(ValueError):
        database_url()

