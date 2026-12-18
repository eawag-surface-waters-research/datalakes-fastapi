import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from sqlmodel import select

from app.cast_store import write_casts
from app.datastore import SourceFile
from app.enums import DatasetKind, DatasetStatus, FeatureType, FileStatus, VariableRole
from app.file_reading import read_cast
from app.inspection import utc_datetime
from app.models import Dataset, File, Parameter, Variable
from app.reading import select_casts
from app.repos import BRANCH, open_or_create_repo
from app.schemas.variables import VariableBase
from app.tests import TEST_PARAMETER_ID
from app.tests.test_file_reading import CAST_DEPTH, CAST_VARIABLES, cast_netcdf

# the casts of the fixture: (time, depths, location)
CASTS = [
  (datetime(2024, 5, 14, 8, 32, tzinfo=UTC), [0.5, 1.0, 1.5], {"latitude": 46.4525, "longitude": 6.589}),
  (datetime(2024, 6, 11, 9, 5, tzinfo=UTC), [np.nan, 0.6, 2.0, 1.0], {}),  # down and up again, without a location
  (datetime(2024, 6, 11, 21, 5, tzinfo=UTC), [0.4], {"latitude": 46.5, "longitude": 6.6}),
  (datetime(2024, 7, 9, 8, 50, 30, tzinfo=UTC), [0.5, 3.0], {"latitude": 46.5, "longitude": 6.6}),
]
TIMES = ["2024-05-14T08:32:00Z", "2024-06-11T09:05:00Z", "2024-06-11T21:05:00Z", "2024-07-09T08:50:30Z"]
QUALITY = VariableBase(
  parameter_id=TEST_PARAMETER_ID, key="temperature_qual", source_name="Temp_qual", role=VariableRole.flag, dimensions=["time"], flag_for="temperature"
)
VARIABLES = [*CAST_VARIABLES, QUALITY]


def cast_values(i: int) -> tuple[list[float], list[float], list[float]]:
  """The sample times (seconds since 1970), temperatures and flags of cast `i`. The last cast's second sample has no time."""
  time, depths, _ = CASTS[i]
  times = [time.timestamp() + second for second in range(len(depths))]
  if i == 3:
    times[1] = np.nan
  return times, list(np.linspace(10, 5, len(depths))), [float(sample % 2) for sample in range(len(depths))]  # every second sample is flagged


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  return tmp_path / "filesystem"


async def add_dataset(session, **values) -> Dataset:
  dataset = Dataset(title="CTD casts", status=DatasetStatus.published, **values)
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


@pytest.fixture
async def casts(session, filesystem, tmp_path) -> Dataset:
  """A built profile dataset with the casts of `CASTS`, its files in the index with their depth range, like a sync leaves it."""
  dataset = await add_dataset(session, feature_type=FeatureType.profile)
  sources = []
  for i, (time, depths, location) in enumerate(CASTS):
    path = tmp_path / f"cast_{i}.nc"
    times, temps, flags = cast_values(i)
    cast_netcdf(path, times, depths, temps, attrs=location, Temp_qual=("time", np.array(flags)))
    samples = read_cast(path, VARIABLES).samples
    sources.append(SourceFile(path=path, time_start=time, time_end=utc_datetime(np.nanmax(samples["time"].values))))
    session.add(
      File(
        dataset_id=dataset.id,
        path=path.name,
        size=path.stat().st_size,
        modified_at=datetime.now(UTC),
        status=FileStatus.ok,
        time_start=time,
        time_end=sources[-1].time_end,
        depth_min=float(np.nanmin(depths)),
        depth_max=float(np.nanmax(depths)),
      )
    )

  repo = open_or_create_repo(dataset.id)
  writer = repo.writable_session(BRANCH)
  written = write_casts(writer, sources, VARIABLES)
  dataset.snapshot_id = writer.commit("build")
  dataset.time_start, dataset.time_end = written.time_start, written.time_end
  session.add(dataset)

  depth = Parameter(key="depth", displayname="Depth", cf_name="depth", unit="m")
  session.add(depth)
  await session.flush()
  for variable in VARIABLES:
    parameter_id = depth.id if variable is CAST_DEPTH else TEST_PARAMETER_ID
    session.add(Variable(dataset_id=dataset.id, **variable.model_dump(exclude={"parameter_id"}), parameter_id=parameter_id))
  await session.commit()
  return dataset


async def get_profiles(client, dataset_id: int, headers: dict | None = None, **params):
  return await client.get(f"/datasets/{dataset_id}/profiles", params=params, headers=headers)


