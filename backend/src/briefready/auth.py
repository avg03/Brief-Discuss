"""Password and token primitives for invite-only accounts."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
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


def demo_enabled() -> bool:
    return os.getenv("BRIEFREADY_DEMO_ENABLED", "").strip().lower() in {"1", "true"}


def demo_username() -> str:
    return normalize_username(os.getenv("BRIEFREADY_DEMO_USERNAME", ""))


def account_enabled(user: UserRecord) -> bool:
    return user.is_active and (user.role != "demo" or (demo_enabled() and user.username == demo_username()))


def matches_password(password: str, password_hash: str) -> bool:
    try:
        return PASSWORDS.verify(password_hash, password)
    except (InvalidHashError, VerificationError, UnicodeError):
        return False


@lru_cache(maxsize=8)
def publishable_demo_password(password: str, demo_hash: str, private_hashes: tuple[str, ...]) -> bool:
    return matches_password(password, demo_hash) and not any(
        matches_password(password, private_hash) for private_hash in private_hashes
    )


def check_password(password: str, user: UserRecord | None) -> bool:
    matches = matches_password(password, user.password_hash if user else _UNKNOWN_PASSWORD_HASH)
    return bool(matches and user and account_enabled(user))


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
