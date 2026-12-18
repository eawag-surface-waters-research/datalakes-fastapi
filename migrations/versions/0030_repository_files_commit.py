"""`repository_files.commit_sha`: the commit the files were listed at, so listing the same commit again keeps them

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-18 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
  op.execute("DELETE FROM repository_files")  # the commit of the existing listings isn't known. The next `repository_list` job lists them again
  op.add_column("repository_files", sa.Column("commit_sha", sqlmodel.sql.sqltypes.AutoString(), nullable=False))


def downgrade() -> None:
  op.drop_column("repository_files", "commit_sha")
