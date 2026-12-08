"""Evidence-backed catalog coverage and question selection explanations."""
from alembic import op
import sqlalchemy as sa

revision = "0004_question_planning"
down_revision = "0003_simulation_inputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("requirements", sa.Column("decision_coverage", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
    op.add_column("questions", sa.Column("planning_metadata", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))


def downgrade() -> None:
    op.drop_column("questions", "planning_metadata")
    op.drop_column("requirements", "decision_coverage")