def times_of(response) -> list[str]:
  assert response.status_code == 200, response.json()
  return [cast["time"] for cast in response.json()]


async def test_lists_every_cast_oldest_first(client, casts):
  response = await get_profiles(client, casts.id)
  assert response.status_code == 200
  assert response.json() == [
    {
      "time": TIMES[0],
      "latitude": 46.4525,
      "longitude": 6.589,
      "depth_min": 0.5,
      "depth_max": 1.5,
      "levels": 3,
    },
    {
      "time": TIMES[1],
      "latitude": None,
      "longitude": None,
      "depth_min": 0.6,
      "depth_max": 2.0,
      "levels": 4,
    },
    {
      "time": TIMES[2],
      "latitude": 46.5,
      "longitude": 6.6,
      "depth_min": 0.4,
      "depth_max": 0.4,
      "levels": 1,
    },
    {
      "time": TIMES[3],
      "latitude": 46.5,
      "longitude": 6.6,
      "depth_min": 0.5,
      "depth_max": 3.0,
      "levels": 2,
    },
  ]
  assert response.headers["etag"] == f'"{casts.id}-v{casts.version}"'


async def test_cast_without_a_location_has_the_datasets(client, session, casts):
  casts.latitude, casts.longitude = 47.0, 8.0
  session.add(casts)
  await session.commit()

  locations = [(cast["latitude"], cast["longitude"]) for cast in (await get_profiles(client, casts.id)).json()]
  assert locations == [(46.4525, 6.589), (47.0, 8.0), (46.5, 6.6), (46.5, 6.6)]  # only cast 1's file has no location

  body = (await get_data(client, casts.id, nearest=TIMES[1])).json()
  assert (body["profile"]["latitude"], body["profile"]["longitude"]) == (47.0, 8.0)


@pytest.mark.parametrize(
  ("params", "expected"),
  [
    ({"start": "2024-06-01", "end": "2024-06-30"}, TIMES[1:3]),
    ({"start": "2024-06-11"}, TIMES[1:]),
    ({"end": "2024-06-11"}, TIMES[:3]),  # a date as end is the whole day
    ({"start": TIMES[1], "end": TIMES[1]}, TIMES[1:2]),  # both ends are included
    ({"start": "2024-08-01"}, []),
  ],
)
async def test_casts_in_a_time_range(client, casts, params, expected):
  assert times_of(await get_profiles(client, casts.id, **params)) == expected


@pytest.mark.parametrize(
  ("nearest", "expected"),
  [
    ("2024-05-01", TIMES[0]),  # before the first cast
    ("2024-06-11T10:00:00Z", TIMES[1]),
    ("2024-06-11T20:00:00Z", TIMES[2]),
    ("2024-06-11T15:05:00Z", TIMES[1]),  # exactly between two casts: the earlier one
    (TIMES[2], TIMES[2]),  # a cast's own time
    ("2025-01-01", TIMES[3]),  # after the last cast
    ("2024-06-11T15:05:00+02:00", TIMES[1]),  # with a time zone
  ],
)
async def test_nearest_cast(client, casts, nearest, expected):
  assert times_of(await get_profiles(client, casts.id, nearest=nearest)) == [expected]


@pytest.mark.parametrize(
  ("params", "expected"),
  [
    ({"before": TIMES[2]}, [TIMES[1]]),  # strictly before
    ({"before": "2024-06-11T09:05:01Z"}, [TIMES[1]]),
    ({"before": TIMES[0]}, []),  # nothing before the first cast
    ({"after": TIMES[1]}, [TIMES[2]]),  # strictly after
    ({"after": "2024-06-11T09:04:59Z"}, [TIMES[1]]),
    ({"after": TIMES[3]}, []),  # nothing after the last cast
  ],
)
async def test_cast_before_or_after(client, casts, params, expected):
  assert times_of(await get_profiles(client, casts.id, **params)) == expected


async def test_stepping_through_every_cast(client, casts):
  forward, time = [], "2000-01-01"
  while found := times_of(await get_profiles(client, casts.id, after=time)):
    forward.append(time := found[0])
  assert forward == TIMES

  backward, time = [], "2100-01-01"
  while found := times_of(await get_profiles(client, casts.id, before=time)):
    backward.append(time := found[0])
  assert backward == TIMES[::-1]


