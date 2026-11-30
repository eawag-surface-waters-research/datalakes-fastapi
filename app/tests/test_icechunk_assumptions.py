"""
Pins the Icechunk, Zarr and xarray behaviours that the data store relies on.
"""

import os
import stat
from pathlib import Path

import numpy as np
import pytest
import xarray as xr
import zarr
from icechunk.xarray import to_icechunk

from app.repos import BRANCH, open_or_create_repo, open_repo
from app.storage import repo_dir

DATASET_ID = 1
ROWS = 4  # time steps per chunk in these tests
DEPTHS = [0.5, 1.0, 2.0]


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path))
  return tmp_path


def hours(start: int, stop: int) -> np.ndarray:
  return (np.datetime64("2024-01-01T00:00", "ns") + np.arange(start, stop) * np.timedelta64(1, "h")).astype("datetime64[ns]")


def data(times: np.ndarray, value: float) -> xr.Dataset:
  values = value + np.arange(len(times), dtype="float64")
  return xr.Dataset(
    {
      "temperature": (("time", "depth"), np.repeat(values[:, None], len(DEPTHS), axis=1)),
      "surface": (("time",), values),
    },
    coords={"time": times, "depth": np.asarray(DEPTHS)},
  )


ENCODING = {
  "time": {"units": "nanoseconds since 1970-01-01", "dtype": "int64", "chunks": (ROWS,)},
  "temperature": {"chunks": (ROWS, len(DEPTHS))},
  "surface": {"chunks": (ROWS,)},
}


def build(ds: xr.Dataset) -> tuple[object, str]:
  """A new repository holding `ds`, and the snapshot id of that commit."""
  repo = open_or_create_repo(DATASET_ID)
  session = repo.writable_session(BRANCH)
  to_icechunk(ds, session, mode="w", encoding=ENCODING)
  return repo, session.commit("build")


def read(repo, snapshot_id: str | None = None) -> xr.Dataset:
  session = repo.readonly_session(snapshot_id=snapshot_id) if snapshot_id else repo.readonly_session(BRANCH)
  return xr.open_zarr(session.store, consolidated=False, chunks=None).load()


def test_a_repository_is_created_once_and_then_opened(filesystem):
  assert open_repo(DATASET_ID) is None
  assert not repo_dir(DATASET_ID).exists()

  open_or_create_repo(DATASET_ID)

  assert repo_dir(DATASET_ID).is_dir()
  assert open_repo(DATASET_ID) is not None
  assert open_or_create_repo(DATASET_ID) is not None  # opens the existing one


def test_a_snapshot_stays_the_same_after_later_commits(filesystem):
  repo, first = build(data(hours(0, 6), 0))

  session = repo.writable_session(BRANCH)
  to_icechunk(data(hours(6, 8), 100), session, append_dim="time", mode="a-")
  session.commit("append")

  assert read(repo, first).sizes["time"] == 6
  assert read(repo).sizes["time"] == 8


def test_uncommitted_writes_are_invisible_and_can_be_dropped(filesystem):
  repo, first = build(data(hours(0, 6), 0))

  session = repo.writable_session(BRANCH)
  assert not session.has_uncommitted_changes
  to_icechunk(data(hours(6, 8), 100), session, append_dim="time", mode="a-")
  assert session.has_uncommitted_changes

  # the session is never committed, as when a job fails or is cancelled
  assert repo.lookup_branch(BRANCH) == first
  assert read(repo).sizes["time"] == 6


def test_an_append_rewrites_only_the_last_chunk_and_adds_new_ones(filesystem):
  repo, first = build(data(hours(0, 10), 0))  # chunks [0-3] [4-7] [8-9]

  session = repo.writable_session(BRANCH)
  to_icechunk(data(hours(10, 13), 100), session, append_dim="time", mode="a-")  # fills chunk 2, starts chunk 3
  second = session.commit("append")

  updated = repo.diff(from_snapshot_id=first, to_snapshot_id=second).updated_chunks
  assert sorted(map(tuple, updated["/temperature"])) == [(2, 0), (3, 0)]
  assert sorted(map(tuple, updated["/surface"])) == [(2,), (3,)]
  assert "/depth" not in updated  # mode "a-" leaves the variables without a time dimension alone
  np.testing.assert_array_equal(read(repo).surface.values, np.concatenate([np.arange(10.0), 100 + np.arange(3.0)]))


