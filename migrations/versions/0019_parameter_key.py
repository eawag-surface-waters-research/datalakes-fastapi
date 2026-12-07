"""parameters get a key, and their name becomes displayname

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-07 12:00:00.000000
"""

import re
import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RENAMED = {"name": "displayname", "name_de": "displayname_de", "name_fr": "displayname_fr", "name_it": "displayname_it"}


def key_of(displayname: str) -> str:
  """A copy of `app.schemas.vocabularies.parameter_key` as it was, so that this migration doesn't change with the app."""
  unaccented = "".join(c for c in unicodedata.normalize("NFKD", displayname) if not unicodedata.combining(c))
  key = re.sub(r"[^a-z0-9]+", "_", unaccented.lower()).strip("_")
  return key if re.match(r"[a-z]", key) else f"p_{key}"


def upgrade() -> None:
  for old, new in RENAMED.items():
    op.alter_column("parameters", old, new_column_name=new)
  op.execute("ALTER TABLE parameters RENAME CONSTRAINT uq_parameters_name TO uq_parameters_displayname")

  op.add_column("parameters", sa.Column("key", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
  conn = op.get_bind()
  keys: set[str] = set()
  for id, displayname in conn.execute(sa.text("SELECT id, displayname FROM parameters ORDER BY id")).all():
    key = key_of(displayname)
    if key in keys:
      key = f"{key}_{id}"
    keys.add(key)
    conn.execute(sa.text("UPDATE parameters SET key = :key WHERE id = :id"), {"key": key, "id": id})
  op.alter_column("parameters", "key", nullable=False)
  op.create_unique_constraint(op.f("uq_parameters_key"), "parameters", ["key"])


def downgrade() -> None:
  op.drop_constraint(op.f("uq_parameters_key"), "parameters", type_="unique")
  op.drop_column("parameters", "key")
  op.execute("ALTER TABLE parameters RENAME CONSTRAINT uq_parameters_displayname TO uq_parameters_name")
  for old, new in RENAMED.items():
    op.alter_column("parameters", new, new_column_name=old)
