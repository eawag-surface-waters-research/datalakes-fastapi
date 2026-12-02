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
from app.file_reading import depth_variable
from app.models import Dataset, File, Parameter, Variable
from app.openapi import PUBLIC_TAG
from app.params import parse_time_range
from app.reading import Data, in_read_pool, mask_flagged, read_data, split_by_depths
from app.repos import snapshot_store
from app.schemas.data import DataResponse

router = APIRouter(tags=["Data"])

SUPPORTED_FEATURE_TYPES = [FeatureType.time_series, FeatureType.time_series_profile]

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
    "mask": False,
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
    "mask": False,
  },
  "coordinates": {
    "time": {"unit": "UTC", "dimensions": ["time"], "values": ["2024-10-30T09:00:00.000Z", "2024-10-30T09:10:00.000Z", "2024-10-30T09:20:00.000Z"]},
  },
  "variables": {
    "air_temperature": {"parameter": "Air Temperature", "unit": "degC", "dimensions": ["time"], "flag_for": None, "values": [10.8, 11.0, 11.1]},
    "wind_speed": {"parameter": "Wind Speed", "unit": "m/s", "dimensions": ["time"], "flag_for": None, "values": [2.9, None, 3.4]},
  },
}

TIME_SERIES_CSV_EXAMPLE = """time,air_temperature,wind_speed
2024-10-30T09:00:00.000Z,10.8,2.9
2024-10-30T09:10:00.000Z,11.0,
2024-10-30T09:20:00.000Z,11.1,3.4
"""

