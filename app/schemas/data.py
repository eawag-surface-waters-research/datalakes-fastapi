from datetime import datetime
from typing import Any

from sqlmodel import Field, SQLModel

from app.enums import FeatureType

"""
The response of the data endpoint, for the API docs. The endpoint writes the JSON itself, so large responses don't go through pydantic.
"""


class DataQuery(SQLModel):
  """The query as it was answered, with defaults filled in."""

  variables: list[str]
  start: datetime | None = Field(
    default=None, description="Start of the time range. The dataset's first time if `start` wasn't given. Not for profiles."
  )
  end: datetime | None = Field(default=None, description="End of the time range. The dataset's last time if `end` wasn't given. Not for profiles.")
  nearest: datetime | None = Field(default=None, description="Profiles only: `nearest` as given, `null` if it wasn't.")
  before: datetime | None = Field(default=None, description="Profiles only: `before` as given, `null` if it wasn't.")
  after: datetime | None = Field(default=None, description="Profiles only: `after` as given, `null` if it wasn't.")
  depth_min: float | None
  depth_max: float | None
  axis_min: float | None = Field(default=None, description="`axis_min` as given, `null` if it wasn't.")
  axis_max: float | None = Field(default=None, description="`axis_max` as given, `null` if it wasn't.")
  mask: bool
  blocks: bool = Field(default=False, description="`blocks` as given.")


class DataCoordinate(SQLModel):
  """The values of a coordinate."""

  unit: str | None = Field(
    description="Unit of the values. `UTC` for times, which are ISO 8601 strings in milliseconds, e.g. `2024-03-01T00:10:00.000Z`.",
    schema_extra={"examples": ["UTC"]},
  )
  dimensions: list[str] = Field(description="The dimensions the coordinate runs along.", schema_extra={"examples": [["time"]]})
  values: list[Any]


class DataVariable(SQLModel):
  """The values of a variable."""

  parameter: str = Field(description="Display name of the parameter the variable measures.", schema_extra={"examples": ["Water temperature"]})
  unit: str | None = Field(schema_extra={"examples": ["degC"]})
  dimensions: list[str] = Field(description="Names of the coordinates the values run along, outermost first.", schema_extra={"examples": [["time"]]})
  flag_for: str | None = Field(description="For flag variables, the variable they flag.")
  values: list[Any] = Field(description="Values nested by dimension. Missing values are `null`.")


class DataBlock(SQLModel):
  """The values of a period in which the depths didn't change, with only the depths of that period."""

  coordinates: dict[str, DataCoordinate]
  variables: dict[str, DataVariable]


class DataResponse(SQLModel):
  """
  A dataset's values, described by themselves. Coordinates and variables are keyed by their key.
  A `timeSeries` has `coordinates` and `variables`, with an axis besides time among the coordinates if it has one (e.g. `wavelength`).
  A `timeSeriesProfile` has them too, with every depth of the periods in the time range, or with `blocks=true`, `blocks` instead,
  one per period of constant depths.
  A `profile` has one cast: `profile`, and `coordinates` and `variables` on its samples.
  """

  dataset_id: int
  version: int = Field(description="The dataset's version. Also sent as the `ETag` header.")
  feature_type: FeatureType
  query: DataQuery
  profile: ProfileRead | None = Field(default=None, description="`profile` only: the cast")
  coordinates: dict[str, DataCoordinate] | None = Field(
    default=None,
    description="Not with `blocks=true`. For a profile, every coordinate is on the cast's samples, `obs`. For a `timeSeriesProfile`, "
    "`depth` has every depth of the periods of constant depths that the time range touches, within `depth_min` and `depth_max`.",
  )
  variables: dict[str, DataVariable] | None = Field(
    default=None, description="Not with `blocks=true`. For a `timeSeriesProfile`, `null` where a period didn't have a depth."
  )
  blocks: list[DataBlock] | None = Field(
    default=None,
    description="`timeSeriesProfile` with `blocks=true` only: one block per period of constant depths that the time range touches, in time order. "
    "Each block has the time steps of its period and only the depths of its period within `depth_min` and `depth_max`. "
    "Empty if the time range has no data.",
  )


class ProfileRead(SQLModel):
  """One cast of a profile dataset."""

  time: datetime = Field(description="The cast's time: the time of its earliest sample.", schema_extra={"examples": ["2024-05-14T08:32:00Z"]})
  latitude: float | None = Field(
    description="Where the cast was taken: from its file, or else the dataset's location. `null` if neither has one.",
    schema_extra={"examples": [46.4525]},
  )
  longitude: float | None = Field(schema_extra={"examples": [6.589]})
  depth_min: float | None = Field(description="Shallowest valid depth of the cast.", schema_extra={"examples": [0.5]})
  depth_max: float | None = Field(description="Deepest valid depth of the cast.", schema_extra={"examples": [305.0]})
  levels: int = Field(description="Number of samples in the cast.", schema_extra={"examples": [610]})


class LatestCoordinate(SQLModel):
  unit: str | None
  values: list[Any]


class LatestVariable(SQLModel):
  parameter: str
  unit: str | None
  time: datetime | None = Field(description="Time of the latest valid value, or `null` if the variable has none.")
  coordinates: dict[str, LatestCoordinate] = Field(description="The other coordinates of the values, e.g. depth. Empty for a time series.")
  values: float | list[float | None] | None = Field(description="A single value for a time series, or one value per depth.")


class LatestResponse(SQLModel):
  dataset_id: int
  version: int
  feature_type: FeatureType
  variables: dict[str, LatestVariable]


DataResponse.model_rebuild()  # rebuild the model to ensure that the nested models are properly initialized
