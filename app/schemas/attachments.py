from datetime import datetime

import sqlalchemy as sa
from pydantic import ConfigDict
from sqlmodel import Field, SQLModel

from app.enums import AttachmentStatus
from app.sql import TIMESTAMPTZ, enum_type


class RepositoryFileBase(SQLModel):
  path: str
  blob_sha: str
  commit_sha: str  # the commit the file was listed at


class RepositoryFileRead(SQLModel):
  """A file on the default branch of the dataset's git repository, as the last `repository_list` job found it."""

  path: str = Field(description="Path of the file in the repository, from its root.", schema_extra={"examples": ["notes/events.csv"]})
  blob_sha: str = Field(
    description="Git's ID of the file's content. It changes when the content changes.",
    schema_extra={"examples": ["3b18e512dba79e4c8300dd08aeb37f8e728b8dad"]},
  )
  commit_sha: str = Field(
    description="The commit of the default branch that the files were listed at.",
    schema_extra={"examples": ["b6f1c3e0a2d94f7e8c5b1a3d9e0f2c4b6a8d0e1f"]},
  )
  attached: bool = Field(description="Whether the file is attached to the dataset.")


class AttachmentBase(SQLModel):
  path: str
  status: AttachmentStatus = Field(
    default=AttachmentStatus.pending,
    sa_type=enum_type(AttachmentStatus, "attachment_status"),
    sa_column_kwargs={"server_default": "pending"},
  )
  blob_sha: str | None = None
  size: int | None = Field(default=None, sa_type=sa.BigInteger)
  pulled_at: datetime | None = Field(default=None, sa_type=TIMESTAMPTZ)


class AttachmentCreate(SQLModel):
  model_config = ConfigDict(extra="forbid")  # type: ignore[assignment]

  path: str = Field(description="Path of a file in the repository listing.", schema_extra={"examples": ["notes/events.csv"]})


class AttachmentRead(SQLModel):
  """A file of the dataset's git repository, attached to the dataset."""

  id: int = Field(schema_extra={"examples": [42]})
  dataset_id: int = Field(schema_extra={"examples": [123]})
  path: str = Field(description="Path of the file in the repository, from its root.", schema_extra={"examples": ["notes/events.csv"]})
  status: AttachmentStatus = Field(
    description="- `pending`: attached, but its content hasn't been pulled yet. It can't be downloaded.\n"
    "- `ok`: pulled. The content is the file's as of `pulled_at`.\n"
    "- `missing`: no longer in the repository at the last pull. The last copy can still be downloaded. It's `ok` again if the file comes back."
  )
  blob_sha: str | None = Field(
    description="Git's ID of the content that was pulled. `null` until the first pull.",
    schema_extra={"examples": ["3b18e512dba79e4c8300dd08aeb37f8e728b8dad"]},
  )
  size: int | None = Field(description="Size of the pulled content in bytes. `null` until the first pull.", schema_extra={"examples": [5120]})
  pulled_at: datetime | None = Field(
    description="When the content was last copied, i.e. when the file was pulled first or last changed. `null` until the first pull."
  )
  created_at: datetime = Field(description="When the file was attached.")
