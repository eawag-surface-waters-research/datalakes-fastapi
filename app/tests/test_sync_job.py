import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY

import numpy as np
import pytest
import xarray as xr
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import repos
from app.enums import FeatureType, FileStatus, JobStatus, JobType, VariableRole
from app.models import Coverage, Dataset, Job, Parameter, Source, Variable
from app.repos import BRANCH, open_repo, snapshot_store
from app.storage import repo_dir
from app.tests import TEST_PARAMETER_ID
from app.tests.test_fetch import Bucket, add_dataset, fetch, index, result


@pytest.fixture
def bucket(s3_endpoint):
  bucket = Bucket(s3_endpoint)
  yield bucket
  try:
    bucket.purge()
  except subprocess.CalledProcessError:
    pass  # the test removed every file already


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  return tmp_path / "filesystem"


UNIX_UNITS = "seconds since 1970-01-01 00:00:00"
START = 1_700_000_000  # 2023-11-14 22:13:20 UTC
START_2024 = 1_710_000_000  # 2024-03-09 16:00:00 UTC


def netcdf(tmp_path: Path, start: int = START, temp_units: str = "degC", temp_name: str = "temp", steps: int = 2, offset: float = 0.0) -> bytes:
  """A small time series file with a value every 10 minutes, as bytes to upload. `offset` is added to the values."""
  ds = xr.Dataset(
    {temp_name: ("time", np.linspace(10.5, 11.0, steps) + offset, {"units": temp_units})},
    coords={"time": ("time", start + 600 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS})},
  )
  if offset:
    ds.attrs["comment"] = f"corrected by {offset}. " * 100  # a different size, so the source counts it as changed
  path = tmp_path / f"{start}-{temp_units}-{temp_name}-{steps}-{offset}.nc"
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path.read_bytes()


async def add_variables(engine: AsyncEngine, dataset_id: int) -> None:
  async with AsyncSession(engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="temperature",
        source_name="temp",
        role=VariableRole.data,
        dimensions=["time"],
        unit="degC",
      )
    )
    await session.commit()


async def mark_built(engine: AsyncEngine, dataset_id: int) -> None:
  async with AsyncSession(engine) as session:
    dataset = await session.get(Dataset, dataset_id)
    assert dataset is not None
    dataset.built_at = datetime.now(UTC)
    session.add(dataset)
    await session.commit()


async def get_dataset(engine: AsyncEngine, dataset_id: int) -> Dataset:
  async with AsyncSession(engine) as session:
    dataset = await session.get(Dataset, dataset_id)
    assert dataset is not None
    return dataset


async def built_at(engine: AsyncEngine, dataset_id: int) -> datetime | None:
  return (await get_dataset(engine, dataset_id)).built_at


async def sync(engine: AsyncEngine, make_worker, dataset_id: int) -> Job:
  return await fetch(engine, make_worker, dataset_id, JobType.sync)


async def read_data(engine: AsyncEngine, dataset_id: int) -> xr.Dataset:
  """The dataset's data, as the snapshot it points at has it."""
  dataset = await get_dataset(engine, dataset_id)
  assert dataset.snapshot_id is not None
  return xr.open_zarr(snapshot_store(dataset_id, dataset.snapshot_id), consolidated=False, chunks=None).load()


async def coverage(engine: AsyncEngine, dataset_id: int, masked: bool = False) -> dict[str, list[tuple[datetime, datetime]]]:
  """The dataset's coverage: the intervals of each variable, by its key. With `masked`, that with the flagged values masked."""
  async with AsyncSession(engine) as session:
    query = select(Variable.key, Coverage.start, Coverage.end).join(Variable).where(Coverage.dataset_id == dataset_id, Coverage.masked == masked)
    rows = (await session.exec(query.order_by(Variable.key, Coverage.start))).all()
  by_key: dict[str, list[tuple[datetime, datetime]]] = {}
  for key, start, end in rows:
    by_key.setdefault(key, []).append((start, end))
  return by_key


def at(seconds: int) -> datetime:
  return datetime.fromtimestamp(seconds, UTC)


def commits(dataset_id: int) -> int:
  """The number of snapshots on the repository's branch, including the empty one it starts with. 0 without a repository."""
  repo = open_repo(dataset_id)
  return 0 if repo is None else len(list(repo.ancestry(branch=BRANCH)))


def archive_paths(filesystem: Path, dataset_id: int) -> list[str]:
  return [str(path.relative_to(filesystem / "raw" / str(dataset_id))) for path in (filesystem / "raw" / str(dataset_id)).iterdir()]


def sync_result(**counts) -> dict:
  empty = {"files_checked": 0, "files_ignored": 0, "files_failed": [], "write": None, "written_from": None, "snapshot_id": None, "version": 1}
  return result() | empty | counts


DAY_2 = "2023-11-15T22:13:20Z"  # START + 1 day, as the job's result has it
DAY_3 = "2023-11-16T22:13:20Z"  # START + 2 days


