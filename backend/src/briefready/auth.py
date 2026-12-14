"""Password and token primitives for invite-only accounts."""

from datetime import datetime, timedelta, timezone
import hmac
import os
import re
import secrets

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
import jwt

from briefready.models import UserRecord

PASSWORDS = PasswordHasher(type=Type.ID)
_UNKNOWN_PASSWORD_HASH = PASSWORDS.hash(secrets.token_bytes(32))
_ISSUER = "briefready"
_AUDIENCE = "briefready-workspace"
_ALGORITHM = "HS256"


def normalize_username(username: str) -> str:
    return username.strip().lower()


def valid_username(username: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", username))


def check_password(password: str, user: UserRecord | None) -> bool:
    try:
        matches = PASSWORDS.verify(user.password_hash if user else _UNKNOWN_PASSWORD_HASH, password)
    except (InvalidHashError, VerificationError, UnicodeError):
        return False
    return bool(matches and user and user.is_active)


def token_settings() -> tuple[str, int]:
    secret = os.getenv("BRIEFREADY_JWT_SECRET", "")
    try:
        seconds = int(os.getenv("BRIEFREADY_JWT_TTL_SECONDS", "28800"))
    except ValueError:
        seconds = 0
    if len(secret.encode()) < 32 or not 1 <= seconds <= 86400:
        raise ValueError("Authentication is not configured")
    return secret, seconds


def password_version(user: UserRecord, secret: str) -> str:
    return hmac.digest(secret.encode(), f"password:{user.password_hash}".encode(), "sha256").hex()


def issue_access_token(user: UserRecord, secret: str, seconds: int) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({
        "sub": str(user.id), "iss": _ISSUER, "aud": _AUDIENCE, "iat": now,
        "exp": now + timedelta(seconds=seconds), "pv": password_version(user, secret),
    }, secret, algorithm=_ALGORITHM)


def decode_access_token(token: str, secret: str) -> dict:
    return jwt.decode(token, secret, algorithms=[_ALGORITHM], issuer=_ISSUER, audience=_AUDIENCE,
                      options={"require": ["sub", "iss", "aud", "iat", "exp", "pv"]})
