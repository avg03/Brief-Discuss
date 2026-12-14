"""Record the Living Brief scope revision and idempotent apply receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0011_living_brief_apply"
down_revision = "0010_change_proposals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("living_revision", sa.Integer(), nullable=True))
    op.add_column("change_proposals", sa.Column("apply_receipt", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("change_proposals", "apply_receipt")
    op.drop_column("projects", "living_revision")
