"""regenerate runs: drop only_failed and sync, compute the status and end from the run's jobs, and record the skipped datasets

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.drop_column("regenerate_runs", "only_failed")
  op.drop_column("regenerate_runs", "sync")
  op.drop_column("regenerate_runs", "status")  # also drops its CHECK constraint
  op.drop_column("regenerate_runs", "finished_at")
  op.add_column("regenerate_runs", sa.Column("skipped", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False))


def downgrade() -> None:
  op.drop_column("regenerate_runs", "skipped")
  op.add_column("regenerate_runs", sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
  op.add_column(
    "regenerate_runs",
    sa.Column(
      "status",
      sa.Enum("running", "finished", "stopped", name="regenerate_run_status", native_enum=False, create_constraint=True, length=32),
      server_default="running",
      nullable=False,
    ),
  )
  op.add_column("regenerate_runs", sa.Column("sync", sa.Boolean(), server_default=sa.text("false"), nullable=False))
  op.add_column("regenerate_runs", sa.Column("only_failed", sa.Boolean(), server_default=sa.text("false"), nullable=False))
