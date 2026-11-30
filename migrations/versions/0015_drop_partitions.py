"""drop the yearly partitions and depth layouts: a dataset's data is in its Icechunk repository

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-30 14:00:00.000000

A dataset that was built into yearly Zarr stores has no snapshot yet. Its `ok` files go back to `new`, so the next sync checks
them again (which records their depths) and writes all of the dataset's data to its repository. The old stores in
`$FILESYSTEM/zarr/` aren't used any more and can be deleted by hand.
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.execute("UPDATE files SET status = 'new' WHERE status = 'ok' AND dataset_id IN (SELECT id FROM datasets WHERE snapshot_id IS NULL)")
  op.drop_column("files", "depth_layout")
  op.drop_table("partitions")
  op.drop_table("depth_layouts")


def downgrade() -> None:
  # the tables come back empty: the data has to be built again with the code of that revision
  op.create_table(
    "depth_layouts",
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("dataset_id", sa.Integer(), nullable=False),
    sa.Column("number", sa.Integer(), nullable=False),
    sa.Column("depths", postgresql.ARRAY(sa.Float()), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], name=op.f("fk_depth_layouts_dataset_id_datasets"), ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id", name=op.f("pk_depth_layouts")),
    sa.UniqueConstraint("dataset_id", "number", name=op.f("uq_depth_layouts_dataset_id_number")),
  )
  op.create_table(
    "partitions",
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("dataset_id", sa.Integer(), nullable=False),
    sa.Column("year", sa.Integer(), nullable=False),
    sa.Column("layout", sa.Integer(), nullable=True),
    sa.Column("path", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column("rows", sa.Integer(), nullable=False),
    sa.Column("time_start", sa.DateTime(timezone=True), nullable=False),
    sa.Column("time_end", sa.DateTime(timezone=True), nullable=False),
    sa.Column("depth_min", sa.Float(), nullable=True),
    sa.Column("depth_max", sa.Float(), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], name=op.f("fk_partitions_dataset_id_datasets"), ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id", name=op.f("pk_partitions")),
    sa.UniqueConstraint("dataset_id", "year", "layout", name=op.f("uq_partitions_dataset_id_year_layout"), postgresql_nulls_not_distinct=True),
  )
  op.add_column("files", sa.Column("depth_layout", sa.Integer(), nullable=True))
