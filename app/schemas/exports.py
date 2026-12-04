from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel

from app.sql import TIMESTAMPTZ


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
