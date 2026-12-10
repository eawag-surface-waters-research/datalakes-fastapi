import shutil
import subprocess
from pathlib import Path
from unittest.mock import ANY

import numpy as np
import pytest
import xarray as xr
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.enums import FileStatus, JobStatus, JobType
from app.models import Variable
from app.storage import raw_dir, repo_dir
from app.tests.test_fetch import Bucket, add_dataset, fetch, index
from app.tests.test_sync_job import (
  ALL,
  FIRST,
  SECOND,
  START,
  add_casts,
  add_chain,
  add_variables,
  at,
  cast_netcdf,
  chain_netcdf,
  commits,
  coverage,
  get_dataset,
  mark_built,
  netcdf,
  read_data,
  sync,
  sync_result,
)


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


async def rebuild(engine: AsyncEngine, make_worker, dataset_id: int):
  return await fetch(engine, make_worker, dataset_id, JobType.rebuild)


async def set_unit(engine: AsyncEngine, dataset_id: int, unit: str) -> None:
  async with AsyncSession(engine) as session:
    variable = (await session.exec(select(Variable).where(Variable.dataset_id == dataset_id, Variable.key == "temperature"))).one()
    variable.unit = unit
    session.add(variable)
    await session.commit()


async def fetched(engine: AsyncEngine, make_worker, bucket, files: dict[str, bytes]) -> int:
  """A dataset with variables whose archive has the files, fetched but not built."""
  for path, content in files.items():
    bucket.put(path, content)
  dataset_id = await add_dataset(engine, bucket)
  await add_variables(engine, dataset_id)
  assert (await fetch(engine, make_worker, dataset_id)).status == JobStatus.succeeded
  return dataset_id


async def test_first_rebuild_builds_the_dataset_from_its_archive(worker_engine, make_worker, bucket, filesystem, tmp_path):
  dataset_id = await fetched(worker_engine, make_worker, bucket, {"a.nc": netcdf(tmp_path), "b.nc": netcdf(tmp_path, start=START + 86_400)})

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(files_checked=2, write="all", snapshot_id=ANY, version=2)
  assert job.progress == 1
  assert "Listing the source" not in job.log
  assert "Checking 2 archived files against 2 variables" in job.log
  assert "Wrote all data, 4 time steps, as the dataset has never been built" in job.log

  assert (await read_data(worker_engine, dataset_id))["temperature"].values.tolist() == [10.5, 11.0, 10.5, 11.0]
  dataset = await get_dataset(worker_engine, dataset_id)
  assert dataset.built_at is not None
  assert (dataset.snapshot_id, dataset.version) == (job.result["snapshot_id"], 2)
  assert {file.status for file in (await index(worker_engine, dataset_id)).values()} == {FileStatus.ok}


async def test_first_rebuild_fails_on_one_bad_file(worker_engine, make_worker, bucket, filesystem, tmp_path):
  dataset_id = await fetched(
    worker_engine, make_worker, bucket, {"a.nc": netcdf(tmp_path), "b.nc": netcdf(tmp_path, start=START + 86_400, temp_units="K")}
  )

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("Nothing was built: 1 of 2 files failed the checks")
  assert "Writing the data" not in job.log
  assert {path: file.status for path, file in (await index(worker_engine, dataset_id)).items()} == {"a.nc": FileStatus.new, "b.nc": FileStatus.failed}
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.built_at, dataset.snapshot_id, dataset.version) == (None, None, 1)
  assert not repo_dir(dataset_id).exists()


async def test_rebuild_writes_the_same_data_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  synced = await sync(worker_engine, make_worker, dataset_id)
  assert synced.status == JobStatus.succeeded, synced.error
  before = await read_data(worker_engine, dataset_id)

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == sync_result(files_checked=2, write="all", snapshot_id=ANY, version=3)
  assert job.result["snapshot_id"] != synced.result["snapshot_id"]
  assert "Wrote all data, 4 time steps, as the dataset is rebuilt" in job.log
  xr.testing.assert_identical(await read_data(worker_engine, dataset_id), before)
  assert commits(dataset_id) == 3


async def test_rebuild_checks_the_built_files_again(worker_engine, make_worker, bucket, filesystem, tmp_path):
  # a.nc (degC) is built, then b.nc (K) fails the checks of the built dataset
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, temp_units="K"))
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.failed
  assert {path: file.status for path, file in (await index(worker_engine, dataset_id)).items()} == {"a.nc": FileStatus.ok, "b.nc": FileStatus.failed}

  before = await get_dataset(worker_engine, dataset_id)

  # a rebuild is strict: the failing b.nc fails it before anything is written, and the current data stays
  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("Nothing was built: 1 of 2 files failed the checks")
  assert job.result is not None and (job.result["files_checked"], job.result["write"]) == (2, None)
  assert "Writing the data" not in job.log
  after = await get_dataset(worker_engine, dataset_id)
  assert (after.snapshot_id, after.version) == (before.snapshot_id, before.version)

  # with K, the built a.nc is checked again and fails too
  await set_unit(worker_engine, dataset_id, "K")
  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("Nothing was built: 1 of 2 files failed the checks")
  assert {path: file.status for path, file in (await index(worker_engine, dataset_id)).items()} == {"a.nc": FileStatus.failed, "b.nc": FileStatus.new}
  assert (await get_dataset(worker_engine, dataset_id)).snapshot_id == before.snapshot_id


