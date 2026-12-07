"""every variable has a parameter: flags without one get Binary Error Mask, as in the old system

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-07 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FLAG_PARAMETER_KEY = "binary_error_mask"


def upgrade() -> None:
  conn = op.get_bind()
  flags = conn.execute(sa.text("SELECT count(*) FROM variables WHERE parameter_id IS NULL AND role = 'flag'")).scalar()
  if flags:
    flag_parameter = conn.execute(sa.text("SELECT id FROM parameters WHERE key = :key"), {"key": FLAG_PARAMETER_KEY}).scalar()
    if flag_parameter is None:
      raise RuntimeError(f"{flags} flag variables have no parameter, and there is no parameter '{FLAG_PARAMETER_KEY}' to give them")
    conn.execute(sa.text("UPDATE variables SET parameter_id = :id WHERE parameter_id IS NULL AND role = 'flag'"), {"id": flag_parameter})

  others = conn.execute(sa.text("SELECT dataset_id, key FROM variables WHERE parameter_id IS NULL ORDER BY dataset_id, id")).all()
  if others:
    listed = ", ".join(f"{key} (dataset {dataset_id})" for dataset_id, key in others)
    raise RuntimeError(f"Every variable needs a parameter. Set the parameter of these variables first: {listed}")

  op.alter_column("variables", "parameter_id", nullable=False)


def downgrade() -> None:
  op.alter_column("variables", "parameter_id", nullable=True)
