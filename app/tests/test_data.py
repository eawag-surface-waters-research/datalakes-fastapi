import csv
import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from app.datastore import SourceFile, write
from app.enums import DatasetKind, DatasetStatus, FeatureType, FileStatus, VariableRole
from app.file_reading import read_file
from app.inspection import utc_datetime
from app.models import Dataset, File, Parameter, Variable
from app.repos import BRANCH, open_or_create_repo
from app.tests import TEST_PARAMETER_ID

UNIX_UNITS = "seconds since 1970-01-01 00:00:00"
DEC_31 = 1_703_980_800  # 2023-12-31 00:00:00 UTC
JAN_3 = 1_704_240_000  # 2024-01-03 00:00:00 UTC


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  return tmp_path / "filesystem"


@dataclass
class TimeSeries:
  dataset: Dataset
  variables: dict[str, Variable]
  source: xr.Dataset  # the values of the source files, read directly with xarray


def netcdf(path: Path, start: int, steps: int, rng: np.random.Generator) -> Path:
  """A weather station file with a value every 10 minutes. Some temperatures are missing."""
  temp = rng.normal(5, 2, steps)
  temp[rng.random(steps) < 0.1] = np.nan
  ds = xr.Dataset(
    {
      "temp": ("time", temp, {"units": "degC"}),
      "ws": ("time", rng.gamma(2, 1.5, steps), {"units": "m s-1"}),
      "temp_qual": ("time", (rng.random(steps) < 0.2).astype("float64")),
    },
    coords={"time": ("time", start + 600 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


async def add_dataset(session, **values) -> Dataset:
  dataset = Dataset(title="Weather station", status=DatasetStatus.published, **values)
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


async def add_variable(
  session, dataset: Dataset, key: str, source_name: str, role: VariableRole, dimensions: list[str] | None = None, **values
) -> Variable:
  values.setdefault("parameter_id", TEST_PARAMETER_ID)
  variable = Variable(dataset_id=dataset.id, key=key, source_name=source_name, role=role, dimensions=dimensions or ["time"], **values)
  session.add(variable)
  await session.commit()
  await session.refresh(variable)
  return variable


async def build(
  session, dataset: Dataset, variables: list[Variable], paths: list[Path], feature_type=FeatureType.time_series, depths: list[float] | None = None
) -> None:
  """
  Writes the files to the dataset's repository, points the dataset at the snapshot and adds the files to the index as `ok`, with
  their time range and depths, like a sync does.
  """
  files = []
  for path in paths:
    ds = read_file(path, variables, feature_type)
    times = ds["time"].values
    files.append(SourceFile(path=path, time_start=utc_datetime(times.min()), time_end=utc_datetime(times.max())))
    file_depths = ds["depth"].values.tolist() if "depth" in ds else None
    session.add(
      File(
        dataset_id=dataset.id,
        path=path.name,
        size=path.stat().st_size,
        modified_at=datetime.now(UTC),
        status=FileStatus.ok,
        time_start=files[-1].time_start,
        time_end=files[-1].time_end,
        depths=file_depths,
      )
    )

  repo = open_or_create_repo(dataset.id)
  writer = repo.writable_session(BRANCH)
  written = write(writer, files, variables, feature_type, None if depths is None else np.asarray(depths))
  dataset.snapshot_id = writer.commit("build")
  dataset.time_start, dataset.time_end = written.time_start, written.time_end
  dataset.depth_min, dataset.depth_max = written.depth_min, written.depth_max
  session.add(dataset)
  await session.commit()


@pytest.fixture
async def time_series(session, filesystem, tmp_path) -> TimeSeries:
  """A built weather station dataset with two files: Dec 31 2023 to Jan 1 2024, and Jan 3 2024. Two partitions, 2023 and 2024."""
  rng = np.random.default_rng(0)
  paths = [netcdf(tmp_path / "a.nc", DEC_31, 288, rng), netcdf(tmp_path / "b.nc", JAN_3, 144, rng)]

  parameter = Parameter(key="air_temperature", displayname="Air temperature")
  session.add(parameter)
  await session.commit()

  dataset = await add_dataset(session, feature_type=FeatureType.time_series)
  variables = {
    "time": await add_variable(session, dataset, "time", "time", VariableRole.time),
    "temperature": await add_variable(session, dataset, "temperature", "temp", VariableRole.data, unit="degC", parameter_id=parameter.id),
    "wind_speed": await add_variable(session, dataset, "wind_speed", "ws", VariableRole.data, unit="m s-1"),
    "temperature_qual": await add_variable(session, dataset, "temperature_qual", "temp_qual", VariableRole.flag, flag_for="temperature"),
  }
  await build(session, dataset, list(variables.values()), paths)

  source = xr.concat([xr.open_dataset(path).load() for path in paths], dim="time")
  return TimeSeries(dataset=dataset, variables=variables, source=source)


def iso(time: np.datetime64) -> str:
  return np.datetime_as_string(time, unit="ms") + "Z"


def nulls(values: np.ndarray) -> list:
  """The values as the JSON has them: (nested) lists with `None` for NaN."""
  if values.ndim > 1:
    return [nulls(row) for row in values]
  return [None if np.isnan(value) else float(value) for value in values]


async def get_data(client, dataset_id: int, headers: dict[str, str] | None = None, **params):
  params.setdefault("mask", False)  # the tests compare with the source values, unless they mask
  return await client.get(f"/datasets/{dataset_id}/data", params=params, headers=headers)


async def test_values_match_the_source_files(client, time_series):
  """The golden test: for random time windows, the values equal those read directly from the source files."""
  times = time_series.source.time.values
  second = np.timedelta64(1, "s")
  rng = np.random.default_rng(1)
  for _ in range(20):
    first, last = sorted(rng.integers(0, len(times), 2))
    # a window that starts or ends just after or before a time step leaves that time step out
    start_offset, end_offset = rng.choice([0, 1]), rng.choice([0, 1])
    start, end = times[first] + start_offset * second, times[last] - end_offset * second
    response = await get_data(client, time_series.dataset.id, start=iso(start), end=iso(end))
    assert response.status_code == 200

    expected = time_series.source.isel(time=slice(first + start_offset, last + 1 - end_offset))
    body = response.json()
    assert body["coordinates"]["time"]["values"] == [iso(time) for time in expected.time.values]
    assert body["variables"]["temperature"]["values"] == nulls(expected.temp.values)
    assert body["variables"]["wind_speed"]["values"] == nulls(expected.ws.values)
    assert body["variables"]["temperature_qual"]["values"] == nulls(expected.temp_qual.values)


async def test_whole_dataset_by_default(client, time_series):
  dataset = time_series.dataset
  response = await get_data(client, dataset.id)
  assert response.status_code == 200
  assert response.headers["content-type"] == "application/json"
  body = response.json()
  times = time_series.source.time.values

  assert body["coordinates"] == {"time": {"unit": "UTC", "dimensions": ["time"], "values": [iso(time) for time in times]}}
  assert {name: {key: value for key, value in variable.items() if key != "values"} for name, variable in body["variables"].items()} == {
    "temperature": {"parameter": "Air temperature", "unit": "degC", "dimensions": ["time"], "flag_for": None},
    "wind_speed": {"parameter": "Test parameter", "unit": "m s-1", "dimensions": ["time"], "flag_for": None},
    "temperature_qual": {"parameter": "Test parameter", "unit": None, "dimensions": ["time"], "flag_for": "temperature"},
  }
  assert body["variables"]["temperature"]["values"] == nulls(time_series.source.temp.values)
  assert {key: value for key, value in body.items() if key not in ["coordinates", "variables"]} == {
    "dataset_id": dataset.id,
    "version": dataset.version,
    "feature_type": "timeSeries",
    "query": {
      "variables": ["temperature", "wind_speed", "temperature_qual"],
      "start": "2023-12-31T00:00:00Z",
      "end": "2024-01-03T23:50:00Z",
      "depth_min": None,
      "depth_max": None,
      "axis_min": None,
      "axis_max": None,
      "mask": False,
      "blocks": False,
    },
  }


async def test_reads_across_partitions(client, time_series):
  response = await get_data(client, time_series.dataset.id, variables="wind_speed", start="2023-12-31T23:50:00Z", end="2024-01-01T00:10:00Z")
  assert response.status_code == 200
  assert response.json()["coordinates"]["time"]["values"] == ["2023-12-31T23:50:00.000Z", "2024-01-01T00:00:00.000Z", "2024-01-01T00:10:00.000Z"]
  assert len(response.json()["variables"]["wind_speed"]["values"]) == 3


async def test_dates_cover_whole_days(client, time_series):
  response = await get_data(client, time_series.dataset.id, variables="wind_speed", start="2024-01-01", end="2024-01-01")
  assert response.status_code == 200
  body = response.json()
  times = body["coordinates"]["time"]["values"]
  assert (len(times), times[0], times[-1]) == (144, "2024-01-01T00:00:00.000Z", "2024-01-01T23:50:00.000Z")
  assert (body["query"]["start"], body["query"]["end"]) == ("2024-01-01T00:00:00Z", "2024-01-01T23:59:59.999999Z")


@pytest.mark.parametrize(("start", "end"), [("2024-01-02", "2024-01-02"), ("2030-01-01", None), (None, "2020-01-01")])
async def test_period_without_data_is_empty(client, time_series, start, end):
  params = {key: value for key, value in {"start": start, "end": end}.items() if value}
  response = await get_data(client, time_series.dataset.id, **params)
  assert response.status_code == 200
  body = response.json()
  assert body["coordinates"]["time"]["values"] == []
  assert {name: variable["values"] for name, variable in body["variables"].items()} == {"temperature": [], "wind_speed": [], "temperature_qual": []}


async def test_variables_in_the_order_requested(client, time_series):
  response = await get_data(client, time_series.dataset.id, variables="wind_speed, temperature,wind_speed", end="2023-12-31T00:00:00Z")
  assert response.status_code == 200
  assert list(response.json()["variables"]) == ["wind_speed", "temperature"]
  assert response.json()["query"]["variables"] == ["wind_speed", "temperature"]


@pytest.mark.parametrize(
  ("variables", "detail"),
  [
    ("salinity", "has no variable 'salinity'"),
    ("time", "has no variable 'time'"),  # coordinates are always returned, so they aren't variables
    ("temperature,salinity,oxygen", "has no variables 'salinity', 'oxygen'"),
  ],
)
async def test_unknown_variable(client, time_series, variables, detail):
  dataset_id = time_series.dataset.id
  response = await get_data(client, dataset_id, variables=variables)
  assert response.status_code == 400
  assert response.json() == {
    "detail": f"Dataset {dataset_id} {detail}. Variables: temperature, wind_speed, temperature_qual",
    "code": "unknown_variable",
  }


async def test_variables_without_names(client, time_series):
  response = await get_data(client, time_series.dataset.id, variables=" , ")
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


async def test_invalid_times(client, time_series):
  response = await get_data(client, time_series.dataset.id, start="2024-01-03", end="2024-01-01")
  assert response.status_code == 400
  assert response.json() == {"detail": "start (2024-01-03) is after end (2024-01-01)", "code": "invalid_time_range"}

  response = await get_data(client, time_series.dataset.id, start="yesterday")
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


async def test_dataset_without_data(client, session):
  response = await get_data(client, 999)
  assert response.status_code == 404
  assert response.json() == {"detail": "Dataset 999 not found", "code": "not_found"}

  link = await add_dataset(session, kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch/geneva")
  response = await get_data(client, link.id)
  assert response.status_code == 404
  assert response.json() == {
    "detail": f"Dataset {link.id} is a link dataset. Its data is at https://www.alplakes.eawag.ch/geneva",
    "code": "link_dataset",
  }

  unbuilt = await add_dataset(session, feature_type=FeatureType.time_series)
  response = await get_data(client, unbuilt.id)
  assert response.status_code == 404
  assert response.json() == {"detail": f"Dataset {unbuilt.id} has no data yet. Sync it first.", "code": "no_data"}


async def test_dataset_without_feature_type(client, session, time_series):
  time_series.dataset.feature_type = None  # removed after the data was written
  session.add(time_series.dataset)
  await session.commit()
  response = await get_data(client, time_series.dataset.id)
  assert response.status_code == 409
  assert response.json() == {
    "detail": f"Dataset {time_series.dataset.id} has no feature_type, so its data can't be read. Set it and sync it again.",
    "code": "no_feature_type",
  }


async def test_etag_is_the_version(client, session, time_series):
  dataset = time_series.dataset
  response = await get_data(client, dataset.id, variables="temperature")
  etag = f'"{dataset.id}-v{dataset.version}"'
  assert response.headers["etag"] == etag

  for sent in [etag, f"W/{etag}", etag.strip('"'), f'"{dataset.id}-v0", {etag}', "*"]:
    response = await get_data(client, dataset.id, headers={"If-None-Match": sent}, variables="temperature")
    assert response.status_code == 304, sent
    assert response.headers["etag"] == etag
    assert response.content == b""

  for sent in [f'"{dataset.id}-v0"', f'"{dataset.id + 1}-v{dataset.version}"', ""]:
    response = await get_data(client, dataset.id, headers={"If-None-Match": sent}, variables="temperature")
    assert response.status_code == 200, sent

  # a new version of the data
  dataset.version += 1
  session.add(dataset)
  await session.commit()
  response = await get_data(client, dataset.id, headers={"If-None-Match": etag}, variables="temperature")
  assert response.status_code == 200
  assert response.headers["etag"] == f'"{dataset.id}-v{dataset.version}"'
  assert response.json()["version"] == dataset.version


async def test_website_can_read_the_etag(client, time_series):
  """The website runs on another origin, so the ETag must be exposed for its code to read it and send it back."""
  response = await get_data(client, time_series.dataset.id, headers={"Origin": "http://localhost:3000"}, variables="temperature")
  assert response.status_code == 200
  assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
  assert response.headers["access-control-expose-headers"] == "ETag"


async def test_invalid_request_with_matching_etag(client, time_series):
  """A request that makes no sense is refused, even if the data didn't change."""
  dataset = time_series.dataset
  response = await get_data(client, dataset.id, headers={"If-None-Match": f'"{dataset.id}-v{dataset.version}"'}, variables="salinity")
  assert response.status_code == 400


# A thermistor chain (timeSeriesProfile) that was redeployed with other depths


DEPTHS_1 = [0.5, 1.0, 2.0]  # Dec 31 2023 to Jan 1 2024
DEPTHS_2 = [0.5, 1.5, 2.0, 3.0]  # Jan 3 2024
ALL_DEPTHS = [0.5, 1.0, 1.5, 2.0, 3.0]


def profile_netcdf(path: Path, start: int, steps: int, depths: list[float], rng: np.random.Generator, depth_first: bool = False) -> Path:
  """
  A thermistor chain file with a value every 10 minutes at each depth, and a surface temperature. Some temperatures are missing.
  The temperatures have a flag for each value: 0, 1, 2 or missing.
  """
  temp = rng.normal(8, 3, (steps, len(depths)))
  temp[rng.random(temp.shape) < 0.1] = np.nan
  flags = np.random.default_rng(start)  # its own generator, so that the other values don't change
  temp_qual = flags.choice([0.0, 0.0, 0.0, 1.0, 2.0, np.nan], temp.shape)
  dims, values, qual = (("depth", "time"), temp.T, temp_qual.T) if depth_first else (("time", "depth"), temp, temp_qual)
  ds = xr.Dataset(
    {
      "temp": (dims, values, {"units": "degC"}),
      "temp_qual": (dims, qual),
      "surfacetemp": ("time", rng.normal(9, 3, steps), {"units": "degC"}),
    },
    coords={
      "time": ("time", start + 600 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS}),
      "depth": ("depth", np.asarray(depths), {"units": "m"}),
    },
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


@pytest.fixture
async def thermistor_chain(session, filesystem, tmp_path) -> TimeSeries:
  """
  `DEPTHS_1` from Dec 31 2023 to Jan 1 2024, with the temperature stored as (depth, time). `DEPTHS_2` on Jan 3 2024. The store has
  one depth axis with all of them.
  """
  rng = np.random.default_rng(2)
  a = profile_netcdf(tmp_path / "a.nc", DEC_31, 288, DEPTHS_1, rng, depth_first=True)
  b = profile_netcdf(tmp_path / "b.nc", JAN_3, 144, DEPTHS_2, rng)

  dataset = await add_dataset(session, feature_type=FeatureType.time_series_profile)
  variables = {
    "time": await add_variable(session, dataset, "time", "time", VariableRole.time),
    "depth": await add_variable(session, dataset, "depth", "depth", VariableRole.coordinate, unit="m", dimensions=["depth"]),
    "temperature": await add_variable(session, dataset, "temperature", "temp", VariableRole.data, unit="degC", dimensions=["time", "depth"]),
    "surface_temperature": await add_variable(session, dataset, "surface_temperature", "surfacetemp", VariableRole.data, unit="degC"),
    "temperature_qual": await add_variable(
      session, dataset, "temperature_qual", "temp_qual", VariableRole.flag, dimensions=["time", "depth"], flag_for="temperature"
    ),
  }
  await build(session, dataset, list(variables.values()), [a, b], FeatureType.time_series_profile, ALL_DEPTHS)

  # the files joined on all their depths, NaN where a file has no such depth
  files = [xr.open_dataset(path).load().transpose("time", "depth") for path in [a, b]]
  source = xr.concat(files, dim="time", join="outer")
  return TimeSeries(dataset=dataset, variables=variables, source=source)


def blocks(body: dict) -> list[dict]:
  return body["blocks"]


async def test_profile_values_match_the_source_files(client, thermistor_chain):
  """
  The golden test for a timeSeriesProfile, with random time windows and depth ranges, across the change of depths: one block per
  file's depths that the window touches, each with only those depths.
  """
  source = thermistor_chain.source
  times = source.time.values
  rng = np.random.default_rng(3)
  for _ in range(20):
    first, last = sorted(rng.integers(0, len(times), 2))
    depth_min, depth_max = sorted(rng.choice([0.0, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0], 2))
    params = {"start": iso(times[first]), "end": iso(times[last]), "depth_min": depth_min, "depth_max": depth_max}
    response = await get_data(client, thermistor_chain.dataset.id, blocks=True, **params)
    assert response.status_code == 200, params

    # a.nc has the first 288 time steps with DEPTHS_1, b.nc the rest with DEPTHS_2
    # (the files with the same depths in the depth range are one block)
    expected: list[tuple[int, int, list[float]]] = []
    for start, end, depths in [(0, 288, DEPTHS_1), (288, len(times), DEPTHS_2)]:
      rows = (max(first, start), min(last + 1, end))
      in_range = [depth for depth in depths if depth_min <= depth <= depth_max]
      if rows[0] < rows[1]:
        if expected and expected[-1][2] == in_range:
          expected[-1] = (expected[-1][0], rows[1], in_range)
        else:
          expected.append((*rows, in_range))
    expected = [source.isel(time=slice(start, end)).sel(depth=depths) for start, end, depths in expected]

    found = blocks(response.json())
    assert len(found) == len(expected), params
    for block, part in zip(found, expected, strict=True):
      assert block["coordinates"]["time"]["values"] == [iso(time) for time in part.time.values], params
      assert block["coordinates"]["depth"]["values"] == part.depth.values.tolist(), params
      assert block["variables"]["temperature"]["values"] == nulls(part.temp.values), params
      assert block["variables"]["surface_temperature"]["values"] == nulls(part.surfacetemp.values), params


async def test_profile_shape(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True)
  assert response.status_code == 200
  body = response.json()
  assert body["feature_type"] == "timeSeriesProfile"
  assert "coordinates" not in body and "variables" not in body  # they're in the blocks
  assert (body["query"]["depth_min"], body["query"]["depth_max"]) == (None, None)

  first, second = blocks(body)
  assert first["coordinates"]["depth"] == {"unit": "m", "dimensions": ["depth"], "values": DEPTHS_1}
  assert second["coordinates"]["depth"] == {"unit": "m", "dimensions": ["depth"], "values": DEPTHS_2}
  assert (len(first["coordinates"]["time"]["values"]), len(second["coordinates"]["time"]["values"])) == (288, 144)
  for block in [first, second]:
    assert {name: (variable["dimensions"], variable["unit"]) for name, variable in block["variables"].items()} == {
      "temperature": (["time", "depth"], "degC"),
      "surface_temperature": (["time"], "degC"),
      "temperature_qual": (["time", "depth"], None),
    }
  assert np.array(second["variables"]["temperature"]["values"], dtype="float64").shape == (144, len(DEPTHS_2))


async def test_a_window_within_one_period_has_one_block_with_its_depths(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, start="2024-01-03", variables="temperature")
  assert response.status_code == 200
  [block] = blocks(response.json())
  assert block["coordinates"]["depth"]["values"] == DEPTHS_2  # no 1.0 m, which only the earlier file has


async def test_depth_range(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, depth_min=1, depth_max=2, end="2023-12-31T00:00:00Z")
  assert response.status_code == 200
  body = response.json()
  assert (body["query"]["depth_min"], body["query"]["depth_max"]) == (1, 2)
  [block] = blocks(body)
  assert block["coordinates"]["depth"]["values"] == [1.0, 2.0]  # 1.5 m is only in the later file
  expected = thermistor_chain.source.isel(time=[0]).sel(depth=[1.0, 2.0]).temp.values
  assert block["variables"]["temperature"]["values"] == nulls(expected)


async def test_periods_with_the_same_depths_in_the_range_are_one_block(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, depth_max=0.5)  # both files have 0.5 m, and differ deeper
  assert response.status_code == 200
  [block] = blocks(response.json())
  assert block["coordinates"]["depth"]["values"] == [0.5]
  assert len(block["coordinates"]["time"]["values"]) == 288 + 144


async def test_depth_range_without_depths(client, thermistor_chain):
  """The block stays: variables with depth have no values left, the others keep theirs."""
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, depth_min=10, end="2023-12-31T00:10:00Z")
  assert response.status_code == 200
  [block] = blocks(response.json())
  assert block["coordinates"]["depth"]["values"] == []
  assert block["variables"]["temperature"]["values"] == [[], []]
  assert len(block["variables"]["surface_temperature"]["values"]) == 2


async def test_window_without_data_has_no_blocks(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, start="2030-01-01")
  assert response.status_code == 200
  assert blocks(response.json()) == []


async def test_depth_is_a_coordinate(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, variables="depth")
  assert response.status_code == 400
  assert response.json()["code"] == "unknown_variable"


async def test_invalid_depth_ranges(client, time_series, thermistor_chain):
  response = await get_data(client, time_series.dataset.id, depth_max=10)
  assert response.status_code == 400
  assert response.json() == {
    "detail": f"Dataset {time_series.dataset.id} has no depth coordinate, so depth_min and depth_max can't be used",
    "code": "no_depth",
  }

  response = await get_data(client, thermistor_chain.dataset.id, depth_min=10, depth_max=2.5)
  assert response.status_code == 400
  assert response.json() == {"detail": "depth_min (10) is deeper than depth_max (2.5)", "code": "invalid_depth_range"}

  response = await get_data(client, thermistor_chain.dataset.id, depth_min=-1)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


# A spectrometer (timeSeries with a wavelength axis) whose second file has another wavelength range, as in dataset 505
WAVELENGTHS_1 = [400.0, 401.0, 402.0, 403.0, 404.0]
WAVELENGTHS_2 = [402.0, 403.0, 404.0, 405.0, 406.0]
ALL_WAVELENGTHS = sorted(set(WAVELENGTHS_1) | set(WAVELENGTHS_2))


def spectral_netcdf(path: Path, start: int, steps: int, wavelengths: list[float], rng: np.random.Generator) -> Path:
  """A file with spectra every 15 minutes, stored as rsr(wavelength, time) like the WISP station's, a flag, and a setting on time only."""
  shape = (len(wavelengths), steps)
  ds = xr.Dataset(
    {
      "rsr": (("wavelength", "time"), rng.normal(0.02, 0.005, shape), {"units": "1/sr"}),
      "rsr_qual": (("wavelength", "time"), (rng.random(shape) < 0.2).astype("float64")),
      "ed": ("time", rng.integers(0, 2, steps).astype("float64")),
    },
    coords={
      "time": ("time", start + 900 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS}),
      "wavelength": ("wavelength", np.asarray(wavelengths), {"units": "nm"}),
    },
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


@pytest.fixture
async def spectrometer(session, filesystem, tmp_path) -> TimeSeries:
  """`WAVELENGTHS_1` from Dec 31 2023 to Jan 1 2024, `WAVELENGTHS_2` on Jan 3 2024. The store has one axis with all of them."""
  rng = np.random.default_rng(2)
  paths = [spectral_netcdf(tmp_path / "a.nc", DEC_31, 192, WAVELENGTHS_1, rng), spectral_netcdf(tmp_path / "b.nc", JAN_3, 96, WAVELENGTHS_2, rng)]

  dataset = await add_dataset(session, feature_type=FeatureType.time_series)
  variables = {
    "time": await add_variable(session, dataset, "time", "time", VariableRole.time),
    "wavelength": await add_variable(session, dataset, "wavelength", "wavelength", VariableRole.coordinate, unit="nm", dimensions=["wavelength"]),
    "rsr": await add_variable(session, dataset, "rsr", "rsr", VariableRole.data, unit="1/sr", dimensions=["wavelength", "time"]),
    "rsr_qual": await add_variable(session, dataset, "rsr_qual", "rsr_qual", VariableRole.flag, dimensions=["wavelength", "time"], flag_for="rsr"),
    "ed": await add_variable(session, dataset, "ed", "ed", VariableRole.data),
  }
  await build(session, dataset, list(variables.values()), paths, FeatureType.time_series, ALL_WAVELENGTHS)

  # the files joined on all their wavelengths, NaN where a file has no such wavelength
  files = [xr.open_dataset(path).load().transpose("time", "wavelength") for path in paths]
  source = xr.concat(files, dim="time", join="outer", data_vars="all")
  return TimeSeries(dataset=dataset, variables=variables, source=source)


async def test_spectra_shape(client, spectrometer):
  response = await get_data(client, spectrometer.dataset.id)
  assert response.status_code == 200
  body = response.json()
  assert "blocks" not in body  # one axis for all files, unlike a timeSeriesProfile's depths
  assert (body["query"]["axis_min"], body["query"]["axis_max"], body["query"]["depth_min"]) == (None, None, None)
  assert body["coordinates"]["wavelength"] == {"unit": "nm", "dimensions": ["wavelength"], "values": ALL_WAVELENGTHS}
  assert {name: (variable["dimensions"], variable["unit"]) for name, variable in body["variables"].items()} == {
    "rsr": (["time", "wavelength"], "1/sr"),
    "rsr_qual": (["time", "wavelength"], None),
    "ed": (["time"], None),
  }


async def test_spectra_values_match_the_source_files(client, spectrometer):
  source = spectrometer.source
  body = (await get_data(client, spectrometer.dataset.id)).json()
  assert body["coordinates"]["time"]["values"] == [iso(time) for time in source.time.values]
  assert body["variables"]["rsr"]["values"] == nulls(source.rsr.values)
  assert body["variables"]["rsr"]["values"][0][-1] is None  # the first file has no 406 nm
  assert body["variables"]["ed"]["values"] == nulls(source.ed.values)


async def test_axis_range(client, spectrometer):
  source = spectrometer.source
  response = await get_data(client, spectrometer.dataset.id, axis_min=401.5, axis_max=403, start="2024-01-03", variables="rsr,ed")
  assert response.status_code == 200
  body = response.json()
  assert (body["query"]["axis_min"], body["query"]["axis_max"]) == (401.5, 403)
  assert body["coordinates"]["wavelength"]["values"] == [402.0, 403.0]
  expected = source.sel(time=source.time >= np.datetime64("2024-01-03"))
  assert body["variables"]["rsr"]["values"] == nulls(expected.rsr.sel(wavelength=[402.0, 403.0]).values)
  assert body["variables"]["ed"]["values"] == nulls(expected.ed.values)  # variables on time only are kept whole


async def test_axis_range_without_values(client, spectrometer):
  response = await get_data(client, spectrometer.dataset.id, axis_min=1000, start="2024-01-03", end="2024-01-03T00:15:00Z")
  assert response.status_code == 200
  body = response.json()
  assert body["coordinates"]["wavelength"]["values"] == []
  assert body["variables"]["rsr"]["values"] == [[], []]
  assert len(body["variables"]["ed"]["values"]) == 2


async def test_mask_spectra(client, spectrometer):
  source = spectrometer.source
  response = await get_data(client, spectrometer.dataset.id, mask=True, variables="rsr")
  assert response.status_code == 200
  expected = masked(source.rsr, source.rsr_qual)
  assert (expected.isnull() & source.rsr.notnull()).any()  # some values are masked
  assert response.json()["variables"]["rsr"]["values"] == nulls(expected.values)


async def test_invalid_axis_ranges(client, time_series, thermistor_chain, spectrometer):
  for dataset in (time_series.dataset, thermistor_chain.dataset):  # no axis, and a depth axis
    response = await get_data(client, dataset.id, axis_min=400)
    assert response.status_code == 400
    assert response.json() == {
      "detail": f"Dataset {dataset.id} has no axis besides time and depth, so axis_min and axis_max can't be used",
      "code": "no_axis",
    }

  response = await get_data(client, spectrometer.dataset.id, axis_min=500, axis_max=400)
  assert response.status_code == 400
  assert response.json() == {"detail": "axis_min (500) is greater than axis_max (400)", "code": "invalid_axis_range"}

  response = await get_data(client, spectrometer.dataset.id, depth_max=10)  # wavelengths aren't depths
  assert response.status_code == 400
  assert response.json()["code"] == "no_depth"


async def test_variables_with_two_axes(client, session, spectrometer):
  await add_variable(session, spectrometer.dataset, "band", "band", VariableRole.coordinate, dimensions=["band"])
  response = await get_data(client, spectrometer.dataset.id)
  assert response.status_code == 409
  assert response.json()["code"] == "invalid_variables"
  assert "a timeSeries can have at most one coordinate variable on a dimension other than time" in response.json()["detail"]


# masking


def masked(values: xr.DataArray, *flags: xr.DataArray) -> xr.DataArray:
  """The values with NaN where any of the flags isn't 0. A missing flag keeps the value."""
  bad = xr.zeros_like(values, dtype=bool)
  for flag in flags:
    bad = bad | (flag.notnull() & (flag != 0))
  return values.where(~bad)


async def test_mask_replaces_flagged_values_with_null(client, time_series):
  source = time_series.source
  response = await get_data(client, time_series.dataset.id, mask=True)
  assert response.status_code == 200
  body = response.json()
  assert body["query"]["mask"] is True
  expected = masked(source.temp, source.temp_qual)
  assert (expected.isnull() & source.temp.notnull()).any()  # some values are masked
  assert body["variables"]["temperature"]["values"] == nulls(expected.values)

  # a variable without flags, and the flag itself, are as stored
  assert body["variables"]["wind_speed"]["values"] == nulls(source.ws.values)
  assert body["variables"]["temperature_qual"]["values"] == nulls(source.temp_qual.values)


async def test_values_are_masked_by_default(client, time_series):
  response = await client.get(f"/datasets/{time_series.dataset.id}/data")
  body = response.json()
  assert body["query"]["mask"] is True
  assert body["variables"]["temperature"]["values"] == nulls(masked(time_series.source.temp, time_series.source.temp_qual).values)


async def test_latest_is_masked_by_default(client, time_series):
  response = await client.get(f"/datasets/{time_series.dataset.id}/latest", params={"variables": "temperature"})
  expected = await get_latest(client, time_series.dataset.id, variables="temperature", mask=True)
  assert response.status_code == 200, response.text
  assert response.json() == expected.json()


async def test_mask_without_requesting_the_flag(client, time_series):
  source = time_series.source
  response = await get_data(client, time_series.dataset.id, mask=True, variables="temperature")
  assert response.status_code == 200
  body = response.json()
  assert (list(body["variables"]), body["query"]["variables"]) == (["temperature"], ["temperature"])
  assert body["variables"]["temperature"]["values"] == nulls(masked(source.temp, source.temp_qual).values)


async def test_a_flag_added_since_the_build_masks_nothing(client, session, time_series):
  """Until the next build writes a new flag, it's missing, and a missing flag keeps the values."""
  await add_variable(session, time_series.dataset, "wind_speed_qual", "ws_qual", VariableRole.flag, flag_for="wind_speed")
  response = await get_data(client, time_series.dataset.id, mask=True, variables="wind_speed,wind_speed_qual")
  assert response.status_code == 200
  body = response.json()
  assert body["variables"]["wind_speed"]["values"] == nulls(time_series.source.ws.values)
  assert set(body["variables"]["wind_speed_qual"]["values"]) == {None}


async def test_profile_values_on_the_union_of_depths_match_the_source_files(client, thermistor_chain):
  """
  The golden test for a timeSeriesProfile without blocks: one depth axis with the depths of the files the window touches, in the
  depth range, and null where a file didn't have a depth.
  """
  source = thermistor_chain.source
  times = source.time.values
  rng = np.random.default_rng(4)
  for _ in range(20):
    first, last = sorted(rng.integers(0, len(times), 2))
    depth_min, depth_max = sorted(rng.choice([0.0, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0], 2))
    params = {"start": iso(times[first]), "end": iso(times[last]), "depth_min": depth_min, "depth_max": depth_max}
    response = await get_data(client, thermistor_chain.dataset.id, **params)
    assert response.status_code == 200, params
    body = response.json()
    assert "blocks" not in body and body["query"]["blocks"] is False

    # a.nc has the first 288 time steps with DEPTHS_1, b.nc the rest with DEPTHS_2
    touched = [depths for start, end, depths in [(0, 288, DEPTHS_1), (288, len(times), DEPTHS_2)] if max(first, start) < min(last + 1, end)]
    depths = sorted({depth for file_depths in touched for depth in file_depths if depth_min <= depth <= depth_max})
    expected = source.isel(time=slice(first, last + 1)).sel(depth=depths)
    assert body["coordinates"]["time"]["values"] == [iso(time) for time in expected.time.values], params
    assert body["coordinates"]["depth"]["values"] == depths, params
    assert body["variables"]["temperature"]["values"] == nulls(expected.temp.values), params
    assert body["variables"]["surface_temperature"]["values"] == nulls(expected.surfacetemp.values), params


async def test_profile_without_blocks_has_every_depth_with_nulls(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, variables="temperature")
  assert response.status_code == 200
  body = response.json()
  assert body["coordinates"]["depth"] == {"unit": "m", "dimensions": ["depth"], "values": ALL_DEPTHS}
  values = np.array(body["variables"]["temperature"]["values"], dtype="float64")
  assert values.shape == (288 + 144, len(ALL_DEPTHS))
  assert np.isnan(values[:288, ALL_DEPTHS.index(1.5)]).all()  # only the later file has 1.5 m
  assert np.isnan(values[288:, ALL_DEPTHS.index(1.0)]).all()  # only the earlier file has 1.0 m


async def test_profile_without_blocks_has_only_the_depths_of_the_window(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, start="2024-01-03", variables="temperature")
  assert response.status_code == 200
  assert response.json()["coordinates"]["depth"]["values"] == DEPTHS_2  # no 1.0 m, which only the earlier file has


async def test_profile_without_blocks_and_without_data(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, start="2030-01-01", variables="temperature")
  assert response.status_code == 200
  body = response.json()
  assert body["coordinates"]["time"]["values"] == body["coordinates"]["depth"]["values"] == body["variables"]["temperature"]["values"] == []


async def test_blocks_only_for_time_series_profiles(client, time_series):
  response = await get_data(client, time_series.dataset.id, blocks=True)
  assert response.status_code == 400
  assert response.json()["code"] == "blocks_not_supported"


async def test_mask_profile(client, thermistor_chain):
  """The flag masks single values, at the depths of each block."""
  source = thermistor_chain.source
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, mask=True, variables="temperature,surface_temperature")
  assert response.status_code == 200
  expected = masked(source.temp, source.temp_qual).transpose("time", "depth")
  first, second = blocks(response.json())
  for block, rows, depths in [(first, slice(0, 288), DEPTHS_1), (second, slice(288, None), DEPTHS_2)]:
    assert list(block["variables"]) == ["temperature", "surface_temperature"]
    assert block["variables"]["temperature"]["values"] == nulls(expected.isel(time=rows).sel(depth=depths).values)
    assert block["variables"]["surface_temperature"]["values"] == nulls(source.surfacetemp.isel(time=rows).values)
  assert (expected.isnull() & source.temp.notnull()).any()  # some values are masked


# the binary format


def sections(body: dict) -> list[dict]:
  """The parts of a body with coordinates and variables: its blocks (timeSeriesProfile), or the body itself (timeSeries)."""
  return body.get("blocks", [body])


def decode(content: bytes) -> tuple[dict, list[dict[str, np.ndarray]]]:
  """The header and the arrays of each section of a binary body, read like the website does, as views on the buffer."""
  length = int.from_bytes(content[:4], "little")
  header = json.loads(content[4 : 4 + length])
  assert (4 + length) % 8 == 0
  found = []
  for section in sections(header):
    arrays = {}
    for name, entry in [*section["coordinates"].items(), *section["variables"].items()]:
      values = entry["values"]
      assert values["offset"] % 8 == 0
      count = int(np.prod(values["shape"]))
      array = np.frombuffer(content, dtype=np.dtype(values["dtype"]).newbyteorder("<"), count=count, offset=4 + length + values["offset"])
      arrays[name] = array.reshape(values["shape"])
    found.append(arrays)
  return header, found


def as_json(values: np.ndarray) -> list:
  """Binary values as the JSON has them: float32 rounded back to the nearest float64, NaN as `None`."""
  return nulls(values.astype("float64"))


@pytest.mark.parametrize("mask", [False, True])
async def test_binary_time_series_has_the_values_of_the_json(client, time_series, mask):
  await check_binary_matches_json(client, time_series.dataset, sections_expected=1, mask=mask)


@pytest.mark.parametrize("mask", [False, True])
async def test_binary_profile_has_the_values_of_the_json(client, thermistor_chain, mask):
  await check_binary_matches_json(client, thermistor_chain.dataset, sections_expected=1, mask=mask)


@pytest.mark.parametrize("mask", [False, True])
async def test_binary_profile_blocks_have_the_values_of_the_json(client, thermistor_chain, mask):
  # the window spans the change of depths
  await check_binary_matches_json(client, thermistor_chain.dataset, sections_expected=2, mask=mask, blocks=True)


async def check_binary_matches_json(client, dataset: Dataset, sections_expected: int, mask: bool, **extra) -> None:
  params = {"start": "2023-12-31T23:00:00Z", "end": "2024-01-03T01:00:00Z", "mask": mask, **extra}
  json_body = (await get_data(client, dataset.id, **params)).json()
  response = await get_data(client, dataset.id, format="binary", **params)
  assert response.status_code == 200
  assert response.headers["content-type"] == "application/vnd.datalakes.data"
  assert response.headers["etag"] == f'"{dataset.id}-v{dataset.version}"'
  header, found = decode(response.content)

  # the header is the JSON document with where each array is instead of its values, and times in milliseconds
  outside = {key: value for key, value in json_body.items() if key not in ["coordinates", "variables", "blocks"]}
  assert {key: value for key, value in header.items() if key not in ["coordinates", "variables", "blocks"]} == outside
  assert len(sections(header)) == len(sections(json_body)) == sections_expected

  for section, arrays, json_section in zip(sections(header), found, sections(json_body), strict=True):
    time = section["coordinates"]["time"]
    assert time["unit"] == "milliseconds since 1970-01-01T00:00:00Z"
    assert time["values"]["dtype"] == "float64"
    times = [datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") for ms in arrays["time"]]
    assert times == json_section["coordinates"]["time"]["values"]

    for name, variable in json_section["variables"].items():
      entry = section["variables"][name]
      assert {key: value for key, value in entry.items() if key != "values"} == {key: value for key, value in variable.items() if key != "values"}
      assert entry["values"]["dtype"] == "float32"
      expected = np.array(variable["values"], dtype="float64").astype("float32")  # None becomes NaN
      assert as_json(arrays[name]) == as_json(expected), name

    for name, coordinate in json_section["coordinates"].items():  # the second axis, e.g. depth or wavelength
      if name != "time":
        assert section["coordinates"][name]["values"]["dtype"] == "float64"
        assert arrays[name].tolist() == coordinate["values"]
        for variable_name, variable in json_section["variables"].items():
          if variable["dimensions"] == ["time", name]:
            assert section["variables"][variable_name]["values"]["shape"] == [len(times), len(arrays[name])]


@pytest.mark.parametrize("mask", [False, True])
async def test_binary_spectra_have_the_values_of_the_json(client, spectrometer, mask):
  await check_binary_matches_json(client, spectrometer.dataset, sections_expected=1, mask=mask)


async def test_binary_without_data(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, blocks=True, format="binary", start="2030-01-01", variables="temperature")
  assert response.status_code == 200
  header, found = decode(response.content)
  assert (header["blocks"], found) == ([], [])


# the CSV format


@pytest.mark.parametrize("mask", [False, True])
async def test_csv_has_the_values_of_the_json(client, time_series, mask):
  params = {"start": "2023-12-31T23:00:00Z", "end": "2024-01-03T01:00:00Z", "mask": mask}
  json_body = (await get_data(client, time_series.dataset.id, **params)).json()
  response = await get_data(client, time_series.dataset.id, format="csv", **params)
  assert response.status_code == 200
  assert response.headers["content-type"] == "text/csv; charset=utf-8"
  assert response.headers["etag"] == f'"{time_series.dataset.id}-v{time_series.dataset.version}"'

  rows = list(csv.reader(io.StringIO(response.text)))
  assert rows[0] == ["time", "temperature", "wind_speed", "temperature_qual"]
  columns = list(zip(*rows[1:], strict=True))
  assert list(columns[0]) == json_body["coordinates"]["time"]["values"]
  for column, variable in zip(columns[1:], json_body["variables"].values(), strict=True):
    assert [float(value) if value else None for value in column] == variable["values"]
  assert "" in columns[1]  # some temperatures are missing


async def test_csv_in_the_order_requested(client, time_series):
  response = await get_data(
    client, time_series.dataset.id, format="csv", variables="wind_speed,temperature", start="2024-01-03", end="2024-01-03T00:10:00Z"
  )
  assert response.text.splitlines()[0] == "time,wind_speed,temperature"
  assert [row.split(",")[0] for row in response.text.splitlines()[1:]] == ["2024-01-03T00:00:00.000Z", "2024-01-03T00:10:00.000Z"]


async def test_csv_without_data(client, time_series):
  response = await get_data(client, time_series.dataset.id, format="csv", start="2030-01-01", variables="temperature")
  assert response.status_code == 200
  assert response.text == "time,temperature\n"


async def test_csv_only_for_time_series(client, thermistor_chain):
  response = await get_data(client, thermistor_chain.dataset.id, format="csv")
  assert response.status_code == 400
  assert response.json()["code"] == "format_not_supported"


async def test_csv_not_for_spectra(client, spectrometer):
  response = await get_data(client, spectrometer.dataset.id, format="csv")
  assert response.status_code == 400
  assert response.json() == {
    "detail": f"Dataset {spectrometer.dataset.id} has the axis 'wavelength' besides time. CSV is only for timeSeries without one, and for profile datasets.",
    "code": "format_not_supported",
  }


async def test_unknown_format(client, time_series):
  response = await get_data(client, time_series.dataset.id, format="xml")
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


# The latest values


async def get_latest(client, dataset_id: int, headers: dict[str, str] | None = None, **params):
  params.setdefault("mask", False)
  return await client.get(f"/datasets/{dataset_id}/latest", params=params, headers=headers)


def iso_seconds(time: np.datetime64) -> str:
  return np.datetime_as_string(time, unit="s") + "Z"


def last_valid(values: xr.DataArray) -> xr.DataArray:
  """The values at the last time step with any valid value."""
  valid = values.notnull()
  if values.ndim > 1:
    valid = valid.any(dim=[dim for dim in values.dims if dim != "time"])
  return values.isel(time=int(np.flatnonzero(valid.values)[-1]))


async def test_latest_values_of_a_time_series(client, time_series):
  response = await get_latest(client, time_series.dataset.id)
  assert response.status_code == 200, response.json()
  body = response.json()
  assert response.headers["etag"] == f'"{time_series.dataset.id}-v{time_series.dataset.version}"'
  assert {key: body[key] for key in ("dataset_id", "version", "feature_type")} == {
    "dataset_id": time_series.dataset.id,
    "version": time_series.dataset.version,
    "feature_type": "timeSeries",
  }
  assert list(body["variables"]) == ["temperature", "wind_speed", "temperature_qual"]

  for key, source_name in [("temperature", "temp"), ("wind_speed", "ws"), ("temperature_qual", "temp_qual")]:
    expected = last_valid(time_series.source[source_name])
    assert body["variables"][key]["time"] == iso_seconds(expected.time.values), key
    assert body["variables"][key]["coordinates"] == {}
    assert body["variables"][key]["values"] == float(expected.values)

  assert body["variables"]["temperature"]["parameter"] == "Air temperature"
  assert body["variables"]["temperature"]["unit"] == "degC"


async def test_latest_variables_in_the_order_requested(client, time_series):
  response = await get_latest(client, time_series.dataset.id, variables="wind_speed,temperature")
  assert list(response.json()["variables"]) == ["wind_speed", "temperature"]

  response = await get_latest(client, time_series.dataset.id, variables="salinity")
  assert response.status_code == 400
  assert response.json() == {
    "detail": f"Dataset {time_series.dataset.id} has no variable 'salinity'. Variables: temperature, wind_speed, temperature_qual",
    "code": "unknown_variable",
  }


async def test_latest_of_a_variable_without_a_valid_value(client, session, time_series):
  await add_variable(session, time_series.dataset, "humidity", "rh", VariableRole.data, unit="%")  # added since the build
  response = await get_latest(client, time_series.dataset.id, variables="humidity")
  assert response.json()["variables"]["humidity"] == {
    "parameter": "Test parameter",
    "unit": "%",
    "time": None,
    "coordinates": {},
    "values": None,
  }


async def test_latest_of_a_dataset_without_data(client, session):
  response = await get_latest(client, 999)
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"

  link = await add_dataset(session, kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch/geneva")
  response = await get_latest(client, link.id)
  assert response.status_code == 404
  assert response.json()["code"] == "link_dataset"

  unbuilt = await add_dataset(session, feature_type=FeatureType.time_series)
  response = await get_latest(client, unbuilt.id)
  assert response.status_code == 404
  assert response.json()["code"] == "no_data"


async def test_latest_of_an_unchanged_dataset_answers_304(client, time_series):
  dataset = time_series.dataset
  response = await get_latest(client, dataset.id, headers={"If-None-Match": f'"{dataset.id}-v{dataset.version}"'})
  assert response.status_code == 304
  assert response.content == b""


async def test_latest_with_mask_is_the_last_value_not_flagged(client, time_series):
  source = time_series.source
  response = await get_latest(client, time_series.dataset.id, mask=True)
  assert response.status_code == 200, response.json()
  variables = response.json()["variables"]

  expected = last_valid(masked(source.temp, source.temp_qual))
  assert variables["temperature"]["time"] == iso_seconds(expected.time.values)
  assert variables["temperature"]["values"] == float(expected.values)
  assert variables["temperature_qual"]["time"] == iso_seconds(last_valid(source.temp_qual).time.values)  # flags aren't masked


async def test_latest_profile_with_mask_has_null_where_flagged(client, thermistor_chain):
  source = thermistor_chain.source
  response = await get_latest(client, thermistor_chain.dataset.id, mask=True, variables="temperature")
  assert response.status_code == 200, response.json()
  temperature = response.json()["variables"]["temperature"]

  expected = last_valid(masked(source.temp, source.temp_qual)).sel(depth=DEPTHS_2)
  assert temperature["time"] == iso_seconds(expected.time.values)
  assert temperature["values"] == nulls(expected.values)


async def test_latest_profile_of_a_thermistor_chain_has_the_depths_of_its_period(client, thermistor_chain):
  response = await get_latest(client, thermistor_chain.dataset.id)
  assert response.status_code == 200, response.json()
  variables = response.json()["variables"]

  expected = last_valid(thermistor_chain.source.temp).sel(depth=DEPTHS_2)
  assert variables["temperature"]["time"] == iso_seconds(expected.time.values)
  assert variables["temperature"]["coordinates"] == {"depth": {"unit": "m", "values": DEPTHS_2}}
  assert variables["temperature"]["values"] == nulls(expected.values)
  assert variables["temperature_qual"]["coordinates"] == {"depth": {"unit": "m", "values": DEPTHS_2}}

  surface = last_valid(thermistor_chain.source.surfacetemp)
  assert variables["surface_temperature"]["time"] == iso_seconds(surface.time.values)
  assert variables["surface_temperature"]["coordinates"] == {}
  assert variables["surface_temperature"]["values"] == float(surface.values)


async def test_latest_profile_in_an_earlier_period_has_its_depths(client, session, tmp_path, filesystem):
  """The temperatures of the last file are all missing, so the latest profile is in the first period, with its depths."""
  rng = np.random.default_rng(3)
  a = profile_netcdf(tmp_path / "a.nc", DEC_31, 288, DEPTHS_1, rng)
  b = profile_netcdf(tmp_path / "b_full.nc", JAN_3, 144, DEPTHS_2, rng)
  with xr.open_dataset(b) as ds:
    without = ds.load()
  without["temp"][:] = np.nan
  without.to_netcdf(tmp_path / "b.nc")

  dataset = await add_dataset(session, feature_type=FeatureType.time_series_profile)
  variables = [
    await add_variable(session, dataset, "time", "time", VariableRole.time),
    await add_variable(session, dataset, "depth", "depth", VariableRole.coordinate, unit="m", dimensions=["depth"]),
    await add_variable(session, dataset, "temperature", "temp", VariableRole.data, unit="degC", dimensions=["time", "depth"]),
  ]
  await build(session, dataset, variables, [a, tmp_path / "b.nc"], FeatureType.time_series_profile, ALL_DEPTHS)

  response = await get_latest(client, dataset.id)
  temperature = response.json()["variables"]["temperature"]
  expected = last_valid(xr.open_dataset(a).temp)
  assert temperature["time"] == iso_seconds(expected.time.values)
  assert temperature["coordinates"] == {"depth": {"unit": "m", "values": DEPTHS_1}}
  assert temperature["values"] == nulls(expected.values)


async def test_latest_spectrum_has_every_wavelength(client, spectrometer: TimeSeries):
  response = await get_latest(client, spectrometer.dataset.id, variables="rsr,ed")
  assert response.status_code == 200, response.json()
  variables = response.json()["variables"]

  expected = last_valid(spectrometer.source.rsr)
  assert variables["rsr"]["time"] == iso_seconds(expected.time.values)
  assert variables["rsr"]["coordinates"] == {"wavelength": {"unit": "nm", "values": expected.wavelength.values.tolist()}}
  assert variables["rsr"]["values"] == nulls(expected.values)
  assert variables["ed"]["coordinates"] == {}
