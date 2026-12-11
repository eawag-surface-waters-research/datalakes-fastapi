"""coverage: add masked, the coverage with the values flagged as bad masked

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-11 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.add_column("coverage", sa.Column("masked", sa.Boolean(), server_default=sa.false(), nullable=False))
  op.alter_column("coverage", "masked", server_default=None)
  # the existing coverage is unmasked. Copied as the masked coverage until the next full build computes it with the flags
  op.execute('INSERT INTO coverage (dataset_id, variable_id, start, "end", masked) SELECT dataset_id, variable_id, start, "end", true FROM coverage')


def downgrade() -> None:
  op.execute("DELETE FROM coverage WHERE masked")
  op.drop_column("coverage", "masked")
