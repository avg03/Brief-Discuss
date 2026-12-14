"""Store revision-bound Living Brief change proposals."""

import sqlalchemy as sa
from alembic import op

revision = "0010_change_proposals"
down_revision = "0009_conversation_turns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "change_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("initial_digest", sa.String(64), nullable=False),
        sa.Column("raw_request", sa.Text(), nullable=False),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("preview", sa.JSON()),
        sa.Column("preview_key", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_change_proposal_key"),
        sa.CheckConstraint("state IN ('draft', 'discarded', 'applied')", name="ck_change_proposal_state"),
    )
    op.create_index("ix_change_proposals_project_created", "change_proposals", ["project_id", "created_at"])


def downgrade() -> None:
    op.drop_table("change_proposals")
