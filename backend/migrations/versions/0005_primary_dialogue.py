"""Persist reconstructable primary dialogue and compilation progress."""

import sqlalchemy as sa
from alembic import op

revision = "0005_primary_dialogue"
down_revision = "0004_question_planning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("primary_dialogue", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "primary_dialogue")
