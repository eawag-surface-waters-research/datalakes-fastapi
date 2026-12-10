"""coverage: drop valid_count, availability returns only when data exists

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-10 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.drop_column("coverage", "valid_count")


def downgrade() -> None:
  op.add_column("coverage", sa.Column("valid_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False))
  op.alter_column("coverage", "valid_count", server_default=None)