async def test_sync_writes_the_data(worker_engine, make_worker, bucket, filesystem, tmp_path):
  a, b = netcdf(tmp_path), netcdf(tmp_path, start=START + 86_400)
  bucket.put("a.nc", a)
  bucket.put("b.nc", b)
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(files_new=2, bytes_copied=len(a) + len(b), files_checked=2, write="all", snapshot_id=ANY, version=2)
  assert job.log.startswith("Listing the source\n")
  assert "Checking 2 archived files against 2 variables" in job.log
  assert job.log.endswith(
    "Writing the data\nWrote all data, 4 time steps, as the dataset has never been built\nComputed the availability of 1 variables: 2 intervals over all variables\n"
    "Switched to the new data, the dataset's version is now 2"
  )
  assert set(archive_paths(filesystem, dataset_id)) == {"a.nc", "b.nc"}

  files = await index(worker_engine, dataset_id)
  assert {path: (file.status, file.error) for path, file in files.items()} == {"a.nc": (FileStatus.ok, None), "b.nc": (FileStatus.ok, None)}
  assert (files["a.nc"].time_start, files["a.nc"].time_end) == (
    datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
    datetime(2023, 11, 14, 22, 23, 20, tzinfo=UTC),
  )
  assert files["b.nc"].time_start == datetime(2023, 11, 15, 22, 13, 20, tzinfo=UTC)

  assert (await read_data(worker_engine, dataset_id))["temperature"].values.tolist() == [10.5, 11.0, 10.5, 11.0]
  dataset = await get_dataset(worker_engine, dataset_id)
  assert dataset.built_at is not None
  assert dataset.snapshot_id == job.result["snapshot_id"]
  assert (dataset.time_start, dataset.time_end, dataset.version) == (
    datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
    datetime(2023, 11, 15, 22, 23, 20, tzinfo=UTC),
    2,
  )
  assert open_repo(dataset_id).lookup_snapshot(dataset.snapshot_id).metadata == {"job_id": job.id}
  # a day between the files is a gap
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START + 600)), (at(START + 86_400), at(START + 86_400 + 600))]}
  assert await coverage(worker_engine, dataset_id, masked=True) == await coverage(worker_engine, dataset_id)  # no flags: the same masked


async def test_sync_warns_about_unused_variables(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path, temp_name="extra"))
  dataset_id = await add_dataset(worker_engine, bucket)
  async with AsyncSession(worker_engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    await session.commit()

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Warning: a.nc: variables not used by the dataset: extra" in job.log


async def test_new_dataset_fails_on_one_bad_file(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, temp_units="K"))
  bucket.put("c.nc", netcdf(tmp_path, start=START + 2 * 86_400, temp_units="K"))
  bucket.put("notes.txt", "not data")
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    "Nothing was built: 3 of 4 files failed the checks\n"
    "- 2 of 4 files: variable 'temp' (source of 'temperature') has units 'K', expected 'degC' (e.g. b.nc)\n"
    "- 1 of 4 files: not a NetCDF file (.nc) (notes.txt)"
  )
  assert job.result is not None
  assert job.result["files_checked"] == 4
  assert job.result["files_ignored"] == 0
  assert job.result["files_failed"] == [
    {"path": "b.nc", "error": "variable 'temp' (source of 'temperature') has units 'K', expected 'degC'"},
    {"path": "c.nc", "error": "variable 'temp' (source of 'temperature') has units 'K', expected 'degC'"},
    {"path": "notes.txt", "error": "not a NetCDF file (.nc)"},
  ]
  assert "Writing the data" not in job.log

  files = await index(worker_engine, dataset_id)
  assert {path: file.status for path, file in files.items()} == {
    "a.nc": FileStatus.new,
    "b.nc": FileStatus.failed,
    "c.nc": FileStatus.failed,
    "notes.txt": FileStatus.failed,
  }
  assert files["b.nc"].error == "variable 'temp' (source of 'temperature') has units 'K', expected 'degC'"
  assert files["a.nc"].error is None
  assert await built_at(worker_engine, dataset_id) is None
  assert (await get_dataset(worker_engine, dataset_id)).snapshot_id is None
  assert not repo_dir(dataset_id).exists()


async def test_new_dataset_checks_every_file_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path, temp_units="K"))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.failed

  # fixing the variable: the unchanged file is checked again, as the dataset hasn't been built yet, and its error goes away
  async with AsyncSession(worker_engine) as session:
    variable = (await session.exec(select(Variable).where(Variable.dataset_id == dataset_id, Variable.key == "temperature"))).one()
    variable.unit = "K"
    session.add(variable)
    await session.commit()

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(files_unchanged=1, files_checked=1, write="all", snapshot_id=ANY, version=2)
  file = (await index(worker_engine, dataset_id))["a.nc"]
  assert (file.status, file.error) == (FileStatus.ok, None)
  assert (await read_data(worker_engine, dataset_id))["time"].size == 2


async def test_built_dataset_skips_bad_files_and_ignores_other_formats(worker_engine, make_worker, bucket, filesystem, tmp_path):
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await mark_built(worker_engine, dataset_id)
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, temp_name="temperature"))
  bucket.put("notes.txt", "not data")

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == "1 of 3 new files failed the checks and were skipped\n- 1 of 3 files: no variable 'temp' (source of 'temperature') (b.nc)"
  assert job.result is not None
  assert (job.result["files_checked"], job.result["files_ignored"]) == (3, 1)
  assert job.result["files_failed"] == [{"path": "b.nc", "error": "no variable 'temp' (source of 'temperature')"}]
  assert (job.result["write"], job.result["version"]) == ("all", 2)  # a.nc was written all the same
  assert "Ignored 1 files that aren't NetCDF, e.g. notes.txt" in job.log

  files = await index(worker_engine, dataset_id)
  assert {path: file.status for path, file in files.items()} == {"a.nc": FileStatus.ok, "b.nc": FileStatus.failed, "notes.txt": FileStatus.ignored}
  assert files["notes.txt"].error == "not a NetCDF file (.nc)"
  # the file that passed was written all the same
  assert (await read_data(worker_engine, dataset_id))["temperature"].size == 2


