from datetime import datetime
from typing import Self

import sqlalchemy as sa
from pydantic import model_validator
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel

from app.enums import ExportStatus
from app.errors import invalid
from app.sql import TIMESTAMPTZ

MAX_EXPORT_FILES = 10_000


class ExportBase(SQLModel):
  """What an export holds: the files of a period, or a list of files."""

  start: datetime | None = Field(
    default=None,
    sa_type=TIMESTAMPTZ,
    description="Start of the period. The dataset's first value if the request left it out. `null` for an export of `file_ids`.",
  )
  end: datetime | None = Field(
    default=None,
    sa_type=TIMESTAMPTZ,
    description="End of the period. The dataset's last value if the request left it out. `null` for an export of `file_ids`.",
  )
  file_ids: list[int] | None = Field(
    default=None,
    sa_type=ARRAY(sa.Integer),
    description="The requested file IDs, sorted, or `null` for an export of a period.",
  )


class ExportRequest(SQLModel):
  """What to export"""

  dataset_id: int = Field(schema_extra={"examples": [123]})
  start: str | None = Field(
    default=None,
    description="A date or a full timestamp. Leave it out to start at the dataset's first value.",
    schema_extra={"examples": ["2019-01-01"]},
  )
  end: str | None = Field(
    default=None,
    description="A date or a full timestamp. Leave it out to end at the dataset's last value.",
    schema_extra={"examples": ["2023-12-31"]},
  )
  file_ids: list[int] | None = Field(
    default=None,
    min_length=1,
    max_length=MAX_EXPORT_FILES,
    description="IDs of the files to export. Instead of `start` and `end`. The order doesn't matter.",
    schema_extra={"examples": [[88117, 88118]]},
  )

  @model_validator(mode="after")
  def check_selection(self) -> Self:
    if self.file_ids is not None:
      if self.start is not None or self.end is not None:
        raise invalid("file_ids can't be combined with start or end")

      self.file_ids = sorted(set(self.file_ids))  # duplicates don't change what's exported
    return self


class ExportEstimate(SQLModel):
  files: int = Field(description="Number of files the export would hold.")
  size: int = Field(description="Total size of those files, in bytes.")
  existing: str | None = Field(description="ID of an identical export that's ready, or `null`.")


class ExportRead(ExportBase):
  """A zip of a dataset's original files for a period, prepared in the background."""

  id: str = Field(
    description="Hash of the dataset, its version, and the period or the file IDs. Identical requests share an export.",
    schema_extra={"examples": ["9f2c4e7a1b3d5f60"]},
  )
  dataset_id: int
  version: int = Field(description="The dataset version exported.")

  start: datetime | None = Field(description=ExportBase.model_fields["start"].description)
  end: datetime | None = Field(description=ExportBase.model_fields["end"].description)
  file_ids: list[int] | None = Field(description=ExportBase.model_fields["file_ids"].description)
  status: ExportStatus = Field(
    description="`queued` => `running` => `ready`, or `failed`. 2 hours after it's ready, an export becomes `expired` and its file is deleted."
  )
  progress: float | None = Field(ge=0, le=1)
  file_count: int | None = Field(description="Number of files in the zip, once it's ready.")
  size: int | None = Field(description="Size of the zip file in bytes, once it's ready.")
  error: str | None
  job_id: int | None = Field(description="The worker job preparing the export.")
  created_at: datetime
  ready_at: datetime | None
  expires_at: datetime | None = Field(description="When the file is deleted and the download link stops working.")
  download_url: str | None = Field(description="Where to download the file, once it's ready. Redirects to a temporary link in S3.")
