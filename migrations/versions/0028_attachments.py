"""attachments from a dataset's git repository: the repository listing, the attachments, and their job types

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-17 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.create_table(
    "repository_files",
    sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column("blob_sha", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("dataset_id", sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], name=op.f("fk_repository_files_dataset_id_datasets"), ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id", name=op.f("pk_repository_files")),
    sa.UniqueConstraint("dataset_id", "path", name=op.f("uq_repository_files_dataset_id_path")),
  )
  op.create_table(
    "attachments",
    sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column(
      "status",
      sa.Enum("pending", "ok", "missing", name="attachment_status", native_enum=False, create_constraint=True, length=32),
      server_default="pending",
      nullable=False,
    ),
    sa.Column("blob_sha", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    sa.Column("size", sa.BigInteger(), nullable=True),
    sa.Column("pulled_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("dataset_id", sa.Integer(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], name=op.f("fk_attachments_dataset_id_datasets"), ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id", name=op.f("pk_attachments")),
    sa.UniqueConstraint("dataset_id", "path", name=op.f("uq_attachments_dataset_id_path")),
  )

  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  op.create_check_constraint(
    op.f("ck_jobs_job_type"),
    "jobs",
    "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'dataset_cleanup', 'repository_list', 'attachment_pull', 'test')",
  )


def downgrade() -> None:
  op.execute("DELETE FROM jobs WHERE type IN ('repository_list', 'attachment_pull')")
  op.drop_constraint(op.f("ck_jobs_job_type"), "jobs", type_="check")
  op.create_check_constraint(op.f("ck_jobs_job_type"), "jobs", "type IN ('fetch', 'sync', 'rebuild', 'export', 'cleanup', 'dataset_cleanup', 'test')")

  op.drop_table("attachments")
  op.drop_table("repository_files")
