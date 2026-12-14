from pathlib import Path

import numpy as np
import pytest
import xarray as xr
import zarr

from app import datastore
from app.datastore import SourceFile, rewrite_region, write
from app.file_reading import DataError, read_file
from app.inspection import utc_datetime
from app.repos import BRANCH, open_or_create_repo
from app.tests.test_file_reading import (
  DEPTH,
  NEW_YEAR_2024,
  PROFILE_TEMPERATURE,
  PROFILE_VARIABLES,
  SPECTRAL_VARIABLES,
  TEMPERATURE,
  TIME,
  TS,
  TSP,
  VARIABLES,
  netcdf,
  profile_netcdf,
  spectral_netcdf,
  utc,
)

HOUR = 3600
DAY = 24 * HOUR


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  return tmp_path


@pytest.fixture
def batch_steps(monkeypatch):
  """Sets how many time steps of the 1-D temperature (8 bytes each) are combined and written at once."""
  return lambda steps: monkeypatch.setattr(datastore, "WRITE_BATCH_BYTES", steps * 8)


@pytest.fixture
def small_chunks(monkeypatch):
  """Chunks of 4 time steps for 1-D variables (and the time coordinate), so tests can see which chunks a write touched."""
  monkeypatch.setattr(datastore, "CHUNK_BYTES", 4 * 8)
  monkeypatch.setattr(datastore, "TIME_CHUNK_BYTES", 4 * 8)


def source(path: Path, variables=VARIABLES, feature_type=TS) -> SourceFile:
  """The file with its time range, as the file index has it after the checks."""
  times = read_file(path, variables, feature_type)["time"].values
  return SourceFile(path=path, time_start=utc_datetime(times.min()), time_end=utc_datetime(times.max()))


def hourly(path: Path, first_hour: int, values) -> Path:
  return netcdf(path, [NEW_YEAR_2024 + (first_hour + i) * HOUR for i in range(len(values))], values)


def commit(dataset_id: int, files, variables=VARIABLES, feature_type=TS, depths=None, start=None):
  """Writes into the dataset's repository and commits. Returns the repository, the new snapshot and what was written."""
  repo = open_or_create_repo(dataset_id)
  session = repo.writable_session(BRANCH)
  written = write(session, files, variables, feature_type, depths, start)
  return repo, session.commit("write"), written


def load(repo, snapshot_id: str | None = None) -> xr.Dataset:
  session = repo.readonly_session(snapshot_id=snapshot_id) if snapshot_id else repo.readonly_session(BRANCH)
  return xr.open_zarr(session.store, consolidated=False, chunks=None).load()


def changed_chunks(repo, before: str, after: str) -> dict[str, list[tuple[int, ...]]]:
  updated = repo.diff(from_snapshot_id=before, to_snapshot_id=after).updated_chunks
  return {path.strip("/"): sorted(map(tuple, chunks)) for path, chunks in updated.items()}


def test_writes_every_file_sorted_by_time(filesystem):
  # b.nc is earlier in time than a.nc: the time steps are sorted, not the files
  a = hourly(filesystem / "a.nc", 2, [12.0, 13.0])
  b = hourly(filesystem / "b.nc", 0, [10.0, 11.0])

  repo, _, written = commit(1, [source(a), source(b)])
  assert (written.rows, written.warnings) == (4, [])
  assert (written.time_start, written.time_end) == (utc(2024, 1, 1), utc(2024, 1, 1, 3))
  assert (written.depth_min, written.depth_max) == (None, None)

  ds = load(repo)
  assert list(ds.data_vars) == ["temperature"]  # the dataset's name, not the file's
  assert ds["temperature"].values.tolist() == [10.0, 11.0, 12.0, 13.0]
  assert ds["temperature"].attrs == {"units": "degC", "description": "Water temperature"}
  assert ds["time"].values[0] == np.datetime64("2024-01-01T00:00:00")


