from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from briefready.models import BriefShareRecord, BriefVersionRecord, ProjectRecord
from briefready.security import ProjectAccessDenied, issue_owner_token, issue_share_token, require_project_owner
from briefready.share_store import ShareAccessDenied, require_share_access


def test_owner_tokens_are_distinct_and_only_digest_is_stored() -> None:
    first = issue_owner_token()
    second = issue_owner_token()
    assert first.plaintext != second.plaintext
    assert len(first.digest) == 64
    assert first.plaintext not in first.digest
    assert first.plaintext not in repr(first)


def test_project_owner_must_present_the_right_token() -> None:
    credential = issue_owner_token()
    project_id = uuid4()
    project = ProjectRecord(id=project_id, owner_token_hash=credential.digest)
    session = Mock()
    session.get.return_value = project

    assert require_project_owner(session, project_id, credential.plaintext) is project
    with pytest.raises(ProjectAccessDenied):
        require_project_owner(session, project_id, "wrong-token")

    session.get.return_value = None
    with pytest.raises(ProjectAccessDenied):
        require_project_owner(session, project_id, credential.plaintext)


def test_share_token_is_scoped_to_one_reviewed_snapshot_and_revocable() -> None:
    issued = issue_share_token()
    share_id, project_id, brief_id = uuid4(), uuid4(), uuid4()
    share = BriefShareRecord(
        id=share_id, project_id=project_id, brief_id=brief_id,
        token_hash=issued.digest, revoked_at=None,
    )
    brief = BriefVersionRecord(
        id=brief_id, project_id=project_id, review_status="reviewed_draft",
        origin="generated", content_markdown="# Reviewed brief",
    )
    session = Mock()
    session.get.side_effect = lambda model, row_id: share if model is BriefShareRecord else brief

    assert require_share_access(session, share_id, issued.plaintext) is brief
    with pytest.raises(ShareAccessDenied):
        require_share_access(session, share_id, "wrong-token")
    share.revoked_at = datetime.now(timezone.utc)
    with pytest.raises(ShareAccessDenied):
        require_share_access(session, share_id, issued.plaintext)
    assert issued.plaintext not in repr(issued)