Variables = Annotated[
  str | None,
  Query(
    description="Variables to return, by name, separated by commas. Leave it out for all variables. Coordinates such as time are always returned.",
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
Mask = Annotated[
  bool,
  Query(description="Replace the values flagged as bad with `null`."),
]
Format = Annotated[
  DataFormat,
  Query(description="`json`, `binary` or `csv`. `csv` is only for `timeSeries` datasets."),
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
              "value": TIME_SERIES_PROFILE_EXAMPLE,
            },
          }
        },
        "text/csv": {"schema": {"type": "string"}, "example": TIME_SERIES_CSV_EXAMPLE},
      },
    },
    304: {"description": "The dataset hasn't changed since the `ETag` sent in `If-None-Match`. No body."},
    400: {
      "model": ErrorResponse,
      "description": "The request makes no sense for this dataset, e.g. `start` is after `end`, a variable it doesn't have, "
      "a depth range for a dataset without depth, or `format=csv` for a dataset that isn't a `timeSeries`.",
    },
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist, has no data yet, or is a link dataset."},
    501: {"model": ErrorResponse, "description": "`profile` datasets can't be read yet."},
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
  mask: Mask = False,
  format: Format = DataFormat.json,
  if_none_match: IfNoneMatch = None,
):
  """
  Returns a dataset's values for a time range, a depth range and a set of variables. The dataset's `version` is in the body and in the
  `ETag` header.

  - `timeSeries`: variables have the dimension `time`.
  - `timeSeriesProfile`: variables have the dimensions `time` and `depth`, or only `time` (e.g. a surface temperature). The depths can
    change over time, so instead of `coordinates` and `variables`, the response has
    `blocks`: one per period of constant depths that the time range touches, in time order. Each block has `coordinates` and
    `variables` like a `timeSeries` response, with the time steps of its period and only its depths within `depth_min` and
    `depth_max`.
  - `profile` datasets can't be read yet (501).

  A time range without data returns empty arrays (no blocks for a `timeSeriesProfile`). Missing values are `null`.

  **Masking:** With `mask=true`, the values flagged as bad are replaced by `null`. A non-zero flag means bad.

  **Binary format** (`format=binary`, media type `application/vnd.datalakes.data`): the same document, but each `values` is replaced
  by where its values are, `{"dtype": "float32", "shape": [51240, 48], "offset": 409920}`, also inside the blocks. The body is:

  1. the length of the header in bytes, as a little-endian 32-bit unsigned integer;
  2. the header, the document as UTF-8 JSON, padded with spaces so that what follows starts at a multiple of 8 bytes;
  3. the values of each coordinate and variable, little-endian, at its `offset` from the end of the header, each at a multiple of 8.

  Times are `float64` milliseconds since 1970-01-01 UTC, depths `float64`, and all variables `float32`, with
  NaN for missing values.

  **CSV format** (`format=csv`, media type `text/csv`): one row per time, with a column for the time and one for each variable,
  named after it. Units aren't in the CSV: they're in the JSON. Times are as in the JSON, and a missing value is an empty field.
  Only for `timeSeries` datasets: other feature types have variables on more than one dimension (400 with code `format_not_supported`).

  - **Drafts:** their data can be read like any other.
  - **Link datasets** have no data here (404 with code `link_dataset`). Their data is at their `external_url`.

  **Access:** public.
  """
  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.kind == DatasetKind.link:
    raise ApiError(404, "link_dataset", f"Dataset {dataset_id} is a link dataset. Its data is at {dataset.external_url}")
  if dataset.feature_type not in SUPPORTED_FEATURE_TYPES:
    raise ApiError(501, "not_implemented", f"Data of {dataset.feature_type} datasets can't be read yet")
  if dataset.snapshot_id is None or dataset.time_start is None or dataset.time_end is None:
    raise ApiError(404, "no_data", f"Dataset {dataset_id} has no data yet. Sync it first.")
  if format == DataFormat.csv and dataset.feature_type != FeatureType.time_series:
    raise ApiError(
      400,
      "format_not_supported",
      f"Dataset {dataset_id} is a {dataset.feature_type} dataset. CSV is only for timeSeries datasets.",
    )

  start_time, end_time = parse_time_range(start, end)
  dataset_variables = list((await session.exec(select(Variable).where(Variable.dataset_id == dataset_id).order_by(col(Variable.id)))).all())
  time_variable = next(variable for variable in dataset_variables if variable.role == VariableRole.time)
  depth = depth_variable(dataset_variables, dataset.feature_type)
  check_depth_range(dataset_id, depth, depth_min, depth_max)
  coordinates = [variable for variable in (time_variable, depth) if variable is not None]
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
      "variables": [variable.name for variable in selected],
      "start": iso_time(answered_start),
      "end": iso_time(answered_end),
      "depth_min": depth_min,
      "depth_max": depth_max,
      "mask": mask,
    },
  }

  section: dict[str, Any] = {
    "coordinates": {time_variable.name: {"unit": "UTC", "dimensions": [time_variable.name], "values": None}},
    "variables": {
      variable.name: {
        "parameter": parameter,
        "unit": variable.unit,
        "dimensions": [time_variable.name, depth.name] if has_depth(variable, depth) else [time_variable.name],
        "flag_for": variable.flag_for,
        "values": None,
      }
      for variable, parameter in zip(selected, parameters, strict=True)
    },
  }
  if depth is not None:
    section["coordinates"][depth.name] = {"unit": depth.unit, "dimensions": [depth.name], "values": None}
  periods = None if depth is None else await load_depth_periods(session, dataset_id, start_time, end_time)

  # with `mask`, the flags of the selected data variables need to be read too
  flags = flag_variables(selected, dataset_variables) if mask else {}
  to_read = [*selected, *(flag for flag_list in flags.values() for flag in flag_list)]

  # reading and writing the data both take long for large responses, so both run in the read pool
  names = {variable.name: has_depth(variable, depth) for variable in to_read}
  flag_names = {name: [flag.name for flag in flag_list] for name, flag_list in flags.items()}
  read = (dataset_id, dataset.snapshot_id, time_variable.name, names, start_time, end_time, depth, depth_min, depth_max)
  content = await in_read_pool(read_body, format, body, section, periods, flag_names, *read)
  return Response(content=content, media_type=MEDIA_TYPES[format], headers={"ETag": etag})


def has_depth(variable: Variable, depth: Variable | None) -> bool:
  return depth is not None and depth.name in variable.dimensions


def flag_variables(selected: list[Variable], dataset_variables: list[Variable]) -> dict[str, list[Variable]]:
  """The flag variables of each selected data variable that has any."""
  data_names = {variable.name for variable in selected if variable.role == VariableRole.data}
  flags: dict[str, list[Variable]] = {}
  for variable in dataset_variables:
    if variable.role == VariableRole.flag and variable.flag_for in data_names:
      flags.setdefault(variable.flag_for, []).append(variable)
  return flags


def check_depth_range(dataset_id: int, depth: Variable | None, depth_min: float | None, depth_max: float | None) -> None:
  if depth is None and (depth_min is not None or depth_max is not None):
    raise ApiError(400, "no_depth", f"Dataset {dataset_id} has no depth coordinate, so depth_min and depth_max can't be used")
  if depth_min is not None and depth_max is not None and depth_min > depth_max:
    raise ApiError(400, "invalid_depth_range", f"depth_min ({depth_min:g}) is deeper than depth_max ({depth_max:g})")


