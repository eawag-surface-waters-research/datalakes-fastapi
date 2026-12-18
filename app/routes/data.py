import copy
import csv
import io
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

import numpy as np
from fastapi import APIRouter, Header, Query, Response
from sqlmodel import col, select

from app.database import SessionDep
from app.depth_periods import DepthPeriod, FileDepths, depth_periods
from app.enums import DataFormat, DatasetKind, FeatureType, FileStatus, VariableRole
from app.errors import ApiError, ErrorResponse, not_found
from app.file_reading import DEPTH_CF_NAME, SAMPLE_DIM, DataError, axis_variable, cast_depth_variable, depth_variable
from app.inspection import utc_datetime
from app.models import Dataset, File, Parameter, Variable
from app.openapi import PUBLIC_TAG
from app.params import After, Before, Nearest, parse_cast_selection, parse_time_range
from app.reading import (
  CastData,
  Data,
  Latest,
  in_read_pool,
  mask_flagged,
  merge_depths,
  read_cast_data,
  read_data,
  read_latest,
  read_latest_cast,
  select_samples,
  split_by_depths,
)
from app.repos import snapshot_store
from app.schemas.data import DataResponse, LatestResponse

router = APIRouter(tags=["Data"])

TEMPERATURE_METADATA = {"parameter": "Water temperature", "unit": "degC", "dimensions": ["time", "depth"], "flag_for": None}
TIME_SERIES_PROFILE_EXAMPLE = {
  "dataset_id": 123,
  "version": 14,
  "feature_type": "timeSeriesProfile",
  "query": {
    "variables": ["temperature"],
    "start": "2024-03-01T00:00:00Z",
    "end": "2024-03-01T00:20:00Z",
    "depth_min": 0,
    "depth_max": 1.5,
    "mask": True,
    "blocks": True,
  },
  "blocks": [
    {
      "coordinates": {
        "time": {"unit": "UTC", "dimensions": ["time"], "values": ["2024-03-01T00:00:00.000Z", "2024-03-01T00:10:00.000Z"]},
        "depth": {"unit": "m", "dimensions": ["depth"], "values": [0.5, 1.5]},
      },
      "variables": {"temperature": {**TEMPERATURE_METADATA, "values": [[6.1, 5.9], [6.1, None]]}},
    },
    {
      "coordinates": {
        "time": {"unit": "UTC", "dimensions": ["time"], "values": ["2024-03-01T00:20:00.000Z"]},
        "depth": {"unit": "m", "dimensions": ["depth"], "values": [0.5, 1.0, 1.5]},
      },
      "variables": {"temperature": {**TEMPERATURE_METADATA, "values": [[6.2, 6.0, 5.9]]}},
    },
  ],
}

TIME_SERIES_PROFILE_UNION_EXAMPLE = {
  **{key: value for key, value in TIME_SERIES_PROFILE_EXAMPLE.items() if key != "blocks"},
  "query": {**TIME_SERIES_PROFILE_EXAMPLE["query"], "blocks": False},
  "coordinates": {
    "time": {
      "unit": "UTC",
      "dimensions": ["time"],
      "values": ["2024-03-01T00:00:00.000Z", "2024-03-01T00:10:00.000Z", "2024-03-01T00:20:00.000Z"],
    },
    "depth": {"unit": "m", "dimensions": ["depth"], "values": [0.5, 1.0, 1.5]},
  },
  "variables": {"temperature": {**TEMPERATURE_METADATA, "values": [[6.1, None, 5.9], [6.1, None, None], [6.2, 6.0, 5.9]]}},
}

TIME_SERIES_EXAMPLE = {
  "dataset_id": 124,
  "version": 2203,
  "feature_type": "timeSeries",
  "query": {
    "variables": ["air_temperature", "wind_speed"],
    "start": "2024-10-30T09:00:00Z",
    "end": "2024-10-30T09:20:00Z",
    "depth_min": None,
    "depth_max": None,
    "mask": True,
  },
  "coordinates": {
    "time": {"unit": "UTC", "dimensions": ["time"], "values": ["2024-10-30T09:00:00.000Z", "2024-10-30T09:10:00.000Z", "2024-10-30T09:20:00.000Z"]},
  },
  "variables": {
    "air_temperature": {"parameter": "Air Temperature", "unit": "degC", "dimensions": ["time"], "flag_for": None, "values": [10.8, 11.0, 11.1]},
    "wind_speed": {"parameter": "Wind Speed", "unit": "m/s", "dimensions": ["time"], "flag_for": None, "values": [2.9, None, 3.4]},
  },
}

PROFILE_EXAMPLE = {
  "dataset_id": 512,
  "version": 3,
  "feature_type": "profile",
  "query": {
    "variables": ["temperature"],
    "nearest": "2024-05-15T00:00:00Z",
    "before": None,
    "after": None,
    "depth_min": None,
    "depth_max": 1.5,
    "mask": True,
  },
  "profile": {"time": "2024-05-14T08:32:00Z", "latitude": 46.4525, "longitude": 6.589, "depth_min": 0.5, "depth_max": 305.0, "levels": 6104},
  "coordinates": {
    "time": {"unit": "UTC", "dimensions": ["obs"], "values": ["2024-05-14T08:32:00.000Z", "2024-05-14T08:32:00.250Z", "2024-05-14T08:32:00.500Z"]},
    "depth": {"unit": "m", "dimensions": ["obs"], "values": [0.5, 1.0, 1.5]},
    "pressure": {"unit": "dbar", "dimensions": ["obs"], "values": [0.51, 1.01, 1.52]},
  },
  "variables": {
    "temperature": {"parameter": "Water temperature", "unit": "degC", "dimensions": ["obs"], "flag_for": None, "values": [12.4, 12.3, 12.1]},
  },
}