async def test_built_dataset_succeeds_with_only_ignored_files(worker_engine, make_worker, bucket, filesystem, tmp_path):
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await mark_built(worker_engine, dataset_id)
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("notes.txt", "not data")

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["files_checked"], job.result["files_ignored"], job.result["files_failed"]) == (2, 1, [])


async def test_built_dataset_checks_only_new_files(worker_engine, make_worker, bucket, filesystem, tmp_path):
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await mark_built(worker_engine, dataset_id)
  bucket.put("bad.nc", netcdf(tmp_path, temp_units="K"))
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.failed

  # the failed file isn't checked again until it changes in the source
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["files_checked"] == 0

  fixed = netcdf(tmp_path, start=START + 86_400, steps=3)
  assert len(fixed) != len(netcdf(tmp_path, temp_units="K"))
  bucket.put("bad.nc", fixed)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["files_checked"] == 1
  assert (await index(worker_engine, dataset_id))["bad.nc"].status == FileStatus.ok
  assert (await read_data(worker_engine, dataset_id))["time"].size == 3


async def get_source(engine: AsyncEngine, dataset_id: int) -> Source:
  async with AsyncSession(engine) as session:
    return (await session.exec(select(Source).where(Source.dataset_id == dataset_id))).one()


async def test_a_successful_sync_is_recorded_on_the_source(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await get_source(worker_engine, dataset_id)).last_synced_at is None

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  source = await get_source(worker_engine, dataset_id)
  assert job.started_at is not None and job.finished_at is not None
  assert source.last_synced_at is not None and job.started_at <= source.last_synced_at <= job.finished_at
  assert source.updated_at == source.created_at  # a sync doesn't change the source

  # a sync without anything new is successful too
  first = source.last_synced_at
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  last_synced_at = (await get_source(worker_engine, dataset_id)).last_synced_at
  assert last_synced_at is not None and last_synced_at > first


async def test_a_failed_sync_isnt_recorded_on_the_source(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  synced = (await get_source(worker_engine, dataset_id)).last_synced_at

  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, temp_units="K"))  # fails the checks
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert (await get_source(worker_engine, dataset_id)).last_synced_at == synced


async def test_sync_without_variables_fails(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no variables. Fetch, inspect and create the variables, then rebuild it."
  assert set(await index(worker_engine, dataset_id)) == {"a.nc"}  # the fetch ran
  assert await built_at(worker_engine, dataset_id) is None


async def test_second_sync_processes_only_the_changes(worker_engine, make_worker, bucket, filesystem, tmp_path):
  a, b, c = netcdf(tmp_path), netcdf(tmp_path, start=START + 86_400), netcdf(tmp_path, start=START + 2 * 86_400)
  bucket.put("a.nc", a)
  bucket.put("b.nc", b)
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  first = await sync(worker_engine, make_worker, dataset_id)

  bucket.put("c.nc", c)
  bucket.remove("b.nc")
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(
    files_new=1,
    files_removed=1,
    files_unchanged=1,
    bytes_copied=len(c),
    files_checked=1,
    write="from",
    written_from=DAY_2,
    snapshot_id=ANY,
    version=3,
  )
  assert sorted(archive_paths(filesystem, dataset_id)) == ["a.nc", "c.nc"]

  # the data from b.nc's start on is written again, from c.nc
  assert "Rewrote the data from 2023-11-15T22:13:20+00:00, 2 time steps, as the changed files add or remove time steps" in job.log
  data = await read_data(worker_engine, dataset_id)
  assert data["time"].size == 4
  assert (await get_dataset(worker_engine, dataset_id)).time_end == datetime(2023, 11, 16, 22, 23, 20, tzinfo=UTC)
  assert first.result is not None and commits(dataset_id) == 3  # the empty start, the first sync and this one


async def test_appending_a_file_writes_from_its_start(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.put("b.nc", netcdf(tmp_path, start=START_2024))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["write"], job.result["written_from"]) == ("from", "2024-03-09T16:00:00Z")
  assert (await read_data(worker_engine, dataset_id))["temperature"].values.tolist() == [10.5, 11.0, 10.5, 11.0]


async def test_changed_file_with_the_same_time_steps_is_written_in_place(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400))
  bucket.put("c.nc", netcdf(tmp_path, start=START + 2 * 86_400))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  corrected = netcdf(tmp_path, start=START + 86_400, offset=1.0)  # corrected values, same time steps
  assert len(corrected) != len(netcdf(tmp_path, start=START + 86_400))
  bucket.put("b.nc", corrected)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["files_changed"], job.result["write"], job.result["written_from"], job.result["version"]) == (
    1,
    "in_place",
    DAY_2,
    3,
  )
  assert "Rewrote 2 time steps in place from 2023-11-15T22:13:20+00:00, as the changed files have the same time steps as before" in job.log
  assert (await read_data(worker_engine, dataset_id))["temperature"].values.tolist() == [10.5, 11.0, 11.5, 12.0, 10.5, 11.0]


