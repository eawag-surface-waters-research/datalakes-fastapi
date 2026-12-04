"""exports of the raw files (decision 16): a period or a list of files, zipped in S3; export_cleanup job type

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-04 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.execute("DELETE FROM exports")
  op.drop_column("exports", "query")
  op.drop_column("exports", "format")  # also drops its CHECK constraint
  op.drop_column("exports", "path")
  op.add_column("exports", sa.Column("start", sa.DateTime(timezone=True), nullable=True))
  op.add_column("exports", sa.Column("end", sa.DateTime(timezone=True), nullable=True))
  op.add_column("exports", sa.Column("file_ids", postgresql.ARRAY(sa.Integer()), nullable=True))
  op.add_column("exports", sa.Column("file_count", sa.Integer(), nullable=True))
  op.add_column("exports", sa.Column("key", sa.Text(), nullable=True))
  op.add_column("exports", sa.Column("presigned_url", sa.Text(), nullable=True))

  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  op.create_check_constraint(op.f("ck_jobs_job_type"), "jobs", "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'export_cleanup', 'test')")


def downgrade() -> None:
  op.execute("DELETE FROM jobs WHERE type = 'export_cleanup'")
  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  op.create_check_constraint(op.f("ck_jobs_job_type"), "jobs", "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'test')")

  op.execute("DELETE FROM exports")
  op.drop_column("exports", "presigned_url")
  op.drop_column("exports", "key")
  op.drop_column("exports", "file_count")
  op.drop_column("exports", "file_ids")
  op.drop_column("exports", "end")
  op.drop_column("exports", "start")
  op.add_column("exports", sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
  op.add_column(
    "exports",
    sa.Column("format", sa.Enum("netcdf", "csv", name="export_format", native_enum=False, create_constraint=True, length=32), nullable=False),
  )
  op.add_column("exports", sa.Column("query", postgresql.JSONB(astext_type=sa.Text()), nullable=False))
