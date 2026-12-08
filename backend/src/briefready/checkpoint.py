"""PostgreSQL checkpoint adapter. Use the same stable project ID as thread ID."""

from collections.abc import Iterator
from contextlib import contextmanager

from langgraph.checkpoint.postgres import PostgresSaver

from briefready.db import database_url
from briefready.workflow import build_workflow


@contextmanager
def postgres_workflow() -> Iterator:
    url = database_url().replace("postgresql+psycopg://", "postgresql://", 1)
    with PostgresSaver.from_conn_string(url) as saver:
        saver.setup()
        yield build_workflow(saver)

