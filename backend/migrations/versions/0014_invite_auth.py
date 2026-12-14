"""Bind projects to invited accounts without assigning legacy records."""

from alembic import op
import sqlalchemy as sa

revision = "0014_invite_auth"
down_revision = "0013_intelligence_upgrade"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('admin', 'judge')", name="ck_users_role"),
    )
    op.add_column("projects", sa.Column("owner_account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_project_owner_account", "projects", "users", ["owner_account_id"], ["id"])
    op.create_index("ix_projects_owner_account_id", "projects", ["owner_account_id"])


def downgrade() -> None:
    op.drop_index("ix_projects_owner_account_id", table_name="projects")
    op.drop_constraint("fk_project_owner_account", "projects", type_="foreignkey")
    op.drop_column("projects", "owner_account_id")
    op.drop_table("users")
