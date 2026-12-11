"""collections: drop the slug, collections are addressed by ID only

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-11 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.drop_constraint(op.f("uq_collections_slug"), "collections", type_="unique")
  op.drop_column("collections", "slug")


def downgrade() -> None:
  op.add_column("collections", sa.Column("slug", sa.String(), nullable=True))
  op.execute("UPDATE collections SET slug = 'collection-' || id")
  op.alter_column("collections", "slug", nullable=False)
  op.create_unique_constraint(op.f("uq_collections_slug"), "collections", ["slug"])
