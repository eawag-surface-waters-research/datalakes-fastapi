"""the Icechunk snapshot that holds a dataset's current data

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.add_column("datasets", sa.Column("snapshot_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
  op.drop_column("datasets", "snapshot_id")