async def test_removing_a_file_removes_its_data(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("b.nc", netcdf(tmp_path, start=START_2024))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.remove("a.nc")
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["write"], job.result["version"]) == ("from", 3)
  assert (await read_data(worker_engine, dataset_id))["time"].size == 2
  dataset = await get_dataset(worker_engine, dataset_id)
  assert dataset.time_start == datetime(2024, 3, 9, 16, tzinfo=UTC)  # the extent shrinks
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START_2024), at(START_2024 + 600))]}  # and the coverage


async def test_changed_file_moving_to_another_year(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.put("a.nc", netcdf(tmp_path, start=START_2024, steps=3))  # a different size, so it's changed
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["write"], job.result["written_from"]) == ("from", "2023-11-14T22:13:20Z")  # from the old start, in the index
  assert (await read_data(worker_engine, dataset_id))["time"].size == 3
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.time_start, dataset.time_end) == (datetime(2024, 3, 9, 16, tzinfo=UTC), datetime(2024, 3, 9, 16, 20, tzinfo=UTC))


async def test_removing_every_file_leaves_no_data(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("notes.txt", "not data")  # keeps the source from being empty, which a fetch refuses
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await mark_built(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.remove("a.nc")
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.time_start, dataset.time_end, dataset.version) == (None, None, 3)
  assert (await read_data(worker_engine, dataset_id))["time"].size == 0


async def test_sync_without_changes_keeps_the_version(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)
  first = await get_dataset(worker_engine, dataset_id)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(files_unchanged=1, version=2)
  assert "Switched" not in job.log
  assert commits(dataset_id) == 2  # nothing was committed
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.version, dataset.built_at) == (2, first.built_at)


async def test_data_that_cant_be_written_fails_and_switches_nothing(worker_engine, make_worker, bucket, filesystem, tmp_path):
  # temp is on a depth dimension, as the variable says, so the file passes the checks, but a timeSeries needs every variable on time
  ds = xr.Dataset(
    {"temp": ("depth", np.array([10.5, 11.0]), {"units": "degC"})},
    coords={"time": ("time", np.array([START], dtype="float64"), {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  bucket.put("a.nc", (tmp_path / "a.nc").read_bytes())
  dataset_id = await add_dataset(worker_engine, bucket)
  async with AsyncSession(worker_engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="temperature",
        source_name="temp",
        role=VariableRole.data,
        dimensions=["depth"],
        unit="degC",
      )
    )
    await session.commit()

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == "Nothing was written: a.nc: variable 'temp' has dimensions (depth), a timeSeries needs (time)"
  assert job.result is not None and job.result["files_checked"] == 1
  assert commits(dataset_id) == 1  # the session it wrote into is never committed
  assert (await index(worker_engine, dataset_id))["a.nc"].status == FileStatus.new
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.built_at, dataset.time_start, dataset.version, dataset.snapshot_id) == (None, None, 1, None)


async def test_sync_fails_when_its_fetch_fails(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.remove("a.nc")
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("The source has no files, but the archive has 1 files.")
  assert "Checking" not in job.log
  assert sorted(archive_paths(filesystem, dataset_id)) == ["a.nc"]


async def test_sync_without_source_fails(worker_engine, make_worker, filesystem):
  dataset_id = await add_dataset(worker_engine, None)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no source"


async def test_sync_writes_a_time_series_profile(worker_engine, make_worker, bucket, filesystem, tmp_path):
  ds = xr.Dataset(
    {"temp": (("time", "depth"), np.array([[4.0, 5.0, 6.0], [4.5, 5.5, 6.5]]), {"units": "degC"})},
    coords={
      "time": ("time", np.array([START, START + 600], dtype="float64"), {"units": UNIX_UNITS}),
      "depth": ("depth", np.array([0.5, 5.0, 20.0]), {"units": "m"}),
    },
  )
  ds.to_netcdf(tmp_path / "chain.nc")
  bucket.put("chain.nc", (tmp_path / "chain.nc").read_bytes())
  dataset_id = await add_dataset(worker_engine, bucket, feature_type=FeatureType.time_series_profile)
  async with AsyncSession(worker_engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="depth",
        source_name="depth",
        role=VariableRole.coordinate,
        dimensions=["depth"],
        unit="m",
      )
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="temperature",
        source_name="temp",
        role=VariableRole.data,
        dimensions=["time", "depth"],
        unit="degC",
      )
    )
    await session.commit()

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  data = await read_data(worker_engine, dataset_id)
  assert data["depth"].values.tolist() == [0.5, 5.0, 20.0]
  assert data["temperature"].values.tolist() == [[4.0, 5.0, 6.0], [4.5, 5.5, 6.5]]
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (0.5, 20.0)


async def test_time_series_has_no_depth_extent(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (None, None)


async def test_sync_without_feature_type_fails(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket, feature_type=None)
  await add_variables(worker_engine, dataset_id)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no feature_type"
  assert set(await index(worker_engine, dataset_id)) == {"a.nc"}  # the fetch ran
  assert "Checking" not in job.log


# profiles: one cast per file


def cast_netcdf(tmp_path: Path, start: int, depths: list[float], value: float = 5.0, comment: str = "") -> bytes:
  """A CTD cast with a sample every second, everything on one dimension as in datasets 674 and 667."""
  depths_array = np.array(depths, dtype="float64")
  ds = xr.Dataset(
    {
      "Temp": ("time", np.full(len(depths), value), {"units": "degC"}),
      "depth": ("time", depths_array, {"units": "m"}),
      "Press": ("time", depths_array * 1.01, {"units": "dbar"}),
    },
    coords={"time": ("time", start + np.arange(len(depths), dtype="float64"), {"units": UNIX_UNITS})},
    attrs={"latitude": 46.49, "longitude": 6.67, "comment": comment},
  )
  path = tmp_path / f"cast-{start}-{len(depths)}-{value}-{len(comment)}.nc"
  ds.to_netcdf(path)
  return path.read_bytes()


async def add_casts(engine: AsyncEngine, bucket, depth_parameter: bool = True) -> int:
  """A profile dataset with time, depth (with the depth parameter), pressure (another coordinate) and temperature."""
  dataset_id = await add_dataset(engine, bucket, feature_type=FeatureType.profile)
  async with AsyncSession(engine) as session:
    depth = (await session.exec(select(Parameter).where(Parameter.cf_name == "depth"))).first()
    if depth is None:
      depth = Parameter(key="depth", displayname="Depth", cf_name="depth")
      session.add(depth)
      await session.flush()
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        dataset_id=dataset_id,
        key="depth",
        source_name="depth",
        role=VariableRole.coordinate,
        dimensions=["time"],
        unit="m",
        parameter_id=depth.id if depth_parameter else TEST_PARAMETER_ID,
      )
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="pressure",
        source_name="Press",
        role=VariableRole.coordinate,
        dimensions=["time"],
        unit="dbar",
      )
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="temperature",
        source_name="Temp",
        role=VariableRole.data,
        dimensions=["time"],
        unit="degC",
      )
    )
    await session.commit()
  return dataset_id


