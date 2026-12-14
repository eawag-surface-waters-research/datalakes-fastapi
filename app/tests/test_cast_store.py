from pathlib import Path

import numpy as np
import pytest
import xarray as xr
import zarr

from app import cast_store
from app.cast_store import rewrite_casts, write_casts
from app.datastore import SourceFile
from app.file_reading import read_cast
from app.inspection import utc_datetime
from app.repos import BRANCH, open_or_create_repo
from app.tests.test_file_reading import CAST_TEMPERATURE, CAST_VARIABLES, NEW_YEAR_2024, cast_netcdf, utc

DAY = 24 * 3600


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  return tmp_path


@pytest.fixture
def small_chunks(monkeypatch):
  """Chunks of 4 samples and 4 casts, so tests can see which chunks a write touched."""
  monkeypatch.setattr(cast_store, "SAMPLE_CHUNK", 4)
  monkeypatch.setattr(cast_store, "CAST_CHUNK", 4)


def cast_file(path: Path, start: int, temps, depths=None, attrs: dict | None = None) -> SourceFile:
  """A cast with a sample every second from `start`, and the file's time range as the file index has it after the checks."""
  depths = np.arange(1, len(temps) + 1) * 0.5 if depths is None else depths
  cast_netcdf(path, [start + i for i in range(len(temps))], depths, temps, attrs=attrs)
  times = read_cast(path, CAST_VARIABLES).samples["time"].values
  return SourceFile(path=path, time_start=utc_datetime(np.nanmin(times)), time_end=utc_datetime(np.nanmax(times)))


def commit(dataset_id: int, files, start=None):
  repo = open_or_create_repo(dataset_id)
  session = repo.writable_session(BRANCH)
  written = write_casts(session, files, CAST_VARIABLES, start)
  return repo, session.commit("write"), written


def load(repo, snapshot_id: str | None = None) -> xr.Dataset:
  session = repo.readonly_session(snapshot_id=snapshot_id) if snapshot_id else repo.readonly_session(BRANCH)
  return xr.open_zarr(session.store, consolidated=False, chunks=None).load()


def casts_of(ds: xr.Dataset) -> list[list[float]]:
  """Each cast's temperatures, cut out of the samples with `row_size`."""
  ends = np.cumsum(ds["row_size"].values)
  return [ds["temperature"].values[end - size : end].tolist() for size, end in zip(ds["row_size"].values, ends, strict=True)]


def changed_chunks(repo, before: str, after: str) -> dict[str, list[tuple[int, ...]]]:
  updated = repo.diff(from_snapshot_id=before, to_snapshot_id=after).updated_chunks
  return {path.strip("/"): sorted(map(tuple, chunks)) for path, chunks in updated.items()}


def test_writes_casts_sorted_by_time_with_their_samples_in_order(filesystem):
  # b.nc is the earlier cast; a.nc goes down and up again
  a = cast_file(
    filesystem / "a.nc", NEW_YEAR_2024 + DAY, [8.0, 7.0, 6.0, 7.5], depths=[0.5, 1.0, 1.5, 1.0], attrs={"latitude": 46.5, "longitude": 6.6}
  )
  b = cast_file(filesystem / "b.nc", NEW_YEAR_2024, [9.0, 8.5])

  repo, _, written = commit(1, [a, b])
  assert (written.rows, written.warnings) == (2, [])
  assert (written.time_start, written.time_end) == (utc(2024, 1, 1), utc(2024, 1, 2))
  assert (written.depth_min, written.depth_max) == (None, None)  # from the file index

  ds = load(repo)
  assert list(ds["profile_time"].values) == [np.datetime64("2024-01-01", "ns"), np.datetime64("2024-01-02", "ns")]
  assert ds["row_size"].values.tolist() == [2, 4]
  assert np.array_equal(ds["latitude"].values, [np.nan, 46.5], equal_nan=True)
  assert np.array_equal(ds["longitude"].values, [np.nan, 6.6], equal_nan=True)
  assert casts_of(ds) == [[9.0, 8.5], [8.0, 7.0, 6.0, 7.5]]
  assert ds["depth"].values.tolist() == [0.5, 1.0, 0.5, 1.0, 1.5, 1.0]
  assert ds["time"].values[2] == np.datetime64("2024-01-02T00:00:00", "ns")
  assert ds["temperature"].attrs == {"units": "degC"}


def test_store_is_a_cf_contiguous_ragged_array(filesystem):
  repo, _, _ = commit(1, [cast_file(filesystem / "a.nc", NEW_YEAR_2024, [1.0, 2.0])])

  group = zarr.open_group(repo.readonly_session(BRANCH).store, mode="r")
  assert group.attrs["featureType"] == "profile"
  assert group["row_size"].attrs["sample_dimension"] == "obs"
  assert group["row_size"].dtype == np.int64
  assert group["latitude"].attrs["units"] == "degrees_north"
  for name in ["time", "depth", "pressure", "temperature"]:
    assert group[name].metadata.dimension_names == ("obs",)
    assert group[name].chunks == (cast_store.SAMPLE_CHUNK,)
  for name in ["profile_time", "latitude", "longitude", "row_size"]:
    assert group[name].metadata.dimension_names == ("profile",)
    assert group[name].chunks == (cast_store.CAST_CHUNK,)
  for name in ["time", "profile_time"]:
    assert group[name].dtype == np.int64
    assert group[name].attrs["units"] == "nanoseconds since 1970-01-01"
  assert group["temperature"].dtype == np.float64


