"""Accountless project ownership credentials for the MVP."""

import hashlib
import secrets
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.orm import Session

from briefready.models import ProjectRecord


class ProjectAccessDenied(Exception):
    """Project does not exist or the presented owner token is invalid."""


@dataclass(frozen=True)
class IssuedOwnerToken:
    plaintext: str = field(repr=False)
    digest: str


@dataclass(frozen=True)
class IssuedShareToken:
    plaintext: str = field(repr=False)
    digest: str


def issue_owner_token() -> IssuedOwnerToken:
    plaintext = secrets.token_urlsafe(32)
    return IssuedOwnerToken(plaintext=plaintext, digest=hash_token(plaintext))


def issue_share_token() -> IssuedShareToken:
    plaintext = secrets.token_urlsafe(32)
    return IssuedShareToken(plaintext=plaintext, digest=hash_token(plaintext))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def require_project_owner(session: Session, project_id: UUID, token: str) -> ProjectRecord:
    """Use one failure for unknown projects and bad credentials."""
    project = session.get(ProjectRecord, project_id)
    expected = project.owner_token_hash if project is not None else "0" * 64
    valid = secrets.compare_digest(expected, hash_token(token))
    if not token or project is None or not valid:
        raise ProjectAccessDenied("Project access denied")
    return project

