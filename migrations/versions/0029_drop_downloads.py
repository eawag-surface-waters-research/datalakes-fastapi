"""drop the dataset downloads count

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-18 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.drop_column("datasets", "downloads")


def downgrade() -> None:
  op.add_column("datasets", sa.Column("downloads", sa.Integer(), server_default="0", nullable=False))
