"""the range of each file's depths, for the casts of profile datasets

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01 12:00:00.000000

Files that already have `depths` (timeSeriesProfile) get their range from them. Others get it at their next check.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.add_column("files", sa.Column("depth_min", sa.Float(), nullable=True))
  op.add_column("files", sa.Column("depth_max", sa.Float(), nullable=True))
  op.execute(
    "UPDATE files SET depth_min = (SELECT min(d) FROM unnest(depths) AS d WHERE d <> 'NaN'), "
    "depth_max = (SELECT max(d) FROM unnest(depths) AS d WHERE d <> 'NaN') WHERE depths IS NOT NULL"
  )


def downgrade() -> None:
  op.drop_column("files", "depth_max")
  op.drop_column("files", "depth_min")