def flagged_netcdf(tmp_path: Path, start: int, flagged: slice) -> bytes:
  """A time series of 30 values every 10 minutes, with a flag that is 1 at the steps `flagged`."""
  qual = np.zeros(30)
  qual[flagged] = 1
  ds = xr.Dataset(
    {"temp": ("time", np.full(30, 10.5), {"units": "degC"}), "temp_qual": ("time", qual)},
    coords={"time": ("time", start + 600 * np.arange(30, dtype="float64"), {"units": UNIX_UNITS})},
  )
  path = tmp_path / f"flagged-{start}.nc"
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path.read_bytes()


async def test_the_masked_coverage_leaves_out_the_flagged_values(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", flagged_netcdf(tmp_path, START, slice(10, 20)))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  async with AsyncSession(worker_engine) as session:
    flag = Variable(
      parameter_id=TEST_PARAMETER_ID,
      dataset_id=dataset_id,
      key="temperature_qual",
      source_name="temp_qual",
      role=VariableRole.flag,
      flag_for="temperature",
      dimensions=["time"],
    )
    session.add(flag)
    await session.commit()
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START + 29 * 600))]}
  assert await coverage(worker_engine, dataset_id, masked=True) == {
    "temperature": [(at(START), at(START + 9 * 600)), (at(START + 20 * 600), at(START + 29 * 600))]
  }

  # an appended file with flagged values at its start: the masked coverage is computed again from the change on
  bucket.put("b.nc", flagged_netcdf(tmp_path, START + 30 * 600, slice(0, 15)))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Computed the availability of 1 variables again from the changes on: 1 intervals over all variables" in job.log
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START + 59 * 600))]}
  assert await coverage(worker_engine, dataset_id, masked=True) == {
    "temperature": [(at(START), at(START + 9 * 600)), (at(START + 20 * 600), at(START + 29 * 600)), (at(START + 45 * 600), at(START + 59 * 600))]
  }


async def test_sync_writes_the_casts_of_a_profile_dataset(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0, 1.5, 1.0]))  # down and up again
  bucket.put("b.nc", cast_netcdf(tmp_path, START + 86_400, [0.4, 2.0], value=6.0))
  dataset_id = await add_casts(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "all"
  assert "Wrote all data, 2 casts, as the dataset has never been built" in job.log

  data = await read_data(worker_engine, dataset_id)
  assert data["row_size"].values.tolist() == [4, 2]
  assert data["depth"].values.tolist() == [0.5, 1.0, 1.5, 1.0, 0.4, 2.0]
  assert data["temperature"].values.tolist() == [5.0] * 4 + [6.0] * 2
  assert np.allclose(data["pressure"].values, np.array([0.5, 1.0, 1.5, 1.0, 0.4, 2.0]) * 1.01)
  assert data["latitude"].values.tolist() == [46.49, 46.49]

  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.time_start, dataset.time_end) == (datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC), datetime(2023, 11, 15, 22, 13, 20, tzinfo=UTC))
  assert (dataset.depth_min, dataset.depth_max) == (0.4, 2.0)  # from the file index
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START)), (at(START + 86_400), at(START + 86_400))]}
  files = await index(worker_engine, dataset_id)
  assert {path: (file.status, file.depth_min, file.depth_max, file.depths) for path, file in files.items()} == {
    "a.nc": (FileStatus.ok, 0.5, 1.5, None),
    "b.nc": (FileStatus.ok, 0.4, 2.0, None),
  }