TIME_SERIES_CSV_EXAMPLE = """time,air_temperature,wind_speed
2024-10-30T09:00:00.000Z,10.8,2.9
2024-10-30T09:10:00.000Z,11.0,
2024-10-30T09:20:00.000Z,11.1,3.4
"""

LATEST_TIME_SERIES_PROFILE_EXAMPLE = {
  "dataset_id": 123,
  "version": 14,
  "feature_type": "timeSeriesProfile",
  "variables": {
    "temperature": {
      "parameter": "Water temperature",
      "unit": "degC",
      "time": "2024-10-29T23:50:00Z",
      "coordinates": {"depth": {"unit": "m", "values": [0.5, 1.0, 1.5]}},
      "values": [14.2, 14.2, None],
    }
  },
}
LATEST_TIME_SERIES_EXAMPLE = {
  "dataset_id": 124,
  "version": 2203,
  "feature_type": "timeSeries",
  "variables": {
    "air_temperature": {"parameter": "Air Temperature", "unit": "degC", "time": "2024-10-30T09:50:00Z", "coordinates": {}, "values": 11.4},
    "wind_speed": {"parameter": "Wind Speed", "unit": "m/s", "time": "2024-10-30T09:40:00Z", "coordinates": {}, "values": 3.2},
  },
}

Variables = Annotated[
  str | None,
  Query(
    description="Variables to return, by key, separated by commas. Leave it out for all variables. Coordinates such as time are always returned.",
    examples=["air_temperature,wind_speed"],
  ),
]
DataStart = Annotated[
  str | None,
  Query(
    description="Start of the time range, inclusive. A date (`2024-03-01`, meaning midnight UTC) or a full ISO 8601 timestamp. "
    "Leave it out to start at the dataset's first value.",
    examples=["2024-03-01", "2024-03-01T00:00:00Z"],
  ),
]
DataEnd = Annotated[
  str | None,
  Query(
    description="End of the time range, inclusive. A date (`2024-03-31`, meaning the whole day in UTC) or a full ISO 8601 timestamp. "
    "Leave it out to end at the dataset's last value.",
    examples=["2024-03-31", "2024-03-31T23:59:59Z"],
  ),
]
DepthMin = Annotated[
  float | None,
  Query(ge=0, description="Shallowest depth to return, in metres, inclusive. Only for datasets with depth.", examples=[0]),
]
DepthMax = Annotated[
  float | None,
  Query(ge=0, description="Deepest depth to return, in metres, inclusive. Only for datasets with depth.", examples=[10]),
]
AxisMin = Annotated[
  float | None,
  Query(
    description="Smallest value to return on the dataset's axis besides time, in its unit, inclusive. "
    "Only for `timeSeries` datasets with such an axis, e.g. the wavelength of spectra. Depths are selected with `depth_min`.",
    examples=[400],
  ),
]
AxisMax = Annotated[
  float | None,
  Query(
    description="Largest value to return on the dataset's axis besides time, in its unit, inclusive. "
    "Only for `timeSeries` datasets with such an axis, e.g. the wavelength of spectra. Depths are selected with `depth_max`.",
    examples=[700],
  ),
]
Mask = Annotated[
  bool,
  Query(description="Replace the values flagged as bad with `null`. With `false`, values are returned as stored."),
]
Blocks = Annotated[
  bool,
  Query(
    description="`timeSeriesProfile` only: split the data into `blocks`, one per period of constant depths, each with only its depths. "
    "Without it, the data has one depth axis with every depth of the periods in the time range, and `null` where a period didn't have a depth.",
  ),
]
Format = Annotated[
  DataFormat,
  Query(description="`json`, `binary` or `csv`. `csv` is only for `timeSeries` and `profile` datasets."),
]
IfNoneMatch = Annotated[
  str | None,
  Header(
    description="The `ETag` of an earlier response. If the dataset hasn't changed since, the answer is 304 without a body.", examples=['"123-v14"']
  ),
]


