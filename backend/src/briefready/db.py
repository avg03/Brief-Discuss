"""Database boundary; no silent SQLite fallback for authoritative project data."""

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Session

from briefready.workflow_metrics import log_recovery


class Base(DeclarativeBase):
    pass


def database_url() -> str:
    value = os.getenv("DATABASE_URL")
    if not value:
        raise RuntimeError("DATABASE_URL is required for project persistence")
    scheme, separator, remainder = value.strip().partition("://")
    supported_schemes = {"postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2", "postgresql+asyncpg"}
    if not separator or scheme not in supported_schemes or not remainder:
        raise ValueError("DATABASE_URL must be a PostgreSQL connection URL")
    return f"postgresql+psycopg://{remainder}"


def make_engine() -> Engine:
    return create_engine(database_url(), pool_pre_ping=True, pool_timeout=5,
                         connect_args={"connect_timeout": 5}, hide_parameters=True)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        try:
            with session.begin():
                yield session
        except SQLAlchemyError:
            log_recovery("transaction_rollback", code="database_transaction_failed")
            raise

