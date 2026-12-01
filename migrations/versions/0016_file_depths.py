"""the depths of each file, from which the data endpoint splits a timeSeriesProfile into blocks of constant depths

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-01 10:00:00.000000

The depths of files that are already `ok` aren't known: the files of timeSeriesProfile datasets go back to `new`, so the next
sync checks them again, which records their depths. Their time steps don't change, so their data is written again in place.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.add_column("files", sa.Column("depths", postgresql.ARRAY(sa.Float()), nullable=True))
  op.execute(
    "UPDATE files SET status = 'new' WHERE status = 'ok' AND dataset_id IN (SELECT id FROM datasets WHERE feature_type = 'timeSeriesProfile')"
  )


def downgrade() -> None:
  op.drop_column("files", "depths")