@router.get(
  "/datasets/{dataset_id}/data",
  response_model=DataResponse,
  summary="Read data",
  tags=[PUBLIC_TAG],
  responses={
    200: {
      "description": "The data. The dataset's version is also in the `ETag` header.",
      "content": {
        "application/json": {
          "examples": {
            "timeSeries": {"summary": "A weather station (timeSeries)", "value": TIME_SERIES_EXAMPLE},
            "timeSeriesProfile": {
              "summary": "A thermistor chain (timeSeriesProfile), 0–1.5 m, with a sensor added",
              "value": TIME_SERIES_PROFILE_UNION_EXAMPLE,
            },
            "timeSeriesProfileBlocks": {
              "summary": "The same thermistor chain with blocks=true",
              "value": TIME_SERIES_PROFILE_EXAMPLE,
            },
            "profile": {"summary": "The CTD cast closest to 2024-05-15 (profile), 0–1.5 m", "value": PROFILE_EXAMPLE},
          }
        },
        "text/csv": {"schema": {"type": "string"}, "example": TIME_SERIES_CSV_EXAMPLE},
      },
    },
    304: {"description": "The dataset hasn't changed since the `ETag` sent in `If-None-Match`. No body."},
    400: {
      "model": ErrorResponse,
      "description": "The request makes no sense for this dataset, e.g. `start` is after `end`, a variable it doesn't have, "
      "a depth range for a dataset without depth, an axis range for a dataset without an axis besides time and depth, "
      "`format=csv` for a `timeSeriesProfile` or a `timeSeries` with an axis, `nearest`, `before` or `after` for a dataset that "
      "isn't a `profile`, `start` and `end` for one that is, or `blocks=true` for a dataset that isn't a `timeSeriesProfile`.",
    },
    404: {
      "model": ErrorResponse,
      "description": "The dataset doesn't exist, has no data yet, or is a link dataset. For a profile dataset, no cast before or after the given time.",
    },
  },
)
async def get_data(
  dataset_id: int,
  session: SessionDep,
  variables: Variables = None,
  start: DataStart = None,
  end: DataEnd = None,
  depth_min: DepthMin = None,
  depth_max: DepthMax = None,
  axis_min: AxisMin = None,
  axis_max: AxisMax = None,
  nearest: Nearest = None,
  before: Before = None,
  after: After = None,
  mask: Mask = True,
  blocks: Blocks = False,
  format: Format = DataFormat.json,
  if_none_match: IfNoneMatch = None,
):
  """
  Returns a dataset's values for a time range, a depth range and a set of variables. The dataset's `version` is in the body and in the
  `ETag` header.

  - `timeSeries`: variables have the dimension `time`. A `timeSeries` can have one axis besides time that isn't vertical, e.g. the
    wavelength of spectra. The axis is a coordinate, and `axis_min` and `axis_max` select a range of it. Where a file didn't have a value of the axis, the
    values are `null`.
  - `timeSeriesProfile`: variables have the dimensions `time` and `depth`, or only `time` (e.g. a surface temperature). The depths can
    change over time (e.g. a sensor added). By default, the depth coordinate has every depth of the periods the time range touches,
    and the values are `null` where a period didn't have a depth. With `blocks=true`, instead of
    `coordinates` and `variables`, the response has `blocks`: one per period of constant depths that the time range touches, in time
    order. Each block has `coordinates` and `variables` like a `timeSeries` response, with the time steps of its period and only its
    depths within `depth_min` and `depth_max`.
  - `profile`: one cast. Without `nearest`, `before` or `after`, the latest cast. `nearest` selects the cast closest to a
    time, `before` and `after` the closest cast strictly before or after it. `start` and `end` can't be used.

  A time range without data returns empty arrays (no blocks with `blocks=true`). Missing values are `null`.

  **Masking:** By default (`mask=true`), the values flagged as bad are replaced by `null`. A non-zero flag means bad. With `mask=false`, values are returned as stored.

  **Binary format** (`format=binary`, media type `application/vnd.datalakes.data`): the same document, but each `values` is replaced
  by where its values are, `{"dtype": "float32", "shape": [51240, 48], "offset": 409920}`, also inside the blocks. The body is:

  1. the length of the header in bytes, as a little-endian 32-bit unsigned integer;
  2. the header, the document as UTF-8 JSON, padded with spaces so that what follows starts at a multiple of 8 bytes;
  3. the values of each coordinate and variable, little-endian, at its `offset` from the end of the header, each at a multiple of 8.

  Times are `float64` milliseconds since 1970-01-01 UTC, depths and other axes `float64`, and all variables `float32`, with
  NaN for missing values.

  **CSV format** (`format=csv`, media type `text/csv`): one row per time (or per sample of a cast), with a column for each coordinate
  and each variable, headed by its key. Units aren't in the CSV: they're in the JSON. Times are as in the JSON, and a missing value is
  an empty field. Only for `timeSeries` (without an axis besides time) and `profile` datasets.

  - **Drafts:** their data can be read like any other.
  - **Link datasets** have no data here (404 with code `link_dataset`). Their data is at their `external_url`.

  **Access:** public.
  """
  dataset = await dataset_with_data(session, dataset_id)
  assert dataset.time_start is not None and dataset.time_end is not None
  if dataset.feature_type == FeatureType.profile:
    check_axis_range(dataset_id, None, axis_min, axis_max)
    check_blocks(dataset_id, dataset.feature_type, blocks)
    return await cast_data(session, dataset, variables, start, end, nearest, before, after, depth_min, depth_max, mask, format, if_none_match)
  if nearest is not None or before is not None or after is not None:
    raise ApiError(
      400,
      "not_profile_dataset",
      f"Dataset {dataset_id} is a {dataset.feature_type} dataset and has no casts, so nearest, before and after can't be used",
    )
  if format == DataFormat.csv and dataset.feature_type != FeatureType.time_series:
    raise ApiError(
      400,
      "format_not_supported",
      f"Dataset {dataset_id} is a {dataset.feature_type} dataset. CSV is only for timeSeries and profile datasets.",
    )

  check_blocks(dataset_id, dataset.feature_type, blocks)
  start_time, end_time = parse_time_range(start, end)
  dataset_variables = list((await session.exec(select(Variable).where(Variable.dataset_id == dataset_id).order_by(col(Variable.id)))).all())

  time_variable, axis, depth = time_series_axes(dataset, dataset_variables)
  check_depth_range(dataset_id, depth, depth_min, depth_max)
  check_axis_range(dataset_id, axis if depth is None else None, axis_min, axis_max)

  if format == DataFormat.csv and axis is not None:
    raise ApiError(
      400,
      "format_not_supported",
      f"Dataset {dataset_id} has the axis '{axis.key}' besides time. CSV is only for timeSeries without one, and for profile datasets.",
    )
  axis_range = (depth_min, depth_max) if depth is not None else (axis_min, axis_max)
  coordinates = [variable for variable in (time_variable, axis) if variable is not None]
  selected = select_variables(dataset_id, [variable for variable in dataset_variables if variable not in coordinates], variables)

  etag = f'"{dataset_id}-v{dataset.version}"'
  if etag_matches(if_none_match, etag):
    return Response(status_code=304, headers={"ETag": etag})

  # the time range that was answered, for `query`
  answered_start, answered_end = start_time or dataset.time_start, end_time or dataset.time_end
  parameters = await parameter_names(session, selected)
  body = {
    "dataset_id": dataset_id,
    "version": dataset.version,
    "feature_type": dataset.feature_type,
    "query": {
      "variables": [variable.key for variable in selected],
      "start": iso_time(answered_start),
      "end": iso_time(answered_end),
      "depth_min": depth_min,
      "depth_max": depth_max,
      "axis_min": axis_min,
      "axis_max": axis_max,
      "mask": mask,
      "blocks": blocks,
    },
  }

  section: dict[str, Any] = {
    "coordinates": {time_variable.key: {"unit": "UTC", "dimensions": [time_variable.key], "values": None}},
    "variables": {
      variable.key: {
        "parameter": parameter,
        "unit": variable.unit,
        "dimensions": [time_variable.key, axis.key] if axis is not None and has_axis(variable, axis) else [time_variable.key],
        "flag_for": variable.flag_for,
        "values": None,
      }
      for variable, parameter in zip(selected, parameters, strict=True)
    },
  }
  if axis is not None:
    section["coordinates"][axis.key] = {"unit": axis.unit, "dimensions": [axis.key], "values": None}
  # a timeSeriesProfile's depths can change over time, so its data is cut to the depths of its periods, in blocks or on one axis.
  # The values of another axis are on one axis
  periods = None if depth is None else await load_depth_periods(session, dataset_id, start_time, end_time)

  # with `mask`, the flags of the selected data variables need to be read too
  flags = flag_variables(selected, dataset_variables) if mask else {}
  to_read = [*selected, *(flag for flag_list in flags.values() for flag in flag_list)]

  # reading and writing the data both take long for large responses, so both run in the read pool
  names = {variable.key: has_axis(variable, axis) for variable in to_read}
  flag_names = {name: [flag.key for flag in flag_list] for name, flag_list in flags.items()}
  read = (dataset_id, dataset.snapshot_id, time_variable.key, names, start_time, end_time, axis, *axis_range)
  content = await in_read_pool(read_body, format, body, section, periods, blocks, flag_names, *read)
  return Response(content=content, media_type=MEDIA_TYPES[format], headers={"ETag": etag})


