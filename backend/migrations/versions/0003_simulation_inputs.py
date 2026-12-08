"""Version simulation snapshots by graph and decision inputs as well as project version."""

from alembic import op
import sqlalchemy as sa

revision = "0003_simulation_inputs"
down_revision = "0002_project_brief_framing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_simulation_project_version", "simulation_runs", type_="unique")
    op.create_unique_constraint("uq_simulation_inputs", "simulation_runs",
        ["project_id", "project_version", "scope_fingerprint"])


def downgrade() -> None:
    # Never discard historical snapshots to satisfy the old uniqueness contract.
    connection = op.get_bind()
    duplicates = connection.execute(sa.text(
        "SELECT 1 FROM simulation_runs GROUP BY project_id, project_version HAVING COUNT(*) > 1 LIMIT 1"
    )).first()
    if duplicates:
        raise RuntimeError("Archive duplicate-version simulation snapshots before downgrade")
    op.drop_constraint("uq_simulation_inputs", "simulation_runs", type_="unique")
    op.create_unique_constraint("uq_simulation_project_version", "simulation_runs", ["project_id", "project_version"])
