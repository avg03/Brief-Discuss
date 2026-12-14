"""Add shared doubt provenance and owner recommendation receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0013_intelligence_upgrade"
down_revision = "0012_intake_transcript"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("workflow_doubts", "simulation_id", existing_type=sa.Uuid(), nullable=True)
    op.alter_column("workflow_doubts", "scenario_trace_id", existing_type=sa.String(160), nullable=True)
    op.add_column("workflow_doubts", sa.Column("context", sa.JSON(), nullable=True))
    op.create_table(
        "recommendations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("decision_id", sa.String(80), nullable=False),
        sa.Column("source_revision", sa.Integer(), nullable=False),
        sa.Column("suggestion", sa.Text(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("answer_source_id", sa.Uuid(), sa.ForeignKey("sources.id", ondelete="SET NULL")),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "decision_id", name="uq_recommendation_decision"),
    )


def downgrade() -> None:
    op.drop_table("recommendations")
    op.execute("DELETE FROM workflow_doubts WHERE simulation_id IS NULL OR scenario_trace_id IS NULL")
    op.drop_column("workflow_doubts", "context")
    op.alter_column("workflow_doubts", "scenario_trace_id", existing_type=sa.String(160), nullable=False)
    op.alter_column("workflow_doubts", "simulation_id", existing_type=sa.Uuid(), nullable=False)