@pytest.mark.parametrize(
  "params",
  [
    {"nearest": TIMES[0], "before": TIMES[1]},
    {"before": TIMES[0], "after": TIMES[1]},
    {"nearest": TIMES[0], "start": "2024-01-01"},
    {"after": TIMES[0], "end": "2024-12-31"},
  ],
)
async def test_selections_cant_be_combined(client, casts, params):
  response = await get_profiles(client, casts.id, **params)
  assert response.status_code == 400
  assert response.json() == {
    "detail": "nearest, before and after can't be combined with each other or with start and end",
    "code": "invalid_profile_selection",
  }


async def test_invalid_times(client, casts):
  response = await get_profiles(client, casts.id, start="2024-07-01", end="2024-06-01")
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_time_range"

  response = await get_profiles(client, casts.id, nearest="yesterday")
  assert response.status_code == 422
  assert response.json()["detail"].startswith("nearest: Input should be a date")


async def test_other_feature_types_have_no_casts(client, session):
  dataset = await add_dataset(session, feature_type=FeatureType.time_series_profile)
  response = await get_profiles(client, dataset.id)
  assert response.status_code == 400
  assert response.json() == {
    "detail": f"Dataset {dataset.id} is a timeSeriesProfile dataset and has no casts. Use the data endpoint.",
    "code": "not_profile_dataset",
  }