async def test_rebuild_builds_files_that_failed_before(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  bucket.put("b.nc", netcdf(tmp_path, start=START + 86_400, temp_name="temperature"))
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.failed

  # b.nc fixed in the archive (e.g. by hand), without a fetch
  (raw_dir(dataset_id) / "b.nc").write_bytes(netcdf(tmp_path, start=START + 86_400))
  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert {path: (file.status, file.error) for path, file in (await index(worker_engine, dataset_id)).items()} == {
    "a.nc": (FileStatus.ok, None),
    "b.nc": (FileStatus.ok, None),
  }
  assert (await read_data(worker_engine, dataset_id))["time"].size == 4


async def test_rebuild_fails_on_a_file_that_isnt_netcdf(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  bucket.put("notes.txt", "not data")
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  await mark_built(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded  # notes.txt is ignored

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == "Nothing was built: 1 of 2 files failed the checks\n- 1 of 2 files: not a NetCDF file (.nc) (notes.txt)"
  assert (await index(worker_engine, dataset_id))["notes.txt"].status == FileStatus.failed


async def test_rebuild_restores_a_deleted_repository(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  before = await read_data(worker_engine, dataset_id)

  shutil.rmtree(repo_dir(dataset_id))
  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "reset it to snapshot" not in job.log
  xr.testing.assert_identical(await read_data(worker_engine, dataset_id), before)
  assert (await get_dataset(worker_engine, dataset_id)).version == 3


async def test_rebuild_drops_depths_no_file_has_anymore(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", chain_netcdf(tmp_path, START, FIRST))
  bucket.put("b.nc", chain_netcdf(tmp_path, START + 86_400, SECOND))
  dataset_id = await add_chain(worker_engine, bucket)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  assert (await read_data(worker_engine, dataset_id))["depth"].values.tolist() == ALL

  # b.nc leaves the source. A sync keeps its depths on the axis, a rebuild has only a.nc's
  bucket.remove("b.nc")
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  assert (await read_data(worker_engine, dataset_id))["depth"].values.tolist() == ALL

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  data = await read_data(worker_engine, dataset_id)
  assert data["depth"].values.tolist() == FIRST
  assert data["temperature"].shape == (2, len(FIRST))
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max) == (min(FIRST), max(FIRST))


async def test_rebuild_writes_the_casts_of_a_profile_dataset(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", cast_netcdf(tmp_path, START, [0.5, 1.0, 1.5]))
  bucket.put("b.nc", cast_netcdf(tmp_path, START + 86_400, [0.4, 2.0], value=6.0))
  dataset_id = await add_casts(worker_engine, bucket)
  assert (await fetch(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Wrote all data, 2 casts, as the dataset has never been built" in job.log
  first = await read_data(worker_engine, dataset_id)
  assert first["row_size"].values.tolist() == [3, 2]

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert "Wrote all data, 2 casts, as the dataset is rebuilt" in job.log
  xr.testing.assert_identical(await read_data(worker_engine, dataset_id), first)
  dataset = await get_dataset(worker_engine, dataset_id)
  assert (dataset.depth_min, dataset.depth_max, dataset.version) == (0.4, 2.0, 3)
  assert await coverage(worker_engine, dataset_id) == {"temperature": [(at(START), at(START)), (at(START + 86_400), at(START + 86_400))]}  # replaced


async def test_failed_rebuild_keeps_the_current_data(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  before = await get_dataset(worker_engine, dataset_id)

  # temp on a depth dimension passes the checks, but a timeSeries can't be written with it
  async with AsyncSession(worker_engine) as session:
    variable = (await session.exec(select(Variable).where(Variable.dataset_id == dataset_id, Variable.key == "temperature"))).one()
    variable.dimensions = ["depth"]
    session.add(variable)
    await session.commit()
  ds = xr.Dataset(
    {"temp": ("depth", np.array([10.5, 11.0]), {"units": "degC"})},
    coords={"time": ("time", np.array([START], dtype="float64"), {"units": "seconds since 1970-01-01 00:00:00"})},
  )
  ds.to_netcdf(raw_dir(dataset_id) / "a.nc")

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("Nothing was written:")
  after = await get_dataset(worker_engine, dataset_id)
  assert (after.snapshot_id, after.version, after.time_start) == (before.snapshot_id, before.version, before.time_start)
  assert commits(dataset_id) == 2


async def test_rebuild_without_variables_fails(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path))
  dataset_id = await add_dataset(worker_engine, bucket)
  assert (await fetch(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  job = await rebuild(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no variables. Fetch, inspect and create the variables, then rebuild it."


async def test_a_sync_updates_the_coverage_as_a_rebuild_computes_it(worker_engine, make_worker, bucket, filesystem, tmp_path):
  bucket.put("a.nc", netcdf(tmp_path, steps=30))
  dataset_id = await add_dataset(worker_engine, bucket)
  await add_variables(worker_engine, dataset_id)
  assert (await sync(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded

  # b.nc goes on where a.nc ends, c.nc comes after a gap
  bucket.put("b.nc", netcdf(tmp_path, start=START + 30 * 600, steps=30))
  bucket.put("c.nc", netcdf(tmp_path, start=START + 86_400, steps=30))
  job = await sync(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result is not None and job.result["write"] == "from"
  synced = await coverage(worker_engine, dataset_id)
  assert synced == {"temperature": [(at(START), at(START + 59 * 600)), (at(START + 86_400), at(START + 86_400 + 29 * 600))]}

  assert (await rebuild(worker_engine, make_worker, dataset_id)).status == JobStatus.succeeded
  assert await coverage(worker_engine, dataset_id) == synced