async def test_profile_without_a_depth_coordinate_fails_before_the_checks(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  dataset_id = await add_casts(worker_engine, bucket, depth_parameter=False)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    f"Dataset {dataset_id}'s variables don't fit a profile: a profile needs exactly one coordinate variable with the parameter depth, the dataset has 0"
  )
  assert "Checking" not in job.log


async def test_appending_a_cast_writes_from_its_time(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  dataset_id = await add_casts(worker_engine, bucket)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.put("b.nc", cast_netcdf(tmp_path, START_2024, [0.5, 1.0, 1.5], value=7.0))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None
  assert (job.result["write"], job.result["written_from"]) == ("from", "2024-03-09T16:00:00Z")
  assert "Rewrote the data from 2024-03-09T16:00:00+00:00, 1 casts, as the changed files add, remove or resize casts" in job.log
  data = await read_data(worker_engine, dataset_id)
  assert data["temperature"].values.tolist() == [5.0, 5.0, 7.0, 7.0, 7.0]
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.time_end, dataset.depth_max) == (datetime(2024, 3, 9, 16, tzinfo=UTC), 1.5)


async def test_corrected_cast_is_written_in_place(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  bucket.put("b.nc", cast_netcdf(tmp_path, START + 86_400, [0.5, 1.0]))
  dataset_id = await add_casts(worker_engine, bucket)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0], value=9.0, comment="corrected"))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "in_place"
  assert (await read_data(worker_engine, dataset_id))["temperature"].values.tolist() == [9.0, 9.0, 5.0, 5.0]


async def test_removing_a_cast_removes_its_samples(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  bucket.put("b.nc", cast_netcdf(tmp_path, START + 86_400, [0.2, 3.0, 4.0], value=6.0))
  bucket.put("c.nc", cast_netcdf(tmp_path, START + 2 * 86_400, [0.5], value=7.0))
  dataset_id = await add_casts(worker_engine, bucket)
  await sync(worker_engine, make_worker, dataset_id)

  bucket.remove("b.nc")
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  data = await read_data(worker_engine, dataset_id)
  assert data["row_size"].values.tolist() == [2, 1]
  assert data["temperature"].values.tolist() == [5.0, 5.0, 7.0]
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (0.5, 1.0)  # the extents shrink
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START)), (at(START + 2 * 86_400), at(START + 2 * 86_400))]}


async def test_a_cast_without_valid_values_has_no_coverage(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  bucket.put("b.nc", cast_netcdf(tmp_path, START + 86_400, [0.5, 1.0], value=np.nan))
  dataset_id = await add_casts(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START))]}


async def test_new_profile_dataset_fails_on_one_bad_cast(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0]))
  bad = xr.Dataset({"Temp": ("time", [1.0], {"units": "degC"})}, coords={"time": ("time", [float(START)], {"units": UNIX_UNITS})})
  bad.to_netcdf(tmp_path / "bad.nc")
  bucket.put("bad.nc", (tmp_path / "bad.nc").read_bytes())
  dataset_id = await add_casts(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("Nothing was built: 1 of 2 files failed the checks")
  assert (await get_dataset(worker_engine, dataset_id)).snapshot_id is None


# the depths of a timeSeriesProfile


def chain_netcdf(tmp_path: Path, start: int, depths: list[float], steps: int = 2, value: float = 5.0) -> bytes:
  """A thermistor chain file with a value every 10 minutes at the given depths."""
  ds = xr.Dataset(
    {"temp": (("time", "depth"), np.full((steps, len(depths)), value), {"units": "degC"})},
    coords={
      "time": ("time", start + 600 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS}),
      "depth": ("depth", np.array(depths), {"units": "m"}),
    },
  )
  path = tmp_path / f"chain-{start}-{len(depths)}-{steps}-{value}.nc"
  ds.to_netcdf(path)
  return path.read_bytes()


async def add_chain(engine: AsyncEngine, bucket) -> int:
  dataset_id = await add_dataset(engine, bucket, feature_type=FeatureType.time_series_profile)
  async with AsyncSession(engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="depth",
        source_name="depth",
        role=VariableRole.coordinate,
        dimensions=["depth"],
        unit="m",
      )
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="temperature",
        source_name="temp",
        role=VariableRole.data,
        dimensions=["time", "depth"],
        unit="degC",
      )
    )
    await session.commit()
  return dataset_id


async def test_a_variable_missing_at_every_depth_has_a_gap(worker_engine, make_worker, bucket, filesystem, tmp_path):
  middle, last = START + 30 * 600, START + 60 * 600
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST, steps=30))
  bucket.put("b.nc", chain_netcdf(tmp_path, middle, FIRST, steps=30, value=np.nan))  # the time steps go on, the values don't
  bucket.put("c.nc", chain_netcdf(tmp_path, last, FIRST, steps=30))
  dataset_id = await add_chain(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert (await read_data(worker_engine, dataset_id))["time"].size == 90
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(middle - 600)), (at(last), at(last + 29 * 600))]}


FIRST = [0.25, 0.5, 1.0]  # the depths of a first deployment
SECOND = [0.25, 1.0, 2.0, 3.0]  # a redeployment with the sensors moved and one added
ALL = [0.25, 0.5, 1.0, 2.0, 3.0]


