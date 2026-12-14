"""Store material scope changes in the transaction that updates evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0007_scope_events"
down_revision = "0006_workflow_stages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scope_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(40), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "revision", name="uq_scope_event_revision"),
    )


def downgrade() -> None:
    op.drop_table("scope_events")
