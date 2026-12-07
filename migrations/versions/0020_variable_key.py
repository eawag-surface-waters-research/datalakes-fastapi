"""a variable's name becomes its key; the values, and so the stores' array names, stay the same

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-07 14:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.alter_column("variables", "name", new_column_name="key")
  op.execute("ALTER TABLE variables RENAME CONSTRAINT uq_variables_dataset_id_name TO uq_variables_dataset_id_key")


def downgrade() -> None:
  op.execute("ALTER TABLE variables RENAME CONSTRAINT uq_variables_dataset_id_key TO uq_variables_dataset_id_name")
  op.alter_column("variables", "key", new_column_name="name")