async def test_files_with_other_depths_share_one_depth_axis(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST, value=1.0))
  bucket.put("b.nc", chain_netcdf(tmp_path, START + 86_400, SECOND, value=2.0))
  dataset_id = await add_chain(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  data = await read_data(worker_engine, dataset_id)
  assert data["depth"].values.tolist() == ALL
  nan = np.nan
  expected = [[1, 1, 1, nan, nan], [1, 1, 1, nan, nan], [2, nan, 2, 2, 2], [2, nan, 2, 2, 2]]
  assert np.array_equal(data["temperature"].values, expected, equal_nan=True)
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (0.25, 3.0)


async def test_each_files_depths_are_in_the_index(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, [1.0, 0.25, np.nan]))  # unsorted, with a missing depth
  bucket.put("b.nc", chain_netcdf(tmp_path, START + 86_400, SECOND))
  dataset_id = await add_chain(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert {path: file.depths for path, file in (await index(worker_engine, dataset_id)).items()} == {"a.nc": [0.25, 1.0], "b.nc": SECOND}


async def test_time_series_files_have_no_depths(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  assert (await index(worker_engine, dataset_id))["a.nc"].depths is None


async def test_new_depths_write_all_the_data_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST))
  dataset_id = await add_chain(worker_engine, bucket)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  bucket.put("b.nc", chain_netcdf(tmp_path, START + 86_400, SECOND))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "all"
  assert "Wrote all data, 4 time steps, as a file has depths the dataset didn't have yet" in job.log
  data = await read_data(worker_engine, dataset_id)
  assert data["depth"].values.tolist() == ALL
  assert np.isnan(data["temperature"].values[:2, ALL.index(2.0)]).all()  # a.nc had no sensor at 2 m


async def test_known_depths_dont_write_all_the_data_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST))
  bucket.put("b.nc", chain_netcdf(tmp_path, START + 86_400, SECOND))
  dataset_id = await add_chain(worker_engine, bucket)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  bucket.put("c.nc", chain_netcdf(tmp_path, START + 2 * 86_400, FIRST))  # the first deployment's depths again
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and (job.result["write"], job.result["written_from"]) == ("from", DAY_3)
  assert (await read_data(worker_engine, dataset_id))["temperature"].shape == (6, len(ALL))


async def test_files_with_other_depths_may_overlap_in_time(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST, steps=6, value=1.0))
  bucket.put("b.nc", chain_netcdf(tmp_path, START + 1800, SECOND, value=2.0))  # starts at a.nc's 4th time step
  dataset_id = await add_chain(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Warning: from 2023-11-14: 2 time steps are in more than one file, kept the values of the file that sorts last by path" in job.log
  temperature = (await read_data(worker_engine, dataset_id))["temperature"].values
  assert temperature.shape == (6, len(ALL))
  assert np.isnan(temperature[3:5, ALL.index(0.5)]).all()  # the time steps of b.nc, which has no 0.5 m
  assert temperature[5, ALL.index(0.5)] == 1.0  # a.nc's last time step is after b.nc


async def test_repeated_depths_fail_the_file(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, [0.5, 1.0, 1.0]))
  dataset_id = await add_chain(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    "Nothing was built: 1 of 1 files failed the checks\n"
    "- 1 of 1 files: depth variable 'depth' has the same value more than once: 1. Each depth must occur once (a.nc)"
  )


async def test_profile_without_a_depth_variable_fails_before_the_checks(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket, feature_type=FeatureType.time_series_profile)
  await add_variables(worker_engine, dataset_id)
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    f"Dataset {dataset_id}'s variables don't fit a timeSeriesProfile: a timeSeriesProfile needs exactly one coordinate variable "
    "on its depth dimension, e.g. depth(depth), the dataset has 0"
  )
  assert "Checking" not in job.log


# a timeSeries with an axis that isn't vertical, e.g. the wavelength of spectra


def spectral_netcdf(tmp_path: Path, start: int, wavelengths: list[float], steps: int = 2, value: float = 0.01) -> bytes:
  """A WISP-style file with rsr(wavelength, time) every 15 minutes and a sensor setting on time only."""
  ds = xr.Dataset(
    {
      "rsr": (("wavelength", "time"), np.full((len(wavelengths), steps), value), {"units": "1/sr"}),
      "ed": ("time", np.zeros(steps)),
    },
    coords={
      "time": ("time", start + 900 * np.arange(steps, dtype="float64"), {"units": UNIX_UNITS}),
      "wavelength": ("wavelength", np.array(wavelengths), {"units": "nm"}),
    },
  )
  path = tmp_path / f"spectra-{start}-{len(wavelengths)}-{steps}-{value}.nc"
  ds.to_netcdf(path)
  return path.read_bytes()


async def add_spectra(engine: AsyncEngine, bucket) -> int:
  dataset_id = await add_dataset(engine, bucket)  # a timeSeries
  async with AsyncSession(engine) as session:
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="wavelength",
        source_name="wavelength",
        role=VariableRole.coordinate,
        dimensions=["wavelength"],
        unit="nm",
      )
    )
    session.add(
      Variable(
        parameter_id=TEST_PARAMETER_ID,
        dataset_id=dataset_id,
        key="rsr",
        source_name="rsr",
        role=VariableRole.data,
        dimensions=["wavelength", "time"],
        unit="1/sr",
      )
    )
    session.add(
      Variable(parameter_id=TEST_PARAMETER_ID, dataset_id=dataset_id, key="ed", source_name="ed", role=VariableRole.data, dimensions=["time"])
    )
    await session.commit()
  return dataset_id


