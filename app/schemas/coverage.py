from datetime import date, datetime

from sqlmodel import Field, SQLModel

from app.enums import FeatureType
from app.schemas.sites import SiteRead
from app.sql import TIMESTAMPTZ


class CoverageBase(SQLModel):
  start: datetime = Field(sa_type=TIMESTAMPTZ)
  end: datetime = Field(sa_type=TIMESTAMPTZ)


class AvailabilityInterval(SQLModel):
  """A period with valid data, ending at a gap longer than 3 times the median of the 10 steps before and the 10 steps after it."""

  start: datetime = Field(schema_extra={"examples": ["2019-03-07T00:00:00Z"]})
  end: datetime = Field(schema_extra={"examples": ["2021-07-14T09:20:00Z"]})


class AvailabilityRead(SQLModel):
  """When one variable of a dataset has valid data. `intervals` is filled for `timeSeries` and `timeSeriesProfile`, `days` for `profile`."""

  dataset_id: int
  version: int
  feature_type: FeatureType
  variable: str = Field(description="The variable's key.", schema_extra={"examples": ["temperature"]})
  intervals: list[AvailabilityInterval] | None
  days: list[date] | None = Field(description="The days (UTC) with at least one cast with a valid value of the variable.")


class DatasetAvailabilityRead(SQLModel):
  """A dataset with data in the requested period."""

  dataset_id: int
  title: str | None
  feature_type: FeatureType
  site_id: int | None
  latitude: float | None
  longitude: float | None
  first: datetime = Field(description="First valid value in the period.")
  last: datetime = Field(description="Last valid value in the period.")
  site: SiteRead | None = Field(default=None, description="The site of `site_id`, or `null`. Only with `expand=true`.")