async def cast_data(
  session: SessionDep,
  dataset: Dataset,
  variables: str | None,
  start: str | None,
  end: str | None,
  nearest: str | None,
  before: str | None,
  after: str | None,
  depth_min: float | None,
  depth_max: float | None,
  mask: bool,
  format: DataFormat,
  if_none_match: str | None,
) -> Response:
  """
  The data endpoint for a profile dataset: one cast, selected by `nearest`, `before` or `after`, or the latest cast without them.
  Every coordinate and variable is on the cast's samples, `SAMPLE_DIM`.
  """
  assert dataset.id is not None and dataset.snapshot_id is not None
  dataset_id = dataset.id
  if start is not None or end is not None:
    raise ApiError(
      400,
      "invalid_profile_selection",
      f"Dataset {dataset_id} is a profile dataset and returns one cast: select it with nearest, before or after, not start and end",
    )
  selection = parse_cast_selection(None, None, nearest, before, after)
  single = {name: value for name, value in (("nearest", selection.nearest), ("before", selection.before), ("after", selection.after)) if value}

  dataset_variables = list((await session.exec(select(Variable).where(Variable.dataset_id == dataset_id).order_by(col(Variable.id)))).all())
  try:
    depth = cast_depth_variable(dataset_variables, await depth_parameter_id(session))
  except DataError as error:
    raise ApiError(409, "invalid_variables", f"Dataset {dataset_id}'s variables don't fit a profile: {error}") from None

  check_depth_range(dataset_id, depth, depth_min, depth_max)
  coordinates = [variable for variable in dataset_variables if variable.role in (VariableRole.time, VariableRole.coordinate)]
  selected = select_variables(dataset_id, [variable for variable in dataset_variables if variable not in coordinates], variables)

  etag = f'"{dataset_id}-v{dataset.version}"'
  if etag_matches(if_none_match, etag):
    return Response(status_code=304, headers={"ETag": etag})

  flags = flag_variables(selected, dataset_variables) if mask else {}
  names = [variable.key for variable in [*coordinates, *selected]] + [flag.key for flag_list in flags.values() for flag in flag_list]

  cast = await in_read_pool(read_cast_data, snapshot_store(dataset_id, dataset.snapshot_id), list(dict.fromkeys(names)), single or None)
  if cast is None:
    which = next(iter(single.items()), None)
    detail = f"Dataset {dataset_id} has no cast {which[0]} {iso_time(which[1])}" if which else f"Dataset {dataset_id} has no casts"
    raise ApiError(404, "no_cast", detail)

  cast_time = utc_datetime(cast.time)
  depth_range = (await cast_depths(session, dataset_id, [cast_time])).get(cast_time, (None, None))
  parameters = await parameter_names(session, [*coordinates, *selected])
  body = {
    "dataset_id": dataset_id,
    "version": dataset.version,
    "feature_type": dataset.feature_type,
    "query": {
      "variables": [variable.key for variable in selected],
      "nearest": iso_time(selection.nearest) if selection.nearest else None,
      "before": iso_time(selection.before) if selection.before else None,
      "after": iso_time(selection.after) if selection.after else None,
      "depth_min": depth_min,
      "depth_max": depth_max,
      "axis_min": None,
      "axis_max": None,
      "mask": mask,
      "blocks": False,
    },
    "profile": {
      "time": iso_time(cast_time),
      "latitude": cast_coordinate(cast.latitude, dataset.latitude),
      "longitude": cast_coordinate(cast.longitude, dataset.longitude),
      "depth_min": depth_range[0],
      "depth_max": depth_range[1],
      "levels": cast.size,
    },
    "coordinates": {
      variable.key: {"unit": "UTC" if variable.role == VariableRole.time else variable.unit, "dimensions": [SAMPLE_DIM], "values": None}
      for variable in coordinates
    },
    "variables": {
      variable.key: {"parameter": parameter, "unit": variable.unit, "dimensions": [SAMPLE_DIM], "flag_for": variable.flag_for, "values": None}
      for variable, parameter in zip(selected, parameters[len(coordinates) :], strict=True)
    },
  }

  time_name = next(variable.key for variable in coordinates if variable.role == VariableRole.time)
  content = await in_read_pool(cast_body, format, body, cast, flags, depth.key, depth_min, depth_max, time_name)
  return Response(content=content, media_type=MEDIA_TYPES[format], headers={"ETag": etag})