async def test_sync_writes_spectra(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", spectral_netcdf(tmp_path, START, [400.0, 401.0, 402.0], value=1.0))
  bucket.put("b.nc", spectral_netcdf(tmp_path, START + 86_400, [401.0, 402.0, 403.0], value=2.0))  # a sensor with another range
  dataset_id = await add_spectra(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  data = await read_data(worker_engine, dataset_id)
  assert data["wavelength"].values.tolist() == [400.0, 401.0, 402.0, 403.0]
  assert data["rsr"].dims == ("time", "wavelength")
  nan = np.nan
  expected = [[1, 1, 1, nan], [1, 1, 1, nan], [nan, 2, 2, 2], [nan, 2, 2, 2]]
  assert np.array_equal(data["rsr"].values, expected, equal_nan=True)
  assert data["ed"].dims == ("time",)

  # wavelengths aren't depths: neither the dataset nor the file index has any
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (None, None)
  assert {path: (file.depths, file.depth_min, file.depth_max) for path, file in (await index(worker_engine, dataset_id)).items()} == {
    "a.nc": (None, None, None),
    "b.nc": (None, None, None),
  }


async def test_new_wavelengths_write_all_the_data_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", spectral_netcdf(tmp_path, START, [400.0, 401.0]))
  dataset_id = await add_spectra(worker_engine, bucket)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  bucket.put("b.nc", spectral_netcdf(tmp_path, START + 86_400, [401.0, 402.0]))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "all"
  assert "Wrote all data, 4 time steps, as a file has wavelength values the dataset didn't have yet" in job.log
  assert (await read_data(worker_engine, dataset_id))["wavelength"].values.tolist() == [400.0, 401.0, 402.0]


async def test_known_wavelengths_dont_write_all_the_data_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", spectral_netcdf(tmp_path, START, [400.0, 401.0]))
  dataset_id = await add_spectra(worker_engine, bucket)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  bucket.put("b.nc", spectral_netcdf(tmp_path, START + 86_400, [400.0, 401.0]))  # the next day, the same spectrometer
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "from"
  assert (await read_data(worker_engine, dataset_id))["rsr"].shape == (4, 2)


async def test_repeated_wavelengths_fail_the_file(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", spectral_netcdf(tmp_path, START, [400.0, 401.0, 401.0]))
  dataset_id = await add_spectra(worker_engine, bucket)

  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    "Nothing was built: 1 of 1 files failed the checks\n"
    "- 1 of 1 files: axis variable 'wavelength' has the same value more than once: 401. Each value must occur once (a.nc)"
  )


# the repository and the database


async def test_a_commit_the_dataset_never_switched_to_is_undone(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await sync(worker_engine, make_worker, dataset_id)
  switched = (await get_dataset(worker_engine, dataset_id)).snapshot_id

  # a job that committed, but whose database transaction failed: the branch is ahead of the dataset
  repo = open_repo(dataset_id)
  session = repo.writable_session(BRANCH)
  xr.Dataset({"stray": ("x", np.array([1.0]))}).to_zarr(session.store, mode="a", zarr_format=3, consolidated=False)
  session.commit("never switched to")
  assert repo.lookup_branch(BRANCH) != switched

  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert f"Warning: the repository was ahead of the dataset, reset it to snapshot {switched}" in job.log
  data = await read_data(worker_engine, dataset_id)
  assert "stray" not in data
  assert data["time"].size == 4


async def test_a_sync_cleans_up_old_snapshots(worker_engine, make_worker, bucket, filesystem, tmp_path, monkeypatch):
  monkeypatch.setattr(repos, "KEEP", timedelta(0))  # no waiting: the newest snapshot is K, and everything before it expires
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  first = await sync(worker_engine, make_worker, dataset_id)
  assert "Cleaned up" not in first.log  # a single snapshot: nothing older to expire

  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Cleaned up the repository: expired 1 snapshots, deleted " in job.log
  assert commits(dataset_id) == 2  # the empty start and this sync's
  assert (await read_data(worker_engine, dataset_id))["time"].size == 4


async def coverage_ids(engine: AsyncEngine, dataset_id: int) -> list[int]:
  async with AsyncSession(engine) as session:
    query = select(Coverage.id).where(Coverage.dataset_id == dataset_id, Coverage.masked == False).order_by(Coverage.start)
    return [id for id in (await session.exec(query)).all() if id is not None]


async def test_a_sync_replaces_only_the_coverage_from_the_changes_on(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path, steps=30))
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, steps=30))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  first, second = await coverage_ids(worker_engine, dataset_id)

  bucket.put("c.nc", netcdf(tmp_path, start=START + 86_400 + 30 * 600, steps=30))  # goes on where b.nc ends
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Computed the availability of 1 variables again from the changes on: 1 intervals over all variables" in job.log

  ids = await coverage_ids(worker_engine, dataset_id)
  assert ids[0] == first and ids[1] != second  # a.nc's interval is kept, b.nc's is replaced by one that goes on to c.nc's end
  assert await coverage(worker_engine, dataset_id) == {
    "temperature": [(at(START), at(START + 29 * 600)), (at(START + 86_400), at(START + 86_400 + 59 * 600))]
  }
