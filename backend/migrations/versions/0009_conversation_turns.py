"""Store owner conversation turns and spoken-answer provenance."""

import sqlalchemy as sa
from alembic import op

revision = "0009_conversation_turns"
down_revision = "0008_workflow_doubts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("answers", sa.Column("voice_metadata", sa.JSON(), nullable=True))
    op.create_table(
        "conversation_turns",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("client_turn_id", sa.Uuid(), nullable=False),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("questions.id", ondelete="SET NULL")),
        sa.Column("source_revision", sa.Integer(), nullable=False),
        sa.Column("reply_revision", sa.Integer(), nullable=False),
        sa.Column("original_text", sa.Text(), nullable=False),
        sa.Column("reviewed_text", sa.Text(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reply", sa.Text()),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "client_turn_id", name="uq_conversation_client_turn"),
    )
    op.create_index("ix_conversation_session", "conversation_turns", ["project_id", "session_id", "created_at"])
    op.create_index("ix_conversation_activity", "conversation_turns", ["project_id", "updated_at"])


def downgrade() -> None:
    op.drop_table("conversation_turns")
    op.drop_column("answers", "voice_metadata")