def cast_body(
  format: DataFormat,
  body: dict[str, Any],
  cast: CastData,
  flags: dict[str, list[Variable]],
  depth_name: str,
  depth_min: float | None,
  depth_max: float | None,
  time_name: str,
) -> bytes:
  """Puts the cast's values into the body in the right format."""
  select_samples(cast, depth_name, depth_min, depth_max)
  if flags:
    mask_flagged(cast.values, {name: [flag.key for flag in flag_list] for name, flag_list in flags.items()})
  for section in ("coordinates", "variables"):
    for name, entry in body[section].items():
      entry["values"] = cast.values[name]

  if format == DataFormat.binary:
    return binary_body(body, time_name)
  if format == DataFormat.csv:
    return csv_body(body, time_name)
  return json_body(body)


@router.get(
  "/datasets/{dataset_id}/latest",
  response_model=LatestResponse,
  summary="Get the latest values",
  tags=[PUBLIC_TAG],
  responses={
    200: {
      "description": "The latest values.",
      "content": {
        "application/json": {
          "examples": {
            "timeSeriesProfile": {"summary": "The latest temperature profile of a thermistor chain", "value": LATEST_TIME_SERIES_PROFILE_EXAMPLE},
            "timeSeries": {"summary": "The latest values of a weather station", "value": LATEST_TIME_SERIES_EXAMPLE},
          }
        }
      },
    },
    304: {"description": "The dataset hasn't changed since the `ETag` sent in `If-None-Match`. No body."},
    400: {"model": ErrorResponse, "description": "A variable the dataset doesn't have."},
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist, has no data yet, or is a link dataset."},
  },
)
async def get_latest(
  dataset_id: int, session: SessionDep, response: Response, variables: Variables = None, mask: Mask = True, if_none_match: IfNoneMatch = None
):
  """
  Returns the latest valid value of each variable, with its time. For a variable with depth, it's the latest time step with any
  valid value, with the values at each depth (`null` where that depth had none). For profile datasets, it's the latest cast.

  **Masking:** By default (`mask=true`), the values flagged as bad don't count as valid: the latest value is the latest one that isn't
  flagged, and the flagged values at its time are `null`. For profile datasets, it's still the latest cast, with its flagged values
  `null`. The flags themselves are never masked. With `mask=false`, flagged values are valid like any other.

  - **Drafts:** work like any other dataset.
  - **Link datasets** have no data here (404 with code `link_dataset`).

  **Access:** public.
  """
  dataset = await dataset_with_data(session, dataset_id)
  assert dataset.snapshot_id is not None
  dataset_variables = list((await session.exec(select(Variable).where(Variable.dataset_id == dataset_id).order_by(col(Variable.id)))).all())

  # the axis of the values besides time: a profile's depths, a timeSeriesProfile's depth, or e.g. a wavelength
  if dataset.feature_type == FeatureType.profile:
    try:
      axis = cast_depth_variable(dataset_variables, await depth_parameter_id(session))
    except DataError as error:
      raise ApiError(409, "invalid_variables", f"Dataset {dataset_id}'s variables don't fit a profile: {error}") from None
    coordinates = [variable for variable in dataset_variables if variable.role in (VariableRole.time, VariableRole.coordinate)]
    depth = None
  else:
    time_variable, axis, depth = time_series_axes(dataset, dataset_variables)
    coordinates = [variable for variable in (time_variable, axis) if variable is not None]
  selected = select_variables(dataset_id, [variable for variable in dataset_variables if variable not in coordinates], variables)

  etag = f'"{dataset_id}-v{dataset.version}"'
  if etag_matches(if_none_match, etag):
    return Response(status_code=304, headers={"ETag": etag})

  # with `mask`, the flags of the selected data variables are read too
  flags = {name: [flag.key for flag in flag_list] for name, flag_list in flag_variables(selected, dataset_variables).items()} if mask else {}
  store = snapshot_store(dataset_id, dataset.snapshot_id)
  if dataset.feature_type == FeatureType.profile:
    latest = await in_read_pool(read_latest_cast, store, [variable.key for variable in selected], axis.key, flags)
  else:
    names = {variable.key: has_axis(variable, axis) for variable in selected}
    latest = await in_read_pool(read_latest, store, time_variable.key, names, axis.key if axis else None, flags)

  if depth is not None:
    await cut_to_period_depths(session, dataset_id, latest)

  parameters = await parameter_names(session, selected)
  body = {
    "dataset_id": dataset_id,
    "version": dataset.version,
    "feature_type": dataset.feature_type,
    "variables": {
      variable.key: latest_variable(variable, parameter, latest[variable.key], axis) for variable, parameter in zip(selected, parameters, strict=True)
    },
  }
  response.headers["ETag"] = etag
  return body


