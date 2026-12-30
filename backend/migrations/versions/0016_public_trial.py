"""Add temporary guest projects and a durable public-trial spend counter."""

from alembic import op
import sqlalchemy as sa

revision = "0016_public_trial"
down_revision = "0015_public_demo"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("trial_expires_at", sa.DateTime(timezone=True)))
    op.create_index("ix_projects_trial_expires_at", "projects", ["trial_expires_at"])
    op.create_check_constraint("ck_projects_trial_no_account", "projects",
                               "trial_expires_at IS NULL OR owner_account_id IS NULL")
    budget = op.create_table(
        "public_trial_budget",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("charged_nanos", sa.BigInteger(), nullable=False),
        sa.Column("blocked", sa.Boolean(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_public_trial_budget_singleton"),
        sa.CheckConstraint("charged_nanos >= 0", name="ck_public_trial_budget_nonnegative"),
    )
    op.bulk_insert(budget, [{"id": 1, "charged_nanos": 0, "blocked": False}])


def downgrade() -> None:
    # Dropping the marker or counter would strand live workspaces or reopen a spent budget.
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM projects WHERE trial_expires_at IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM public_trial_budget WHERE charged_nanos > 0 OR blocked)"
    )).scalar_one():
        raise RuntimeError("The public trial contains projects or spend. Archive the trial before downgrading.")
    op.drop_table("public_trial_budget")
    op.drop_constraint("ck_projects_trial_no_account", "projects", type_="check")
    op.drop_index("ix_projects_trial_expires_at", table_name="projects")
    op.drop_column("projects", "trial_expires_at")