def test_store_encoding(filesystem):
  path = hourly(filesystem / "a.nc", 0, [1.0, 2.0])
  repo, _, _ = commit(1, [source(path)])

  group = zarr.open_group(repo.readonly_session(BRANCH).store, mode="r")
  assert group.metadata.zarr_format == 3
  assert group["temperature"].dtype == np.float64
  assert group["temperature"].chunks == (datastore.CHUNK_BYTES // 8,)
  assert group["time"].chunks == (datastore.TIME_CHUNK_BYTES // 8,)
  assert group["time"].attrs["units"] == "nanoseconds since 1970-01-01"
  assert group["time"].dtype == np.int64


def test_writes_files_across_years(filesystem):
  a = netcdf(filesystem / "a.nc", [NEW_YEAR_2024 - 2 * DAY, NEW_YEAR_2024 - DAY, NEW_YEAR_2024 + DAY], [1.0, 2.0, 3.0])
  b = netcdf(filesystem / "b.nc", [NEW_YEAR_2024 + 400 * DAY], [4.0])

  repo, _, written = commit(1, [source(a), source(b)])
  assert written.rows == 4
  assert (written.time_start, written.time_end) == (utc(2023, 12, 30), utc(2025, 2, 4))
  assert load(repo)["temperature"].values.tolist() == [1.0, 2.0, 3.0, 4.0]


def test_duplicate_time_steps_keep_the_last_file(filesystem):
  a = hourly(filesystem / "a.nc", 0, [1.0, 2.0])
  b = hourly(filesystem / "b.nc", 1, [20.0, 30.0])

  repo, _, written = commit(1, [source(b), source(a)])  # sorted by path, whatever order they come in
  assert written.rows == 3
  assert written.warnings == ["from 2024-01-01: 1 time steps are in more than one file, kept the values of the file that sorts last by path"]
  assert load(repo)["temperature"].values.tolist() == [1.0, 20.0, 30.0]


def test_a_file_is_read_one_batch_at_a_time(filesystem, monkeypatch, batch_steps):
  batch_steps(1)
  path = hourly(filesystem / "a.nc", 0, [1.0, 2.0, 3.0])
  read = []
  original = datastore.read_file

  def read_file(*args):
    ds = original(*args)
    read.append(ds["temperature"].values.tolist())
    return ds

  monkeypatch.setattr(datastore, "read_file", read_file)

  repo, _, written = commit(1, [source(path)])
  assert written.rows == 3
  assert read == [[1.0], [2.0], [3.0]]  # each batch reads only its time steps from the file
  assert load(repo)["temperature"].values.tolist() == [1.0, 2.0, 3.0]


def test_batches_write_the_same_as_one_write(filesystem, batch_steps):
  files = [
    source(hourly(filesystem / "a.nc", 0, [0.0, 1.0, 2.0, 3.0])),
    source(hourly(filesystem / "b.nc", 2, [20.0, 30.0, 40.0])),  # overlaps a.nc
    source(hourly(filesystem / "c.nc", 9, [90.0])),
  ]
  whole, _, _ = commit(1, files)
  batch_steps(2)
  batched, _, written = commit(2, files)

  assert written.rows == 6
  assert sum(int(warning.split(": ")[1].split()[0]) for warning in written.warnings) == 2  # the duplicates, counted per batch
  assert load(batched).identical(load(whole))
  assert load(batched)["temperature"].values.tolist() == [0.0, 1.0, 20.0, 30.0, 40.0, 90.0]


def test_a_time_step_in_several_files_is_in_one_batch(filesystem, batch_steps):
  batch_steps(1)
  a = hourly(filesystem / "a.nc", 0, [1.0, 2.0])
  b = hourly(filesystem / "b.nc", 1, [20.0])
  repo, _, written = commit(1, [source(a), source(b)])
  assert written.rows == 2
  assert written.warnings == ["from 2024-01-01: 1 time steps are in more than one file, kept the values of the file that sorts last by path"]
  assert load(repo)["temperature"].values.tolist() == [1.0, 20.0]


def test_time_steps_in_a_file_out_of_order_or_twice(filesystem):
  # unsorted, and 1 h twice in the same file: the later one in the file is kept
  path = netcdf(filesystem / "a.nc", [NEW_YEAR_2024 + hour * HOUR for hour in [2, 1, 0, 1]], [2.0, 1.0, 0.0, 10.0])
  repo, _, written = commit(1, [source(path)])
  assert written.rows == 3
  assert len(written.warnings) == 1
  ds = load(repo)
  assert ds["temperature"].values.tolist() == [0.0, 10.0, 2.0]
  assert list(ds["time"].values) == [np.datetime64("2024-01-01T00:00", "ns") + np.timedelta64(hour, "h") for hour in range(3)]


def test_integer_variables_are_stored_as_float(filesystem):
  path = netcdf(filesystem / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + HOUR], [1.0, 2.0], count=("time", np.array([3, -9999], dtype="int32")))
  count = TEMPERATURE.model_copy(update={"key": "count", "source_name": "count", "unit": None, "decoding": {"missing_values": [-9999]}})
  no_missing = netcdf(filesystem / "b.nc", [NEW_YEAR_2024 + 2 * HOUR], [3.0], count=("time", np.array([5], dtype="int32")))

  repo, _, _ = commit(1, [source(path, [TIME, count]), source(no_missing, [TIME, count])], [TIME, count])
  ds = load(repo)
  assert ds["count"].dtype == np.float64
  assert np.array_equal(ds["count"].values, [3.0, np.nan, 5.0], equal_nan=True)


def test_append_touches_only_the_last_chunk(filesystem, small_chunks):
  files = [source(hourly(filesystem / "a.nc", 0, [float(i) for i in range(10)]))]  # chunks [0-3] [4-7] [8-9]
  repo, before, _ = commit(1, files)

  files.append(source(hourly(filesystem / "b.nc", 10, [10.0, 11.0, 12.0])))
  _, after, written = commit(1, files, start=files[1].time_start)

  assert written.rows == 3
  assert written.time_end == utc(2024, 1, 1, 12)
  assert changed_chunks(repo, before, after) == {"temperature": [(2,), (3,)], "time": [(2,), (3,)]}
  assert load(repo)["temperature"].values.tolist() == [float(i) for i in range(13)]


@pytest.mark.parametrize("change", ["fewer time steps", "more time steps", "removed", "added in the middle"])
def test_writing_from_a_time_gives_the_same_as_writing_everything(filesystem, small_chunks, change):
  a = source(hourly(filesystem / "a.nc", 0, [0.0, 1.0, 2.0, 3.0, 4.0]))
  b = source(hourly(filesystem / "b.nc", 5, [5.0, 6.0, 7.0, 8.0]))
  c = source(hourly(filesystem / "c.nc", 12, [12.0, 13.0, 14.0]))
  repo, before, _ = commit(1, [a, b, c])

  if change == "fewer time steps":
    new_b: SourceFile = source(hourly(b.path, 5, [50.0, 60.0]))
    files, start = [a, new_b, c], b.time_start
  elif change == "more time steps":
    new_b = source(hourly(b.path, 5, [50.0, 60.0, 70.0, 80.0, 90.0, 100.0]))
    files, start = [a, new_b, c], b.time_start
  elif change == "removed":
    files, start = [a, c], b.time_start
  else:
    middle = source(hourly(filesystem / "m.nc", 10, [10.0, 11.0]))
    files, start = [a, b, middle, c], middle.time_start

  _, after, written = commit(1, files, start=start)
  reference, _, expected = commit(2, files)

  xr.testing.assert_identical(load(repo), load(reference))
  assert (written.time_start, written.time_end) == (expected.time_start, expected.time_end)
  assert all(chunk[0] >= 1 for chunks in changed_chunks(repo, before, after).values() for chunk in chunks)  # chunk 0 (hours 0-3) is untouched


def test_removing_every_file_leaves_no_data(filesystem):
  a = source(hourly(filesystem / "a.nc", 0, [1.0, 2.0]))
  repo, _, _ = commit(1, [a])

  _, _, written = commit(1, [], start=a.time_start)
  assert (written.rows, written.time_start, written.time_end) == (0, None, None)
  assert load(repo).sizes["time"] == 0  # the arrays are cut to no time steps


def test_a_file_after_every_file_was_removed(filesystem):
  a = source(hourly(filesystem / "a.nc", 0, [1.0, 2.0]))
  repo, _, _ = commit(1, [a])
  commit(1, [], start=a.time_start)

  b = source(hourly(filesystem / "b.nc", 5, [5.0]))
  _, _, written = commit(1, [b], start=b.time_start)
  assert (written.rows, written.time_start, written.time_end) == (1, utc(2024, 1, 1, 5), utc(2024, 1, 1, 5))
  assert load(repo)["temperature"].values.tolist() == [5.0]


def test_writing_from_a_time_into_an_empty_store_writes_everything(filesystem):
  a = source(hourly(filesystem / "a.nc", 0, [1.0, 2.0]))
  b = source(hourly(filesystem / "b.nc", 2, [3.0]))

  repo, _, written = commit(1, [a, b], start=b.time_start)
  assert written.rows == 3
  assert load(repo)["temperature"].values.tolist() == [1.0, 2.0, 3.0]


def test_region_rewrite_changes_only_its_chunks(filesystem, small_chunks):
  a = source(hourly(filesystem / "a.nc", 0, [float(i) for i in range(5)]))
  b = source(hourly(filesystem / "b.nc", 5, [5.0, 6.0]))
  c = source(hourly(filesystem / "c.nc", 7, [7.0, 8.0, 9.0, 10.0, 11.0]))
  repo, before, _ = commit(1, [a, b, c])  # chunks [0-3] [4-7] [8-11]

  new_b = source(hourly(b.path, 5, [50.0, 60.0]))  # corrected values, same time steps
  session = repo.writable_session(BRANCH)
  written = rewrite_region(session, [a, new_b, c], VARIABLES, TS, None, new_b.time_start, new_b.time_end)
  after = session.commit("region")

  assert written is not None
  assert (written.rows, written.time_start, written.time_end) == (2, utc(2024, 1, 1), utc(2024, 1, 1, 11))
  assert changed_chunks(repo, before, after) == {"temperature": [(1,)]}
  assert load(repo)["temperature"].values.tolist() == [0, 1, 2, 3, 4, 50, 60, 7, 8, 9, 10, 11]


def test_region_rewrite_refuses_other_time_steps(filesystem):
  a = source(hourly(filesystem / "a.nc", 0, [1.0, 2.0, 3.0]))
  repo, _, _ = commit(1, [a])

  shorter = source(hourly(a.path, 0, [1.0, 2.0]))
  session = repo.writable_session(BRANCH)
  assert rewrite_region(session, [shorter], VARIABLES, TS, None, a.time_start, a.time_end) is None
  assert not session.has_uncommitted_changes


def test_region_rewrite_in_batches(filesystem, small_chunks, batch_steps):
  a = source(hourly(filesystem / "a.nc", 0, [float(i) for i in range(10)]))
  repo, _, _ = commit(1, [a])

  batch_steps(3)
  corrected = source(hourly(a.path, 0, [float(10 * i) for i in range(10)]))
  session = repo.writable_session(BRANCH)
  written = rewrite_region(session, [corrected], VARIABLES, TS, None, utc(2024, 1, 1, 2), utc(2024, 1, 1, 8))
  session.commit("region")

  assert written is not None and written.rows == 7
  assert load(repo)["temperature"].values.tolist() == [0, 1, 20, 30, 40, 50, 60, 70, 80, 9]


def test_region_rewrite_in_batches_refuses_before_writing(filesystem, batch_steps):
  a = source(hourly(filesystem / "a.nc", 0, [1.0, 2.0, 3.0, 4.0]))
  repo, _, _ = commit(1, [a])

  batch_steps(1)
  gap = source(netcdf(a.path, [NEW_YEAR_2024 + hour * HOUR for hour in [0, 1, 3]], [1.0, 2.0, 4.0]))  # 2 h is gone
  session = repo.writable_session(BRANCH)
  assert rewrite_region(session, [gap], VARIABLES, TS, None, a.time_start, a.time_end) is None
  assert not session.has_uncommitted_changes  # the first batch, 0 h, matched but wasn't written


def test_region_rewrite_needs_data_in_the_store(filesystem):
  a = source(hourly(filesystem / "a.nc", 0, [1.0]))
  session = open_or_create_repo(1).writable_session(BRANCH)
  assert rewrite_region(session, [a], VARIABLES, TS, None, a.time_start, a.time_end) is None


def profile(path: Path, first_hour: int, depths, temps, **kwargs) -> SourceFile:
  times = [NEW_YEAR_2024 + (first_hour + i) * HOUR for i in range(len(temps))]
  return source(profile_netcdf(path, times, depths, temps, **kwargs), PROFILE_VARIABLES, TSP)


def test_profile_files_are_joined_on_all_depths(filesystem):
  a = profile(filesystem / "a.nc", 0, [1.0, 5.0], [[1.0, 5.0]])
  b = profile(filesystem / "b.nc", 1, [5.0, 10.0, 1.0], [[50.0, 100.0, 10.0]], depth_first=True)

  repo, _, written = commit(1, [a, b], PROFILE_VARIABLES, TSP, np.array([1.0, 5.0, 10.0]))
  assert (written.depth_min, written.depth_max) == (1.0, 10.0)

  ds = load(repo)
  assert ds["temperature"].dims == ("time", "depth")
  assert ds["depth"].values.tolist() == [1.0, 5.0, 10.0]
  assert ds["depth"].attrs == {"units": "m"}
  assert np.array_equal(ds["temperature"].values, [[1.0, 5.0, np.nan], [10.0, 50.0, 100.0]], equal_nan=True)


def test_profile_chunks_hold_the_whole_depth_axis(filesystem):
  a = profile(filesystem / "a.nc", 0, [1.0, 5.0, 10.0], [[1.0, 2.0, 3.0]])
  repo, _, _ = commit(1, [a], PROFILE_VARIABLES, TSP, np.array([1.0, 5.0, 10.0]))

  group = zarr.open_group(repo.readonly_session(BRANCH).store, mode="r")
  assert group["temperature"].chunks == (datastore.CHUNK_BYTES // (8 * 3), 3)


def test_profile_depths_that_are_nan_are_dropped(filesystem):
  a = profile(filesystem / "a.nc", 0, [1.0, np.nan], [[1.0, 2.0]])
  repo, _, _ = commit(1, [a], PROFILE_VARIABLES, TSP, np.array([1.0]))
  assert load(repo)["temperature"].values.tolist() == [[1.0]]


def test_profile_depths_that_repeat_fail(filesystem):
  a = profile(filesystem / "a.nc", 0, [1.0, 1.0], [[1.0, 2.0]])
  repo = open_or_create_repo(1)
  with pytest.raises(DataError, match="a.nc: the depth variable 'depth' has the same value more than once"):
    write(repo.writable_session(BRANCH), [a], PROFILE_VARIABLES, TSP, np.array([1.0]))


def test_profile_append_keeps_the_depth_axis(filesystem, small_chunks):
  depths = np.array([1.0, 5.0])
  a = profile(filesystem / "a.nc", 0, [1.0, 5.0], [[1.0, 5.0]])
  repo, before, _ = commit(1, [a], PROFILE_VARIABLES, TSP, depths)

  b = profile(filesystem / "b.nc", 1, [5.0], [[50.0]])  # only one of the depths
  _, after, _ = commit(1, [a, b], PROFILE_VARIABLES, TSP, depths, start=b.time_start)

  assert "depth" not in changed_chunks(repo, before, after)
  assert np.array_equal(load(repo)["temperature"].values, [[1.0, 5.0], [np.nan, 50.0]], equal_nan=True)


def test_profile_variables_on_time_only(filesystem):
  surface = TEMPERATURE.model_copy(update={"key": "surface", "source_name": "surface"})
  variables = [TIME, DEPTH, PROFILE_TEMPERATURE, surface]
  path = profile_netcdf(filesystem / "a.nc", [NEW_YEAR_2024], [1.0, 5.0], [[1.0, 5.0]], surface=("time", np.array([0.5]), {"units": "degC"}))

  repo, _, _ = commit(1, [source(path, variables, TSP)], variables, TSP, np.array([1.0, 5.0]))
  ds = load(repo)
  assert ds["surface"].dims == ("time",)
  assert ds["surface"].values.tolist() == [0.5]


def test_profile_depths_that_arent_on_the_axis_fail(filesystem):
  # the depth axis comes from the file checks. If a file somehow has other depths, its values must not be dropped silently
  a = profile(filesystem / "a.nc", 0, [1.0, 5.0], [[1.0, 5.0]])
  repo = open_or_create_repo(1)
  with pytest.raises(DataError, match="a.nc: has depths that aren't on the dataset's depth axis: 5. Rebuild the dataset"):
    write(repo.writable_session(BRANCH), [a], PROFILE_VARIABLES, TSP, np.array([1.0]))


# a timeSeries with an axis that isn't vertical, e.g. the wavelength of spectra


def spectrum(path: Path, first_hour: int, wavelengths, values) -> SourceFile:
  times = [NEW_YEAR_2024 + (first_hour + i) * HOUR for i in range(len(values))]
  return source(spectral_netcdf(path, times, wavelengths, values), SPECTRAL_VARIABLES, TS)


def test_spectra_are_joined_on_all_wavelengths(filesystem):
  a = spectrum(filesystem / "a.nc", 0, [400.0, 401.0], [[1.0, 2.0]])
  b = spectrum(filesystem / "b.nc", 1, [401.0, 402.0], [[20.0, 30.0]])

  repo, _, written = commit(1, [a, b], SPECTRAL_VARIABLES, TS, np.array([400.0, 401.0, 402.0]))
  assert (written.depth_min, written.depth_max) == (None, None)  # wavelengths aren't depths

  ds = load(repo)
  assert ds["rsr"].dims == ("time", "wavelength")
  assert ds["wavelength"].values.tolist() == [400.0, 401.0, 402.0]
  assert ds["wavelength"].attrs == {"units": "nm"}
  assert np.array_equal(ds["rsr"].values, [[1.0, 2.0, np.nan], [np.nan, 20.0, 30.0]], equal_nan=True)


def test_spectra_chunks_hold_the_whole_spectrum(filesystem):
  a = spectrum(filesystem / "a.nc", 0, [400.0, 401.0, 402.0], [[1.0, 2.0, 3.0]])
  repo, _, _ = commit(1, [a], SPECTRAL_VARIABLES, TS, np.array([400.0, 401.0, 402.0]))

  group = zarr.open_group(repo.readonly_session(BRANCH).store, mode="r")
  assert group["rsr"].chunks == (datastore.CHUNK_BYTES // (8 * 3), 3)


def test_spectra_rewritten_in_place_keep_the_wavelengths(filesystem, small_chunks):
  wavelengths = np.array([400.0, 401.0])
  a = spectrum(filesystem / "a.nc", 0, [400.0, 401.0], [[1.0, 2.0], [3.0, 4.0]])
  repo, before, _ = commit(1, [a], SPECTRAL_VARIABLES, TS, wavelengths)

  a = spectrum(filesystem / "a.nc", 0, [400.0, 401.0], [[10.0, 20.0], [30.0, 40.0]])  # corrected values, same time steps
  session = repo.writable_session(BRANCH)
  assert rewrite_region(session, [a], SPECTRAL_VARIABLES, TS, wavelengths, a.time_start, a.time_end) is not None
  after = session.commit("rewrite")

  assert "wavelength" not in changed_chunks(repo, before, after)
  assert load(repo)["rsr"].values.tolist() == [[10.0, 20.0], [30.0, 40.0]]


def test_wavelengths_that_arent_on_the_axis_fail(filesystem):
  a = spectrum(filesystem / "a.nc", 0, [400.0, 401.0], [[1.0, 2.0]])
  repo = open_or_create_repo(1)
  with pytest.raises(DataError, match="a.nc: has wavelength values that aren't on the dataset's axis: 401. Rebuild the dataset"):
    write(repo.writable_session(BRANCH), [a], SPECTRAL_VARIABLES, TS, np.array([400.0]))


def test_wavelengths_that_repeat_fail(filesystem):
  a = spectrum(filesystem / "a.nc", 0, [400.0, 400.0], [[1.0, 2.0]])
  repo = open_or_create_repo(1)
  with pytest.raises(DataError, match="a.nc: the axis variable 'wavelength' has the same value more than once"):
    write(repo.writable_session(BRANCH), [a], SPECTRAL_VARIABLES, TS, np.array([400.0]))
