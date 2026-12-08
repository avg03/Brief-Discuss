"""Persist draft objective and domain framing for structured briefs.

Revision ID: 0002_project_brief_framing
Revises: 0001_initial
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_project_brief_framing"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("draft_objective", sa.Text(), nullable=True))
    op.add_column("projects", sa.Column("draft_domain", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("projects", "draft_domain")
    op.drop_column("projects", "draft_objective")
