"""Read-only brief snapshot shares with owner-controlled revocation."""

import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from briefready.models import BriefShareRecord, BriefVersionRecord, ProjectRecord, now_utc
from briefready.repository import ConflictError, NotFoundError
from briefready.security import hash_token, issue_share_token


class ShareAccessDenied(Exception):
    """The share does not exist, is revoked, or the token is wrong."""


@dataclass(frozen=True)
class CreatedShare:
    row: BriefShareRecord
    token: str = field(repr=False)


def create_share(
    session: Session,
    project_id: UUID,
    brief_id: UUID,
    *,
    expected_project_version: int,
) -> CreatedShare:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before sharing")
    brief = session.scalar(
        select(BriefVersionRecord).where(
            BriefVersionRecord.id == brief_id,
            BriefVersionRecord.project_id == project_id,
        )
    )
    if brief is None:
        raise NotFoundError("Brief snapshot not found")
    if brief.review_status not in {"reviewed_draft", "finalized_draft"} or brief.origin != "generated":
        raise ConflictError("Only an owner-reviewed generated brief can be shared")
    if "\n## Original client request\n" in brief.content_markdown:
        raise ConflictError("Regenerate this brief without the raw client request before sharing")
    recent_count = session.scalar(
        select(func.count(BriefShareRecord.id)).where(
            BriefShareRecord.project_id == project_id,
            BriefShareRecord.created_at >= now_utc() - timedelta(hours=1),
        )
    ) or 0
    if recent_count >= 5:
        raise ConflictError("Share limit reached; wait before creating another link")
    issued = issue_share_token()
    row = BriefShareRecord(project_id=project_id, brief_id=brief_id, token_hash=issued.digest)
    session.add(row)
    project.version += 1
    session.flush()
    return CreatedShare(row=row, token=issued.plaintext)


def list_shares(session: Session, project_id: UUID) -> list[BriefShareRecord]:
    return list(session.scalars(
        select(BriefShareRecord)
        .where(BriefShareRecord.project_id == project_id)
        .order_by(BriefShareRecord.created_at.desc(), BriefShareRecord.id.desc())
    ))


def revoke_share(
    session: Session,
    project_id: UUID,
    share_id: UUID,
    *,
    expected_project_version: int,
) -> BriefShareRecord:
    project = session.scalar(select(ProjectRecord).where(ProjectRecord.id == project_id).with_for_update())
    if project is None:
        raise NotFoundError("Project not found")
    row = session.scalar(
        select(BriefShareRecord).where(
            BriefShareRecord.id == share_id,
            BriefShareRecord.project_id == project_id,
        )
    )
    if row is None:
        raise NotFoundError("Share not found")
    if row.revoked_at is not None:
        return row
    if project.version != expected_project_version:
        raise ConflictError("Project version changed; refresh before revoking")
    row.revoked_at = now_utc()
    project.version += 1
    session.flush()
    return row


def require_share_access(session: Session, share_id: UUID, token: str) -> BriefVersionRecord:
    row = session.get(BriefShareRecord, share_id)
    expected = row.token_hash if row is not None else "0" * 64
    valid = bool(token) and secrets.compare_digest(expected, hash_token(token))
    if not valid or row is None or row.revoked_at is not None:
        raise ShareAccessDenied("Share not found")
    brief = session.get(BriefVersionRecord, row.brief_id)
    if (
        brief is None or brief.project_id != row.project_id
        or brief.review_status not in {"reviewed_draft", "finalized_draft"} or brief.origin != "generated"
        or "\n## Original client request\n" in brief.content_markdown
    ):
        raise ShareAccessDenied("Share not found")
    return brief
