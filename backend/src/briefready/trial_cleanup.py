"""Purge expired public trial projects and their checkpoints from PostgreSQL."""

import sys

from sqlalchemy import delete, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from briefready.config import load_settings
from briefready.db import make_engine, session_scope
from briefready.models import EvidenceRecord, ProjectRecord, RequirementRecord, now_utc

BATCH_SIZE = 100


def purge_expired_trial_projects(engine: Engine) -> int:
    with session_scope(engine) as session:
        project_ids = list(session.scalars(select(ProjectRecord.id).where(ProjectRecord.trial_expires_at <= now_utc())
            .order_by(ProjectRecord.trial_expires_at).limit(BATCH_SIZE).with_for_update(skip_locked=True)))
        if not project_ids:
            return 0

        if engine.dialect.name == "postgresql":
            # These are the thread tables in the pinned PostgresSaver version. Use the same transaction
            # as the project deletion. Checkpoint setup is lazy, so an untouched DB may have no tables yet.
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                if session.scalar(text("SELECT to_regclass(:table)"), {"table": table}) is not None:
                    session.execute(text(f"DELETE FROM {table} WHERE thread_id = ANY(:thread_ids)"),
                                    {"thread_ids": [str(project_id) for project_id in project_ids]})

        # Evidence source and answer references use RESTRICT, so remove the project's evidence first.
        requirements = select(RequirementRecord.id).where(RequirementRecord.project_id.in_(project_ids))
        session.execute(delete(EvidenceRecord).where(EvidenceRecord.requirement_id.in_(requirements)))
        session.execute(delete(ProjectRecord).where(ProjectRecord.id.in_(project_ids)))
    return len(project_ids)


def main() -> int:
    load_settings()
    try:
        db = make_engine()
        try:
            total = 0
            while (count := purge_expired_trial_projects(db)) > 0:
                total += count
        finally:
            db.dispose()
    except (SQLAlchemyError, RuntimeError, ValueError):
        print("Public trial cleanup failed. Check the database connection and migration.", file=sys.stderr)
        return 1
    print(f"Expired public trial projects removed: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