def test_casts_read_back_as_in_their_files(filesystem):
  # the golden test: each cast cut out of the store has the samples of its file
  files = [
    cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * 40 * DAY, list(np.linspace(10, 4, 3 + i)), depths=list(np.linspace(0.5, 9, 3 + i)))
    for i in range(12)  # across two years
  ]
  repo, _, written = commit(1, files)
  assert written.rows == 12

  ds = load(repo)
  offsets = np.concatenate([[0], np.cumsum(ds["row_size"].values)])
  for i, file in enumerate(files):
    cast = read_cast(file.path, CAST_VARIABLES)
    stored = ds.isel(obs=slice(offsets[i], offsets[i + 1]))
    assert ds["profile_time"].values[i] == cast.time
    for name in ["time", "depth", "pressure", "temperature"]:
      assert np.array_equal(stored[name].values, cast.samples[name].values, equal_nan=True), name


def test_samples_without_time_or_depth_are_kept(filesystem):
  path = filesystem / "a.nc"
  cast_netcdf(path, [NEW_YEAR_2024, np.nan, NEW_YEAR_2024 + 2], [np.nan, 1.0, 1.5], [1.0, 2.0, 3.0])
  repo, _, _ = commit(1, [SourceFile(path, utc(2024, 1, 1), utc(2024, 1, 1, 0, 0, 2))])
  ds = load(repo)
  assert np.isnat(ds["time"].values[1])
  assert np.isnan(ds["depth"].values[0])
  assert ds["temperature"].values.tolist() == [1.0, 2.0, 3.0]


def test_casts_with_the_same_time_keep_the_file_that_sorts_last(filesystem):
  a = cast_file(filesystem / "a.nc", NEW_YEAR_2024, [1.0, 2.0])
  b = cast_file(filesystem / "b.nc", NEW_YEAR_2024, [3.0, 4.0, 5.0])
  repo, _, written = commit(1, [b, a])
  assert written.rows == 1
  assert written.warnings == ["from 2024-01-01: 1 casts have the same time as another file's, kept the file that sorts last by path"]
  assert casts_of(load(repo)) == [[3.0, 4.0, 5.0]]


def test_batches_write_the_same_as_one_write(filesystem, monkeypatch):
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * (i + 1)) for i in range(3)]
  files.append(cast_file(filesystem / "z.nc", NEW_YEAR_2024 + DAY, [10.0]))  # the same time as 1.nc, sorts after it
  whole, _, _ = commit(1, files)
  monkeypatch.setattr(cast_store, "WRITE_BATCH_BYTES", 1)  # a batch per cast, but casts with the same time stay together
  batched, _, written = commit(2, files)

  assert written.rows == 3
  assert written.warnings == ["from 2024-01-02: 1 casts have the same time as another file's, kept the file that sorts last by path"]
  assert load(batched).identical(load(whole))
  assert casts_of(load(batched)) == [[0.0], [10.0], [2.0, 2.0, 2.0]]


def test_casts_are_rewritten_in_place_in_batches(filesystem, monkeypatch):
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 2) for i in range(4)]
  commit(1, files)

  monkeypatch.setattr(cast_store, "WRITE_BATCH_BYTES", 1)
  corrected = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [10.0 * i] * 2) for i in (1, 2)]
  repo, after, written = rewrite(1, [files[0], *corrected, files[3]], corrected[0].time_start, corrected[1].time_end)
  assert written is not None and written.rows == 2
  assert casts_of(load(repo, after)) == [[0.0] * 2, [10.0] * 2, [20.0] * 2, [3.0] * 2]


def test_a_rewrite_stopped_after_a_batch_is_replaced_by_writing_from_its_start(filesystem, monkeypatch):
  # what `write_changes` does when the in-place rewrite fails: it writes everything from the start on, in the same session
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 2) for i in range(4)]
  commit(1, files)
  monkeypatch.setattr(cast_store, "WRITE_BATCH_BYTES", 1)
  files[1] = cast_file(filesystem / "1.nc", NEW_YEAR_2024 + DAY, [10.0] * 2)  # same shape: written in place
  files[2] = cast_file(filesystem / "2.nc", NEW_YEAR_2024 + 2 * DAY, [20.0] * 3)  # one more sample: stops the rewrite

  repo = open_or_create_repo(1)
  session = repo.writable_session(BRANCH)
  assert rewrite_casts(session, files, CAST_VARIABLES, files[1].time_start, files[2].time_end) is None
  assert session.has_uncommitted_changes  # the first batch was written in place
  written = write_casts(session, files, CAST_VARIABLES, files[1].time_start)
  session.commit("from the start")

  assert written.rows == 3
  ds = load(repo)
  assert casts_of(ds) == [[0.0] * 2, [10.0] * 2, [20.0] * 3, [3.0] * 2]
  assert ds.sizes == {"obs": 9, "profile": 4}


