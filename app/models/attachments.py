from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Field

from app.schemas.attachments import AttachmentBase, RepositoryFileBase
from app.sql import created_at_field


class RepositoryFile(RepositoryFileBase, table=True):
  """A file on the default branch of a dataset's git repository. Each `repository_list` job replaces all of a dataset's rows."""

  __tablename__ = "repository_files"  # type: ignore[assignment]
  __table_args__ = (sa.UniqueConstraint("dataset_id", "path"),)
  id: int | None = Field(default=None, primary_key=True)
  dataset_id: int = Field(foreign_key="datasets.id", ondelete="CASCADE")


class Attachment(AttachmentBase, table=True):
  """A file of a dataset's git repository, attached to the dataset. Its content is in `attachments_dir(dataset_id)`, once pulled."""

  __tablename__ = "attachments"  # type: ignore[assignment]
  __table_args__ = (sa.UniqueConstraint("dataset_id", "path"),)
  id: int | None = Field(default=None, primary_key=True)
  dataset_id: int = Field(foreign_key="datasets.id", ondelete="CASCADE")
  created_at: datetime | None = created_at_field()
