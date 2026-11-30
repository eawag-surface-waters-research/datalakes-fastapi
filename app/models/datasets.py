from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Field

from app.enums import DatasetKind
from app.schemas.datasets import DatasetBase
from app.sql import TIMESTAMPTZ, created_at_field, enum_type, updated_at_field


class Dataset(DatasetBase, table=True):
  __tablename__ = "datasets"  # type: ignore[assignment]
  id: int | None = Field(default=None, primary_key=True)
  kind: DatasetKind = Field(default=DatasetKind.data, sa_type=enum_type(DatasetKind, "dataset_kind"), sa_column_kwargs={"server_default": "data"})
  time_start: datetime | None = Field(default=None, sa_type=TIMESTAMPTZ)
  time_end: datetime | None = Field(default=None, sa_type=TIMESTAMPTZ, index=True)
  depth_min: float | None = None
  depth_max: float | None = None
  downloads: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
  version: int = Field(default=1, sa_column_kwargs={"server_default": "1"})
  snapshot_id: str | None = None  # the snapshot of the dataset's Icechunk repository that holds its current data
  built_at: datetime | None = Field(default=None, sa_type=TIMESTAMPTZ)
  created_at: datetime | None = created_at_field()
  updated_at: datetime | None = updated_at_field()
  created_by: int | None = Field(default=None, sa_type=sa.BigInteger)  # TODO: fill once authentication as added back
