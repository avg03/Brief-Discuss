"""Persist revision-bound workflow stage attempts and leases."""

import sqlalchemy as sa
from alembic import op

revision = "0006_workflow_stages"
down_revision = "0005_primary_dialogue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("workflow_stages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(40), nullable=False),
        sa.Column("source_revision", sa.Integer(), nullable=False),
        sa.Column("input_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_id", sa.Uuid(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result_id", sa.Uuid(), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.UniqueConstraint("project_id", "stage", "source_revision", "input_key", name="uq_workflow_stage_input"))
    op.create_index("ix_workflow_stages_project_id", "workflow_stages", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_workflow_stages_project_id", table_name="workflow_stages")
    op.drop_table("workflow_stages")