def select_variables(dataset_id: int, available: list[Variable], requested: str | None) -> list[Variable]:
  """The requested variables in the order requested, without duplicates. All of them if none are requested."""
  if requested is None:
    return available

  names = list(dict.fromkeys(name.strip() for name in requested.split(",") if name.strip()))
  if not names:
    raise ApiError(422, "validation_error", "variables: Give the names of the variables, separated by commas, or leave it out for all variables")

  by_name = {variable.name: variable for variable in available}
  unknown = [name for name in names if name not in by_name]
  if unknown:
    quoted = ", ".join(f"'{name}'" for name in unknown)
    raise ApiError(
      400,
      "unknown_variable",
      f"Dataset {dataset_id} has no variable{'s' if len(unknown) > 1 else ''} {quoted}. Variables: {', '.join(by_name) or 'none'}",
    )
  return [by_name[name] for name in names]


def etag_matches(if_none_match: str | None, etag: str) -> bool:
  """
  Whether `If-None-Match` holds the ETag: `*`, or a list of ETags that has it, weak (`W/"…"`) or not.
  An ETag without its quotes matches too.
  """
  if not if_none_match:
    return False

  wanted = etag.strip('"')
  return if_none_match.strip() == "*" or any(tag.strip().removeprefix("W/").strip('"') == wanted for tag in if_none_match.split(","))


async def parameter_names(session: SessionDep, variables: Sequence[Variable]) -> list[str | None]:
  """The name of each variable's parameter, `None` for a variable without one."""
  ids = {variable.parameter_id for variable in variables} - {None}
  names = dict((await session.exec(select(Parameter.id, Parameter.name).where(col(Parameter.id).in_(ids)))).all()) if ids else {}
  return [names.get(variable.parameter_id) for variable in variables]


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
  flags: dict[str, list[str]],
  dataset_id: int,
  snapshot_id: str,
  time_name: str,
  names: dict[str, bool],
  start: datetime | None,
  end: datetime | None,
  depth: Variable | None,
  depth_min: float | None,
  depth_max: float | None,
) -> bytes:
  """
  Reads the values of the variables from the dataset's snapshot, puts them into the body, and returns it in the format.
  Without depth `periods` (a timeSeries), the data is one part at the top of the body. With them, it's split into `blocks`.
  With `flags` (data variable -> its flag variables), the flagged values are masked first.
  """
  depth_name = depth.name if depth else None
  data = read_data(snapshot_store(dataset_id, snapshot_id), time_name, names, start, end, depth_name, depth_min, depth_max)
  if flags:
    mask_flagged(data, flags)
    data.values = {name: data.values[name] for name in section["variables"]}  # remove the flags that were read but aren't returned
  if periods is None:
    body |= fill(section, data, time_name, depth_name)
  else:
    body["blocks"] = [fill(section, part, time_name, depth_name) for part in split_by_depths(data, periods)]

  if format == DataFormat.binary:
    return binary_body(body, time_name)
  if format == DataFormat.csv:
    return csv_body(body, time_name)
  return json_body(body)


def fill(section: dict[str, Any], data: Data, time_name: str, depth_name: str | None) -> dict[str, Any]:
  """A copy of the section with the values of the data, as arrays. The format writers turn them into JSON or bytes."""
  filled = copy.deepcopy(section)
  filled["coordinates"][time_name]["values"] = data.times
  if depth_name is not None:
    filled["coordinates"][depth_name]["values"] = data.depths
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
        arrays.append((coordinate, coordinate["values"].astype("datetime64[ms]").astype("int64").astype("<f8")))
      else:
        arrays.append((coordinate, coordinate["values"].astype("<f8")))  # depth, float64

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
  """A header row, then one row per time: the time and each variable's value, empty where it's missing. Only for a timeSeries."""
  names = [time_name, *body["variables"]]
  # json_values has `None` for missing values, which the csv module writes as an empty field
  columns = [iso_times(body["coordinates"][time_name]["values"])] + [json_values(variable["values"]) for variable in body["variables"].values()]

  out = io.StringIO()
  writer = csv.writer(out, lineterminator="\n")
  writer.writerow(names)
  writer.writerows(zip(*columns, strict=True))
  return out.getvalue().encode()


def iso_time(value: datetime) -> str:
  return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def iso_times(times: np.ndarray) -> list[str]:
  """Times as ISO 8601 strings in UTC, always in milliseconds, e.g. `2024-03-01T00:10:00.000Z`. Finer parts of a time are cut off."""
  return [time + "Z" for time in np.datetime_as_string(times, unit="ms").tolist()]


def json_values(values: np.ndarray) -> list[Any]:
  """Values as (nested) lists, with `None` for values that are missing (NaN) or infinite."""
  if values.dtype.kind == "f":
    missing = ~np.isfinite(values)
    if missing.any():
      return np.where(missing, None, values.astype(object)).tolist()
  return values.tolist()
