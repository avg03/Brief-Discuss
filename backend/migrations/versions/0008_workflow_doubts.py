"""Persist traced clarification doubts at the simulation boundary."""

import sqlalchemy as sa
from alembic import op

revision = "0008_workflow_doubts"
down_revision = "0007_scope_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflow_doubts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("decision_id", sa.String(80), nullable=False),
        sa.Column("simulation_id", sa.Uuid(), sa.ForeignKey("simulation_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_revision", sa.Integer(), nullable=False),
        sa.Column("scenario_trace_id", sa.String(160), nullable=False),
        sa.Column("dependency_fingerprint", sa.String(64), nullable=False),
        sa.Column("evidence_ids", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("questions.id", ondelete="SET NULL")),
        sa.UniqueConstraint("project_id", "decision_id", name="uq_workflow_doubt_decision"),
        sa.CheckConstraint("state IN ('pending', 'claimed', 'resolved', 'deferred', 'stale')", name="ck_workflow_doubt_state"),
    )


def downgrade() -> None:
    op.drop_table("workflow_doubts")
