"""Shared API configuration and owner credential parsing."""

from functools import lru_cache

from fastapi import HTTPException
from sqlalchemy.engine import Engine

from briefready.db import make_engine


@lru_cache(maxsize=1)
def engine() -> Engine:
    try:
        return make_engine()
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Project database is not configured") from exc


def owner_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Owner token required", headers={"WWW-Authenticate": "Bearer"})
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token or " " in token or len(token) > 128:
        raise HTTPException(status_code=401, detail="Invalid bearer credential", headers={"WWW-Authenticate": "Bearer"})
    return token


def hidden_access_error() -> HTTPException:
    return HTTPException(status_code=404, detail="Project not found")

