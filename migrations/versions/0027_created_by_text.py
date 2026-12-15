"""`datasets.created_by` holds the user ID as text, so a sign-in provider whose IDs aren't numbers can replace GitHub

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-15 11:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.alter_column(
    "datasets", "created_by", type_=sqlmodel.sql.sqltypes.AutoString(), existing_type=sa.BigInteger(), postgresql_using="created_by::text"
  )


def downgrade() -> None:
  op.alter_column(
    "datasets", "created_by", type_=sa.BigInteger(), existing_type=sqlmodel.sql.sqltypes.AutoString(), postgresql_using="created_by::bigint"
  )
