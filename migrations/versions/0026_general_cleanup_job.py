"""job types: the dataset files cleanup becomes `dataset_cleanup`, and `export_cleanup` becomes the general `cleanup`

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-14 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  # in this order, so the dataset cleanups aren't renamed twice
  op.execute("UPDATE jobs SET type = 'dataset_cleanup' WHERE type = 'cleanup'")
  op.execute("UPDATE jobs SET type = 'cleanup' WHERE type = 'export_cleanup'")
  op.create_check_constraint(op.f("ck_jobs_job_type"), "jobs", "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'dataset_cleanup', 'test')")


def downgrade() -> None:
  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  op.execute("UPDATE jobs SET type = 'export_cleanup' WHERE type = 'cleanup'")
  op.execute("UPDATE jobs SET type = 'cleanup' WHERE type = 'dataset_cleanup'")
  op.create_check_constraint(op.f("ck_jobs_job_type"), "jobs", "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'export_cleanup', 'test')")