async def cut_to_period_depths(session: SessionDep, dataset_id: int, latest: dict[str, Latest | None]) -> None:
  """Keeps only the depths of the period at the time of each latest value of a timeSeriesProfile."""
  on_depth = {name: entry for name, entry in latest.items() if entry is not None and entry.axis is not None}
  if not on_depth:
    return

  times = [utc_datetime(entry.time) for entry in on_depth.values()]
  periods = await load_depth_periods(session, dataset_id, min(times), max(times))
  for name, entry in on_depth.items():
    assert entry.axis is not None
    data = merge_depths(Data(times=np.array([entry.time]), axis=entry.axis, values={name: entry.values[np.newaxis]}), periods)
    latest[name] = Latest(time=entry.time, values=data.values[name][0], axis=data.axis)


def latest_variable(variable: Variable, parameter: str, latest: Latest | None, axis: Variable | None) -> dict[str, Any]:
  """A variable's entry in the latest values: its latest value with its time and its axis, or `null`s if it has no valid value."""
  entry: dict[str, Any] = {"parameter": parameter, "unit": variable.unit, "time": None, "coordinates": {}, "values": None}
  if latest is None:
    return entry

  entry["time"] = utc_datetime(latest.time)
  entry["values"] = json_values(np.asarray(latest.values))
  if latest.axis is not None and axis is not None:
    entry["coordinates"] = {axis.key: {"unit": axis.unit, "values": json_values(latest.axis)}}
  return entry


async def dataset_with_data(session: SessionDep, dataset_id: int) -> Dataset:
  """The dataset, if it has data to read: 404 if it doesn't exist, is a link dataset or hasn't been built yet."""
  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.kind == DatasetKind.link:
    raise ApiError(404, "link_dataset", f"Dataset {dataset_id} is a link dataset. Its data is at {dataset.external_url}")
  if dataset.snapshot_id is None or dataset.time_start is None or dataset.time_end is None:
    raise ApiError(404, "no_data", f"Dataset {dataset_id} has no data yet. Sync it first.")
  return dataset


def time_series_axes(dataset: Dataset, dataset_variables: list[Variable]) -> tuple[Variable, Variable | None, Variable | None]:
  """
  The time variable of a timeSeries or timeSeriesProfile, its second axis (a timeSeriesProfile's depth, or e.g. a wavelength), and
  that axis again if it's vertical (a depth).
  """
  time_variable = next(variable for variable in dataset_variables if variable.role == VariableRole.time)
  feature_type = dataset.feature_type
  if feature_type is None:  # e.g. removed after the data was written
    raise ApiError(409, "no_feature_type", f"Dataset {dataset.id} has no feature_type, so its data can't be read. Set it and sync it again.")

  try:
    axis = axis_variable(dataset_variables, feature_type)
  except DataError as error:
    raise ApiError(409, "invalid_variables", f"Dataset {dataset.id}'s variables don't fit a {feature_type}: {error}") from None
  return time_variable, axis, depth_variable(dataset_variables, feature_type)


async def depth_parameter_id(session: SessionDep) -> int | None:
  """The id of the parameter that marks a profile's depth coordinate"""
  return (await session.exec(select(Parameter.id).where(Parameter.cf_name == DEPTH_CF_NAME).order_by(col(Parameter.id)))).first()


def cast_coordinate(value: float, fallback: float | None) -> float | None:
  return float(value) if np.isfinite(value) else fallback


async def cast_depths(session: SessionDep, dataset_id: int, times: list[datetime]) -> dict[datetime, tuple[float | None, float | None]]:
  """
  The depth range of each cast at `times` (sorted), from the file index.
  """
  if not times:
    return {}
  query = (
    select(File.time_start, File.depth_min, File.depth_max)
    .where(
      File.dataset_id == dataset_id,
      File.status == FileStatus.ok,
      col(File.time_start) >= times[0],
      col(File.time_start) <= times[-1],
    )
    .order_by(col(File.path))
  )
  return {time_start: (depth_min, depth_max) for time_start, depth_min, depth_max in (await session.exec(query)).all() if time_start is not None}