async def test_datasets_without_casts(client, session):
  response = await get_profiles(client, 999)
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"

  link = await add_dataset(session, kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch/geneva")
  response = await get_profiles(client, link.id)
  assert response.status_code == 404
  assert response.json()["code"] == "link_dataset"

  unbuilt = await add_dataset(session, feature_type=FeatureType.profile)
  response = await get_profiles(client, unbuilt.id)
  assert response.status_code == 404
  assert response.json() == {"detail": f"Dataset {unbuilt.id} has no data yet. Sync it first.", "code": "no_data"}


async def test_unchanged_dataset_answers_304(client, casts):
  etag = f'"{casts.id}-v{casts.version}"'
  response = await get_profiles(client, casts.id, headers={"If-None-Match": etag})
  assert response.status_code == 304
  assert response.headers["etag"] == etag
  assert response.content == b""


async def test_depth_range_of_a_cast_whose_file_isnt_ok(client, session, casts):
  """A cast whose file failed a later check keeps its data until the next build, but the index no longer has its depths."""
  file = (await session.exec(select(File).where(File.dataset_id == casts.id, File.path == "cast_0.nc"))).one()
  file.status = FileStatus.failed
  session.add(file)
  await session.commit()
  first = (await get_profiles(client, casts.id)).json()[0]
  assert (first["depth_min"], first["depth_max"]) == (None, None)


# select_casts on its own

SORTED = np.array(["2024-01-01T00:00", "2024-01-02T00:00", "2024-01-04T00:00"], dtype="datetime64[ns]")


def utc(day: int, hour: int = 0) -> datetime:
  return datetime(2024, 1, day, hour, tzinfo=UTC)


@pytest.mark.parametrize(
  ("selection", "expected"),
  [
    ({}, slice(0, 3)),
    ({"start": utc(2), "end": utc(3)}, slice(1, 2)),
    ({"start": utc(5)}, []),
    ({"nearest": utc(3)}, slice(1, 2)),  # a tie: the earlier cast
    ({"nearest": utc(3, 1)}, slice(2, 3)),
    ({"before": utc(1)}, []),
    ({"after": utc(4)}, []),
  ],
)
def test_select_casts(selection, expected):
  selected = select_casts(SORTED, **selection)
  if expected == []:
    assert len(SORTED[selected]) == 0
  else:
    assert selected == expected


@pytest.mark.parametrize("selection", [{}, {"nearest": utc(1)}, {"before": utc(1)}, {"after": utc(1)}])
def test_select_casts_without_casts(selection):
  times = np.array([], dtype="datetime64[ns]")
  assert len(times[select_casts(times, **selection)]) == 0


# one cast from the data endpoint


async def get_data(client, dataset_id: int, headers: dict | None = None, **params):
  params.setdefault("mask", False)  # the tests compare with the source values, unless they mask
  return await client.get(f"/datasets/{dataset_id}/data", params=params, headers=headers)


def nulls(values) -> list:
  return [None if value is None or (isinstance(value, float) and np.isnan(value)) else value for value in values]


def expected_times(i: int) -> list[str | None]:
  times, _, _ = cast_values(i)
  return [None if np.isnan(time) else datetime.fromtimestamp(time, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") for time in times]


def values_of(body: dict) -> dict[str, list]:
  return {name: entry["values"] for name, entry in [*body["coordinates"].items(), *body["variables"].items()]}


async def test_latest_cast_without_a_selection(client, casts):
  response = await get_data(client, casts.id)
  assert response.status_code == 200, response.json()
  body = response.json()
  assert response.headers["etag"] == f'"{casts.id}-v{casts.version}"'
  assert body["feature_type"] == "profile"
  assert body["query"] == {
    "variables": ["temperature", "temperature_qual"],
    "nearest": None,
    "before": None,
    "after": None,
    "depth_min": None,
    "depth_max": None,
    "axis_min": None,
    "axis_max": None,
    "mask": False,
    "blocks": False,
  }
  assert body["profile"] == {"time": TIMES[3], "latitude": 46.5, "longitude": 6.6, "depth_min": 0.5, "depth_max": 3.0, "levels": 2}
  assert body["coordinates"] == {
    "time": {"unit": "UTC", "dimensions": ["obs"], "values": [TIMES[3].replace("Z", ".000Z"), None]},  # the second sample has no time
    "depth": {"unit": "m", "dimensions": ["obs"], "values": [0.5, 3.0]},
    "pressure": {"unit": "dbar", "dimensions": ["obs"], "values": [0.5 * 1.01, 3.0 * 1.01]},
  }
  assert body["variables"]["temperature"] == {
    "parameter": "Test parameter",
    "unit": "degC",
    "dimensions": ["obs"],
    "flag_for": None,
    "values": [10.0, 5.0],
  }
  assert body["variables"]["temperature_qual"]["flag_for"] == "temperature"


@pytest.mark.parametrize("i", range(len(CASTS)))
async def test_each_cast_has_the_samples_of_its_file(client, casts, i):
  body = (await get_data(client, casts.id, nearest=TIMES[i])).json()
  _, depths, location = CASTS[i]
  _, temps, flags = cast_values(i)
  assert body["profile"]["time"] == TIMES[i]
  assert (body["profile"]["latitude"], body["profile"]["longitude"]) == (location.get("latitude"), location.get("longitude"))
  assert values_of(body) == {
    "time": expected_times(i),
    "depth": nulls(depths),
    "pressure": nulls([depth * 1.01 for depth in depths]),
    "temperature": temps,
    "temperature_qual": flags,
  }


@pytest.mark.parametrize(
  ("params", "expected"),
  [
    ({"nearest": "2024-06-11T15:05:00Z"}, TIMES[1]),  # a tie: the earlier cast
    ({"nearest": "2025-01-01"}, TIMES[3]),
    ({"before": TIMES[2]}, TIMES[1]),
    ({"after": TIMES[2]}, TIMES[3]),
    ({"after": "2024-01-01"}, TIMES[0]),
  ],
)
async def test_selects_one_cast(client, casts, params, expected):
  body = (await get_data(client, casts.id, **params)).json()
  assert body["profile"]["time"] == expected
  key, value = next(iter(params.items()))
  assert body["query"][key] == (value if "T" in value else value + "T00:00:00Z")


async def test_stepping_through_the_casts_with_the_data_endpoint(client, casts):
  seen, response = [], await get_data(client, casts.id, after="2000-01-01")
  while response.status_code == 200:
    seen.append(response.json()["profile"]["time"])
    response = await get_data(client, casts.id, after=seen[-1])
  assert seen == TIMES
  assert response.status_code == 404


@pytest.mark.parametrize(
  ("params", "detail"),
  [
    ({"before": TIMES[0]}, "has no cast before 2024-05-14T08:32:00Z"),
    ({"after": TIMES[3]}, "has no cast after 2024-07-09T08:50:30Z"),
  ],
)
async def test_no_cast_before_the_first_or_after_the_last(client, casts, params, detail):
  response = await get_data(client, casts.id, **params)
  assert response.status_code == 404
  assert response.json() == {"detail": f"Dataset {casts.id} {detail}", "code": "no_cast"}


@pytest.mark.parametrize(
  "params",
  [{"start": "2024-01-01"}, {"end": "2024-12-31"}, {"start": "2024-01-01", "nearest": TIMES[0]}, {"nearest": TIMES[0], "after": TIMES[1]}],
)
async def test_one_cast_only(client, casts, params):
  response = await get_data(client, casts.id, **params)
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_profile_selection"


async def test_depth_range_keeps_the_samples_in_it_in_their_order(client, casts):
  # cast 1 goes down to 2.0 m and up again to 1.0 m; its first sample has no depth
  body = (await get_data(client, casts.id, nearest=TIMES[1], depth_max=1.0)).json()
  assert values_of(body) == {
    "time": [expected_times(1)[1], expected_times(1)[3]],
    "depth": [0.6, 1.0],
    "pressure": [0.606, 1.01],
    "temperature": [cast_values(1)[1][1], cast_values(1)[1][3]],
    "temperature_qual": [1.0, 1.0],
  }
  assert body["profile"]["levels"] == 4  # the whole cast

  body = (await get_data(client, casts.id, nearest=TIMES[1], depth_min=5)).json()
  assert all(values == [] for values in values_of(body).values())


async def test_mask_replaces_flagged_values_with_null(client, casts):
  body = (await get_data(client, casts.id, nearest=TIMES[0], variables="temperature", mask="true")).json()
  assert body["variables"]["temperature"]["values"] == [10.0, None, 5.0]
  assert list(body["variables"]) == ["temperature"]  # the flag was read, but not asked for


async def test_variables_and_coordinates(client, casts):
  body = (await get_data(client, casts.id, variables="temperature_qual")).json()
  assert list(body["variables"]) == ["temperature_qual"]
  assert list(body["coordinates"]) == ["time", "depth", "pressure"]  # always returned

  response = await get_data(client, casts.id, variables="salinity")
  assert response.status_code == 400
  assert response.json()["code"] == "unknown_variable"


async def test_binary_cast_has_the_values_of_the_json(client, casts):
  json_body = (await get_data(client, casts.id, nearest=TIMES[3])).json()
  content = (await get_data(client, casts.id, nearest=TIMES[3], format="binary")).content
  length = int.from_bytes(content[:4], "little")
  header = json.loads(content[4 : 4 + length])
  assert header["profile"] == json_body["profile"]

  def array(entry: dict) -> np.ndarray:
    values = entry["values"]
    return np.frombuffer(content, dtype=values["dtype"], count=int(np.prod(values["shape"])), offset=4 + length + values["offset"])

  time = array(header["coordinates"]["time"])
  assert time[0] == datetime(2024, 7, 9, 8, 50, 30, tzinfo=UTC).timestamp() * 1000
  assert np.isnan(time[1])  # a sample without a time
  assert array(header["coordinates"]["depth"]).tolist() == [0.5, 3.0]
  assert array(header["variables"]["temperature"]).tolist() == [10.0, 5.0]


async def test_csv_has_a_row_per_sample(client, casts):
  response = await get_data(client, casts.id, nearest=TIMES[1], format="csv", variables="temperature")
  assert response.status_code == 200
  assert response.headers["content-type"].startswith("text/csv")
  rows = list(csv.reader(io.StringIO(response.text)))
  assert rows[0] == ["time", "depth", "pressure", "temperature"]
  assert rows[1] == [expected_times(1)[0], "", "", "10.0"]  # the first sample has no depth
  assert len(rows) == 5


async def test_other_feature_types_cant_select_a_cast(client, session, casts):
  dataset = await add_dataset(
    session, feature_type=FeatureType.time_series, snapshot_id=casts.snapshot_id, time_start=casts.time_start, time_end=casts.time_end
  )
  response = await get_data(client, dataset.id, nearest=TIMES[0])
  assert response.status_code == 400
  assert response.json()["code"] == "not_profile_dataset"


async def test_unchanged_cast_answers_304(client, casts):
  etag = f'"{casts.id}-v{casts.version}"'
  response = await get_data(client, casts.id, headers={"If-None-Match": etag}, nearest=TIMES[0])
  assert response.status_code == 304


async def get_latest(client, dataset_id: int, **params):
  params.setdefault("mask", False)
  return await client.get(f"/datasets/{dataset_id}/latest", params=params)


async def test_latest_values_are_those_of_the_latest_cast(client, casts):
  response = await get_latest(client, casts.id)
  assert response.status_code == 200, response.json()
  body = response.json()
  assert body["feature_type"] == "profile"
  assert body["variables"]["temperature"] == {
    "parameter": "Test parameter",
    "unit": "degC",
    "time": TIMES[3],
    "coordinates": {"depth": {"unit": "m", "values": [0.5, 3.0]}},
    "values": [10.0, 5.0],
  }
  assert body["variables"]["temperature_qual"]["values"] == [0.0, 1.0]


async def test_latest_cast_with_mask_has_null_where_flagged(client, casts):
  body = (await get_latest(client, casts.id, mask="true")).json()
  assert body["variables"]["temperature"]["time"] == TIMES[3]
  assert body["variables"]["temperature"]["values"] == [10.0, None]
  assert body["variables"]["temperature_qual"]["values"] == [0.0, 1.0]
