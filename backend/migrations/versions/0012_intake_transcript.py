"""Preserve intake speech recognition alongside the reviewed source."""

import sqlalchemy as sa
from alembic import op

revision = "0012_intake_transcript"
down_revision = "0011_living_brief_apply"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("recognized_text", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("sources", "recognized_text")