def has_axis(variable: Variable, axis: Variable | None) -> bool:
  """Whether the variable is on the dataset's second axis (e.g. depth), as well as time."""
  return axis is not None and axis.key in variable.dimensions


def flag_variables(selected: list[Variable], dataset_variables: list[Variable]) -> dict[str, list[Variable]]:
  """The flag variables of each selected data variable that has any."""
  data_keys = {variable.key for variable in selected if variable.role == VariableRole.data}
  flags: dict[str, list[Variable]] = {}
  for variable in dataset_variables:
    if variable.role == VariableRole.flag and variable.flag_for in data_keys:
      flags.setdefault(variable.flag_for, []).append(variable)
  return flags


def check_depth_range(dataset_id: int, depth: Variable | None, depth_min: float | None, depth_max: float | None) -> None:
  if depth is None and (depth_min is not None or depth_max is not None):
    raise ApiError(400, "no_depth", f"Dataset {dataset_id} has no depth coordinate, so depth_min and depth_max can't be used")
  if depth_min is not None and depth_max is not None and depth_min > depth_max:
    raise ApiError(400, "invalid_depth_range", f"depth_min ({depth_min:g}) is deeper than depth_max ({depth_max:g})")


def check_blocks(dataset_id: int, feature_type: FeatureType | None, blocks: bool) -> None:
  if blocks and feature_type != FeatureType.time_series_profile:
    raise ApiError(
      400, "blocks_not_supported", f"Dataset {dataset_id} is a {feature_type} dataset. Only timeSeriesProfile datasets can be split into blocks."
    )


def check_axis_range(dataset_id: int, axis: Variable | None, axis_min: float | None, axis_max: float | None) -> None:
  """`axis` is the dataset's axis besides time and depth (e.g. wavelength), `None` if it has none."""
  if axis is None and (axis_min is not None or axis_max is not None):
    raise ApiError(400, "no_axis", f"Dataset {dataset_id} has no axis besides time and depth, so axis_min and axis_max can't be used")
  if axis_min is not None and axis_max is not None and axis_min > axis_max:
    raise ApiError(400, "invalid_axis_range", f"axis_min ({axis_min:g}) is greater than axis_max ({axis_max:g})")


def select_variables(dataset_id: int, available: list[Variable], requested: str | None) -> list[Variable]:
  """The requested variables in the order requested, without duplicates. All of them if none are requested."""
  if requested is None:
    return available

  keys = list(dict.fromkeys(key.strip() for key in requested.split(",") if key.strip()))
  if not keys:
    raise ApiError(422, "validation_error", "variables: Give the keys of the variables, separated by commas, or leave it out for all variables")

  by_key = {variable.key: variable for variable in available}
  unknown = [key for key in keys if key not in by_key]
  if unknown:
    quoted = ", ".join(f"'{key}'" for key in unknown)
    raise ApiError(
      400,
      "unknown_variable",
      f"Dataset {dataset_id} has no variable{'s' if len(unknown) > 1 else ''} {quoted}. Variables: {', '.join(by_key) or 'none'}",
    )
  return [by_key[key] for key in keys]


def etag_matches(if_none_match: str | None, etag: str) -> bool:
  """
  Whether `If-None-Match` holds the ETag: `*`, or a list of ETags that has it, weak (`W/"…"`) or not.
  An ETag without its quotes matches too.
  """
  if not if_none_match:
    return False

  wanted = etag.strip('"')
  return if_none_match.strip() == "*" or any(tag.strip().removeprefix("W/").strip('"') == wanted for tag in if_none_match.split(","))


async def parameter_names(session: SessionDep, variables: Sequence[Variable]) -> list[str]:
  """The display name of each variable's parameter."""
  ids = {variable.parameter_id for variable in variables}
  names = dict((await session.exec(select(Parameter.id, Parameter.displayname).where(col(Parameter.id).in_(ids)))).all()) if ids else {}
  return [names[variable.parameter_id] for variable in variables]


async def load_depth_periods(session: SessionDep, dataset_id: int, start: datetime | None, end: datetime | None) -> list[DepthPeriod]:
  """The periods of constant depths in the time range, from the depths of the dataset's files whose data it has."""
  query = select(File.path, File.time_start, File.time_end, File.depths).where(
    File.dataset_id == dataset_id, File.status == FileStatus.ok, col(File.depths).is_not(None), col(File.time_start).is_not(None)
  )
  if start is not None:
    query = query.where(col(File.time_end) >= start)
  if end is not None:
    query = query.where(col(File.time_start) <= end)
  files = (await session.exec(query)).all()
  return depth_periods([FileDepths(path, time_start, time_end, tuple(depths)) for path, time_start, time_end, depths in files])


MEDIA_TYPES = {DataFormat.json: "application/json", DataFormat.binary: "application/vnd.datalakes.data", DataFormat.csv: "text/csv"}


