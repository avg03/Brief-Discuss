"""Add a separate public demo role."""

from alembic import op

revision = "0015_public_demo"
down_revision = "0014_invite_auth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_users_role", "users", type_="check")
    op.create_check_constraint("ck_users_role", "users", "role IN ('admin', 'judge', 'demo')")


def downgrade() -> None:
    # PostgreSQL rejects this change if demo accounts still exist.
    op.drop_constraint("ck_users_role", "users", type_="check")
    op.create_check_constraint("ck_users_role", "users", "role IN ('admin', 'judge')")