def test_appending_a_cast_rewrites_only_the_last_chunks(filesystem, small_chunks):
  # 3 casts of 3 samples: 9 samples, in chunks of 4
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 3) for i in range(3)]
  repo, before, _ = commit(1, files)

  new = cast_file(filesystem / "3.nc", NEW_YEAR_2024 + 3 * DAY, [3.0, 3.0])
  repo, after, written = commit(1, [*files, new], start=new.time_start)
  assert written.rows == 1
  assert (written.time_start, written.time_end) == (utc(2024, 1, 1), utc(2024, 1, 4))

  ds = load(repo, after)
  assert casts_of(ds) == [[0.0] * 3, [1.0] * 3, [2.0] * 3, [3.0] * 2]
  # samples 8 and 9 to 10 are in chunk 2; the casts are all in chunk 0
  changed = changed_chunks(repo, before, after)
  assert changed["temperature"] == [(2,)]
  assert changed["row_size"] == [(0,)]


def test_writing_from_a_cast_replaces_the_casts_after_it(filesystem):
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 3) for i in range(3)]
  repo, _, _ = commit(1, files)

  # the middle cast has more samples now, and the last one is gone
  changed = cast_file(filesystem / "1.nc", NEW_YEAR_2024 + DAY, [10.0] * 5)
  repo, snapshot, written = commit(1, [files[0], changed], start=changed.time_start)
  assert written.rows == 1
  ds = load(repo, snapshot)
  assert casts_of(ds) == [[0.0] * 3, [10.0] * 5]
  assert ds.sizes == {"obs": 8, "profile": 2}


def test_removing_every_file_leaves_no_data(filesystem):
  repo, _, _ = commit(1, [cast_file(filesystem / "a.nc", NEW_YEAR_2024, [1.0])])
  repo, _, written = commit(1, [])
  assert (written.rows, written.time_start) == (0, None)
  assert list(zarr.open_group(repo.readonly_session(BRANCH).store, mode="r").array_keys()) == []


def rewrite(dataset_id: int, files, start, end):
  repo = open_or_create_repo(dataset_id)
  session = repo.writable_session(BRANCH)
  written = rewrite_casts(session, files, CAST_VARIABLES, start, end)
  return repo, (session.commit("rewrite") if session.has_uncommitted_changes else None), written


def test_corrected_cast_is_rewritten_in_place(filesystem, small_chunks):
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 3) for i in range(3)]
  repo, before, _ = commit(1, files)

  corrected = cast_file(filesystem / "1.nc", NEW_YEAR_2024 + DAY, [10.0, 11.0, 12.0], attrs={"latitude": 46.5, "longitude": 6.6})
  repo, after, written = rewrite(1, [files[0], corrected, files[2]], corrected.time_start, corrected.time_end)
  assert written is not None and written.rows == 1

  ds = load(repo, after)
  assert casts_of(ds) == [[0.0] * 3, [10.0, 11.0, 12.0], [2.0] * 3]
  assert np.array_equal(ds["latitude"].values, [np.nan, 46.5, np.nan], equal_nan=True)
  # samples 3 to 5 are in chunks 0 and 1, and the profile_time and row_size didn't change
  changed = changed_chunks(repo, before, after)
  assert changed["temperature"] == [(0,), (1,)]
  assert "row_size" not in changed and "profile_time" not in changed


@pytest.mark.parametrize("change", ["more samples", "another time", "removed"])
def test_casts_that_changed_shape_cant_be_rewritten_in_place(filesystem, change):
  files = [cast_file(filesystem / f"{i}.nc", NEW_YEAR_2024 + i * DAY, [float(i)] * 3) for i in range(3)]
  commit(1, files)
  start, end = files[1].time_start, files[1].time_end

  if change == "more samples":
    files[1] = cast_file(filesystem / "1.nc", NEW_YEAR_2024 + DAY, [1.0] * 4)
  elif change == "another time":
    files[1] = cast_file(filesystem / "1.nc", NEW_YEAR_2024 + DAY + 60, [1.0] * 3)
    end = files[1].time_end
  else:
    del files[1]

  _, snapshot, written = rewrite(1, files, start, end)
  assert (written, snapshot) == (None, None)


def test_a_new_variable_cant_be_rewritten_in_place(filesystem):
  files = [cast_file(filesystem / "a.nc", NEW_YEAR_2024, [1.0, 2.0])]
  repo = open_or_create_repo(1)
  session = repo.writable_session(BRANCH)
  write_casts(session, files, [v for v in CAST_VARIABLES if v is not CAST_TEMPERATURE])
  session.commit("write")
  _, _, written = rewrite(1, files, files[0].time_start, files[0].time_end)
  assert written is None