def read_body(
  format: DataFormat,
  body: dict[str, Any],
  section: dict[str, Any],
  periods: list[DepthPeriod] | None,
  blocks: bool,
  flags: dict[str, list[str]],
  dataset_id: int,
  snapshot_id: str,
  time_name: str,
  names: dict[str, bool],
  start: datetime | None,
  end: datetime | None,
  axis: Variable | None,
  axis_min: float | None,
  axis_max: float | None,
) -> bytes:
  """
  Reads the values of the variables from the dataset's snapshot, puts them into the body, and returns it in the format.
  `axis` is the dataset's second axis (a depth, or e.g. a wavelength), read between `axis_min` and `axis_max`.
  Without depth `periods` (a timeSeries), the data is one part at the top of the body. With them, it's split into `blocks` if
  `blocks` is set, else it's one part on the union of the periods' depths.
  With `flags` (data variable -> its flag variables), the flagged values are masked first.
  """
  axis_name = axis.key if axis else None
  data = read_data(snapshot_store(dataset_id, snapshot_id), time_name, names, start, end, axis_name, axis_min, axis_max)
  if flags:
    mask_flagged(data.values, flags)
    data.values = {name: data.values[name] for name in section["variables"]}  # remove the flags that were read but aren't returned
  if periods is None:
    body |= fill(section, data, time_name, axis_name)
  elif blocks:
    body["blocks"] = [fill(section, part, time_name, axis_name) for part in split_by_depths(data, periods)]
  else:
    body |= fill(section, merge_depths(data, periods), time_name, axis_name)

  if format == DataFormat.binary:
    return binary_body(body, time_name)
  if format == DataFormat.csv:
    return csv_body(body, time_name)
  return json_body(body)


def fill(section: dict[str, Any], data: Data, time_name: str, axis_name: str | None) -> dict[str, Any]:
  """A copy of the section with the values of the data, as arrays. The format writers turn them into JSON or bytes."""
  filled = copy.deepcopy(section)
  filled["coordinates"][time_name]["values"] = data.times
  if axis_name is not None:
    filled["coordinates"][axis_name]["values"] = data.axis
  for name, variable in filled["variables"].items():
    variable["values"] = data.values[name]
  return filled


def sections(body: dict[str, Any]) -> list[dict[str, Any]]:
  """The parts of the body that have coordinates and variables: its blocks, or the body itself."""
  return body.get("blocks", [body])


def json_body(body: dict[str, Any]) -> bytes:
  def to_json(values: np.ndarray) -> list[Any]:  # called for each array
    return iso_times(values) if values.dtype.kind == "M" else json_values(values)

  return json.dumps(body, separators=(",", ":"), allow_nan=False, default=to_json).encode()


def binary_body(body: dict[str, Any], time_name: str) -> bytes:
  """The header (the body, with where each array is instead of its values), then the arrays."""
  arrays = []
  for section in sections(body):
    for name, coordinate in section["coordinates"].items():
      if name == time_name:
        # time is milliseconds since 1970-01-01 UTC as float64. "<f8" ensures little-endian float64
        coordinate["unit"] = "milliseconds since 1970-01-01T00:00:00Z"
        times = coordinate["values"].astype("datetime64[ms]")
        milliseconds = times.astype("int64").astype("<f8")
        milliseconds[np.isnat(times)] = np.nan  # a profile's samples may have no time
        arrays.append((coordinate, milliseconds))
      else:
        arrays.append((coordinate, coordinate["values"].astype("<f8")))  # depth or another axis, float64

    # each variable is float32, little-endian, with NaN for missing values
    for variable in section["variables"].values():
      values = variable["values"].astype("<f4")
      values[~np.isfinite(values)] = np.nan
      arrays.append((variable, values))

  # concatenate the arrays into one bytes object
  chunks, offset = [], 0
  for entry, array in arrays:
    entry["values"] = {"dtype": array.dtype.name, "shape": list(array.shape), "offset": offset}
    chunk = array.tobytes()
    chunks.append(chunk + bytes(-len(chunk) % 8))  # the next array starts at a multiple of 8
    offset += len(chunks[-1])

  # the header is the body, with each array replaced by where its values are
  header = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
  header += b" " * (-(4 + len(header)) % 8)  # the arrays start at a multiple of 8

  # bytes: 4 bytes for the length of the header, then the header, then the arrays
  return len(header).to_bytes(4, "little") + header + b"".join(chunks)


def csv_body(body: dict[str, Any], time_name: str) -> bytes:
  """
  A header row, then one row per time step (timeSeries) or sample (profile): each coordinate's and each variable's value, empty
  where it's missing.
  """
  entries = {**body["coordinates"], **body["variables"]}
  names = list(entries)
  # json_values and iso_times have `None` for missing values, which the csv module writes as an empty field
  columns = [iso_times(entry["values"]) if name == time_name else json_values(entry["values"]) for name, entry in entries.items()]

  out = io.StringIO()
  writer = csv.writer(out, lineterminator="\n")
  writer.writerow(names)
  writer.writerows(zip(*columns, strict=True))
  return out.getvalue().encode()


def iso_time(value: datetime) -> str:
  return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def iso_times(times: np.ndarray) -> list[str | None]:
  """
  Times as ISO 8601 strings in UTC, always in milliseconds, e.g. `2024-03-01T00:10:00.000Z`. Finer parts of a time are cut off.
  `None` for a missing time (NaT).
  """
  return [None if time == "NaT" else time + "Z" for time in np.datetime_as_string(times, unit="ms").tolist()]


def json_values(values: np.ndarray) -> list[Any]:
  """Values as (nested) lists, with `None` for values that are missing (NaN) or infinite."""
  if values.dtype.kind == "f":
    missing = ~np.isfinite(values)
    if missing.any():
      return np.where(missing, None, values.astype(object)).tolist()
  return values.tolist()