def test_truncating_then_appending_leaves_no_stale_values(filesystem):
  repo, _ = build(data(hours(0, 10), 0))

  # rewrite from index 5 (inside chunk 1) with fewer time steps than before
  session = repo.writable_session(BRANCH)
  group = zarr.open_group(session.store, mode="r+")
  for _, array in group.arrays():
    if array.metadata.dimension_names[0] == "time":
      array.resize((5, *array.shape[1:]))
  to_icechunk(data(hours(5, 7), 100), session, append_dim="time", mode="a-")
  session.commit("tail rewrite")

  ds = read(repo)
  np.testing.assert_array_equal(ds.time.values, hours(0, 7))
  np.testing.assert_array_equal(ds.surface.values, [0, 1, 2, 3, 4, 100, 101])

  # growing again must not bring back the old values 7, 8, 9 that were past the end of chunk 1
  session = repo.writable_session(BRANCH)
  to_icechunk(data(hours(7, 9), 200), session, append_dim="time", mode="a-")
  session.commit("append")
  np.testing.assert_array_equal(read(repo).surface.values, [0, 1, 2, 3, 4, 100, 101, 200, 201])


def test_a_region_rewrite_changes_only_its_chunks(filesystem):
  repo, first = build(data(hours(0, 12), 0))  # chunks [0-3] [4-7] [8-11]

  session = repo.writable_session(BRANCH)
  to_icechunk(data(hours(5, 7), 100).drop_vars("depth"), session, region={"time": slice(5, 7)}, mode="r+")
  second = session.commit("region")

  updated = repo.diff(from_snapshot_id=first, to_snapshot_id=second).updated_chunks
  assert sorted(map(tuple, updated["/surface"])) == [(1,)]
  assert "/time" not in updated
  np.testing.assert_array_equal(read(repo).surface.values, [0, 1, 2, 3, 4, 100, 101, 7, 8, 9, 10, 11])


def test_times_keep_nanoseconds_when_appended(filesystem):
  # the first times are whole hours. Without explicit units, xarray would pick hours and could later switch units on append
  repo, _ = build(data(hours(0, 2), 0))
  later = np.array(["2024-01-01T05:00:00.000000001", "2024-01-01T05:00:01.5"], dtype="datetime64[ns]")

  session = repo.writable_session(BRANCH)
  to_icechunk(data(later, 100), session, append_dim="time", mode="a-")
  session.commit("append")

  np.testing.assert_array_equal(read(repo).time.values, np.concatenate([hours(0, 2), later]))


def test_encoding_can_only_be_set_when_an_array_is_created(filesystem):
  repo, _ = build(data(hours(0, 2), 0))

  session = repo.writable_session(BRANCH)
  with pytest.raises(ValueError, match="already exists, but encoding was provided"):
    to_icechunk(data(hours(2, 4), 100), session, append_dim="time", mode="a-", encoding={"surface": {"chunks": (8,)}})


def test_a_branch_can_be_reset_to_an_earlier_snapshot(filesystem):
  # the repair when a job committed but its database transaction failed: the branch goes back to the database's snapshot
  repo, first = build(data(hours(0, 6), 0))
  session = repo.writable_session(BRANCH)
  to_icechunk(data(hours(6, 8), 100), session, append_dim="time", mode="a-")
  session.commit("orphan")

  repo.reset_branch(BRANCH, first)

  assert repo.lookup_branch(BRANCH) == first
  assert read(repo).sizes["time"] == 6


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to read-only directories")
def test_reading_works_on_a_read_only_directory(filesystem):
  # the API mounts the filesystem read-only
  _, snapshot = build(data(hours(0, 6), 0))
  root = repo_dir(DATASET_ID)
  paths = [root, *root.rglob("*")]
  try:
    for path in paths:
      path.chmod(stat.S_IRUSR | stat.S_IXUSR if path.is_dir() else stat.S_IRUSR)

    repo = open_repo(DATASET_ID)
    assert repo is not None
    assert read(repo, snapshot).sizes["time"] == 6
  finally:
    for path in paths:
      path.chmod(stat.S_IRWXU)
