"""
Writes the data of a  dataset into its Icechunk repository.

The repository's root group is one xarray dataset with:
- `time`: the whole time axis, sorted and unique
- the second axis, if the dataset has one (a `timeSeriesProfile`'s `depth`): the sorted union of the axis values of all files.
  A file's values are NaN at the axis values it doesn't have.
- one float64 array per variable on `(time,)` or `(time, axis)`, chunked along time with about `CHUNK_BYTES` per chunk.

Two ways to write:
- `write`: the whole dataset (`start=None`) or everything from `start` on: the store is cut at `start` and the files are read again from there and appended. The chunks before `start` stay as they are.
- `rewrite_region`: the time steps between `start` and `end` in place, when the files still have exactly those time steps. Only the chunks of that range are written.

Both read the files' times first, then the data in time ranges of about `WRITE_BATCH_BYTES` to bound memory.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import xarray as xr
import zarr
from icechunk import Session
from icechunk.xarray import to_icechunk
from zarr.errors import GroupNotFoundError

from app.enums import FeatureType
from app.file_reading import DataError, axis_noun, axis_variable, depth_variable, read_file, read_times, time_variable
from app.inspection import utc_datetime
from app.schemas.variables import VariableCommon

CHUNK_BYTES = 256 * 1024  # uncompressed bytes per chunk of a variable
TIME_CHUNK_BYTES = 1024 * 1024  # the time coordinate is read whole whenever the store is opened, so its chunks are larger
TIME_UNITS = "nanoseconds since 1970-01-01"  # exact for any datetime64[ns]
WRITE_BATCH_BYTES = 256 * 1024 * 1024  # float64 bytes of data combined and written at once. A write needs a bit more than this in memory


@dataclass
class SourceFile:
  """An archived file and the time range it covers"""

  path: Path
  time_start: datetime
  time_end: datetime


@dataclass
class FileTimes:
  """The times of a file's time steps in the time range being written"""

  path: Path
  times: np.ndarray  # datetime64[ns], not empty
  first: np.datetime64  # the earliest and latest of them
  last: np.datetime64


@dataclass
class Written:
  """What a write did. And the extents of the store afterwards."""

  rows: int  # time steps written
  time_start: datetime | None = None  # the store's extents after the write. `None` when it has no data
  time_end: datetime | None = None
  depth_min: float | None = None  # `None` for a `timeSeries`
  depth_max: float | None = None
  warnings: list[str] = field(default_factory=list)


def write(
  session: Session,
  files: Sequence[SourceFile],
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  axis: np.ndarray | None,
  start: datetime | None = None,
) -> Written:
  """
  Writes the whole dataset (`start=None`) or everything from `start` on.
  The store is cut at `start` and the files are read again from there and appended.
  The chunks before `start` stay as they are.

  Returns the number of time steps written and the extents of the store afterwards.
  """
  time_name = time_variable(variables).key
  is_full_data_range = start is None or time_name not in array_names(session)
  if is_full_data_range:
    zarr.open_group(session.store, mode="w")  # an empty root group, so a dataset whose files are all gone has no data
    lower = None
  else:
    lower = _datetime64(start)
    _truncate(session, time_name, lower)  # the store at `start` so that the files are read again from there and appended

  relevant_files = [file.path for file in files if lower is None or _datetime64(file.time_end) >= lower]
  file_times = read_file_times(relevant_files, variables, feature_type, lower, None)
  rows, warnings = 0, []
  is_data_written = not is_full_data_range

  for window_start, window_end in _windows(file_times, _step_bytes(variables, feature_type, axis)):
    combined_dataset, window_warnings = combine(
      _overlapping(file_times, window_start, window_end), variables, feature_type, window_start, window_end, axis
    )
    warnings += window_warnings
    if combined_dataset is None:
      continue

    if is_data_written:
      # data has already been written, so this is an append
      to_icechunk(combined_dataset, session, append_dim=time_name, mode="a-")  # mode "a-" leaves the second axis alone
    else:
      # this is the first data written, so the store is empty and we can write it as a new dataset
      to_icechunk(combined_dataset, session, mode="w", encoding=_encoding(combined_dataset, time_name))
      is_data_written = True
    rows += combined_dataset.sizes[time_name]
    del combined_dataset  # free the window's data before the next one is combined

  return _extents(session, rows, warnings, variables, feature_type)


def rewrite_region(
  session: Session,
  files: Sequence[SourceFile],
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  axis: np.ndarray | None,
  start: datetime,
  end: datetime,
) -> Written | None:
  """
  Writes the time steps between `start` and `end` (both included) again from the `files` that cover them.
  Returns `None`, if the files' time steps in that range differ from the store's.
  The store is not cut, so the chunks before `start` and after `end` stay as they are.
  """
  time_name = time_variable(variables).key
  if time_name not in array_names(session):
    return None
  store = xr.open_zarr(session.store, consolidated=False, chunks=None)

  lower, upper = _datetime64(start), _datetime64(end)
  times = store[time_name].values
  first, last = int(np.searchsorted(times, lower, side="left")), int(np.searchsorted(times, upper, side="right"))
  relevant_files = [file.path for file in files if _datetime64(file.time_start) <= upper and _datetime64(file.time_end) >= lower]
  file_times = read_file_times(relevant_files, variables, feature_type, lower, upper + np.timedelta64(1, "ns"))

  # checked before anything is written: the files must have exactly the store's time steps in the range, and no variable it doesn't have
  new_times = np.unique(np.concatenate([file.times for file in file_times])) if file_times else np.array([], dtype="datetime64[ns]")
  if not np.array_equal(new_times, times[first:last]) or not _data_names(variables, feature_type) <= set(store.data_vars):
    return None

  axis_var = axis_variable(variables, feature_type)
  warnings: list[str] = []
  for window_start, window_end in _windows(file_times, _step_bytes(variables, feature_type, axis)):
    combined_dataset, window_warnings = combine(
      _overlapping(file_times, window_start, window_end), variables, feature_type, window_start, window_end, axis
    )
    warnings += window_warnings
    if combined_dataset is None:
      continue
    region = combined_dataset.drop_vars([axis_var.key] if axis_var is not None else [])  # the second axis is not written
    rows = slice(int(np.searchsorted(times, window_start)), int(np.searchsorted(times, window_end)))  # the window's time steps in the store
    to_icechunk(region, session, region={time_name: rows}, mode="r+")
    del combined_dataset, region

  return _extents(session, len(new_times), warnings, variables, feature_type)


def read_file_times(
  paths: Sequence[Path], variables: Sequence[VariableCommon], feature_type: FeatureType, start: np.datetime64 | None, end: np.datetime64 | None
) -> list[FileTimes]:
  """The times of each file's time steps from `start` to `end`. Files without any are left out."""
  file_times = []
  for path in sorted(paths):
    times = read_times(path, variables, feature_type, start, end)
    if len(times):
      file_times.append(FileTimes(path=path, times=times, first=times.min(), last=times.max()))
  return file_times


def _windows(file_times: Sequence[FileTimes], step_bytes: int) -> list[tuple[np.datetime64, np.datetime64]]:
  """
  Time ranges (start, end excluded) that together hold every time step of the files, each with about `WRITE_BATCH_BYTES` of data.
  """
  if not file_times:
    return []

  times = np.sort(np.concatenate([file.times for file in file_times]))
  steps = max(1, WRITE_BATCH_BYTES // step_bytes)
  starts = np.unique(times[::steps])  # unique, as a time in several files can start several ranges
  ends = np.append(starts[1:], times[-1] + np.timedelta64(1, "ns"))
  return list(zip(starts, ends, strict=True))


def _overlapping(file_times: Sequence[FileTimes], start: np.datetime64, end: np.datetime64) -> list[FileTimes]:
  """The files with time steps from `start` to `end`"""
  return [file for file in file_times if file.first < end and file.last >= start]


def _data_names(variables: Sequence[VariableCommon], feature_type: FeatureType) -> set[str]:
  """The keys of the variables that are written as arrays on time: all but the time and the second axis."""
  time_var, axis_var = time_variable(variables), axis_variable(variables, feature_type)
  return {variable.key for variable in variables if variable is not time_var and variable is not axis_var}


def _step_bytes(variables: Sequence[VariableCommon], feature_type: FeatureType, axis: np.ndarray | None) -> int:
  """The bytes of one time step in the store: 8 for each value of the variables on time, one per value of the second axis if they have it."""
  time_var, axis_var = time_variable(variables), axis_variable(variables, feature_type)
  axis_dim = axis_var.dimensions[0] if axis_var is not None and axis_var.dimensions else None
  values = 0
  for variable in variables:
    if variable is time_var or variable is axis_var:
      # the time and the second axis are not counted, as they don't have values per time step
      continue
    values += len(axis) if axis is not None and axis_dim in variable.dimensions else 1

  return 8 * max(1, values)


def combine(
  file_times: Sequence[FileTimes],
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  start: np.datetime64,
  end: np.datetime64,
  axis: np.ndarray | None,
) -> tuple[xr.Dataset | None, list[str]]:
  """
  The data of the files from `start` to `end` (excluded), sorted by time, every variable as float64.
  A time step that's in several files (or several times in one) keeps the values of the file that sorts last by path.
  `None` if no file has data in the range.

  To keep memory low, the files' times are read first to know where each of their time steps goes. Then the combined arrays are
  allocated once, and each file's values are put in place as it's read.
  """
  time_name = time_variable(variables).key
  axis_var = axis_variable(variables, feature_type)

  # 1. the time steps of each file in the range
  in_range = [(file.path, file.times[(file.times >= start) & (file.times < end)]) for file in sorted(file_times, key=lambda file: file.path)]
  in_range = [(path, times) for path, times in in_range if len(times)]
  if not in_range:
    return None, []

  # 2. where each file's time steps go: sorted by time, and of a time step that's in more than one file, only the last one by path.
  # A stable sort keeps the time steps of a later file after those of an earlier one, so the last of equal times is the one kept
  all_times = np.concatenate([times for _, times in in_range])
  order = np.argsort(all_times, kind="stable")
  sorted_times = all_times[order]
  duplicated = np.append(sorted_times[:-1] == sorted_times[1:], False)  # equal times are next to each other once sorted
  times = sorted_times[~duplicated]
  destination = np.full(len(all_times), -1)  # the row of each time step in the combined arrays. -1 if a later one replaces it
  destination[order[~duplicated]] = np.arange(len(times))

  warnings: list[str] = []
  if duplicated.any():
    day = str(start)[:10]
    warnings.append(f"from {day}: {int(duplicated.sum())} time steps are in more than one file, kept the values of the file that sorts last by path")

  # 3. the combined arrays, filled file by file
  data: dict[str, tuple[tuple, np.ndarray, dict]] = {}  # variable key -> (dims, values, attrs)
  coords: dict[str, tuple[tuple, np.ndarray, dict]] = {}
  offset = 0
  for path, expected_times in in_range:
    ds = read_file(path, variables, feature_type, start, end)
    if not np.array_equal(ds[time_name].values, expected_times):
      raise DataError(f"{path.name}: the file changed while it was read")
    if axis_var is not None:
      ds = _on_axis(ds, path, axis_var.key, axis, axis_noun(feature_type))

    rows = destination[offset : offset + len(expected_times)]
    offset += len(expected_times)
    kept = rows >= 0
    target = _as_slice(rows) if kept.all() else rows[kept]  # a slice when the file's time steps go to consecutive rows, which is the usual case

    if not coords:
      coords[time_name] = ((time_name,), times, ds[time_name].attrs)
      if axis_var is not None:
        coords[axis_var.key] = ((axis_var.key,), ds[axis_var.key].values, ds[axis_var.key].attrs)

    _insert_data_into_arrays(data, ds, len(times), target, None if kept.all() else kept)
    del ds  # free the file's values before the next one is read

  return xr.Dataset(data, coords=coords), warnings


def _insert_data_into_arrays(
  data: dict[str, tuple[tuple, np.ndarray, dict]], ds: xr.Dataset, length: int, target: slice | np.ndarray, kept: np.ndarray | None
) -> None:
  """
  Puts a file's values into the combined arrays at the rows `target`. With `kept`, only the file's time steps it marks.
  A combined array is allocated (`length` rows, float64, NaN) when the first file with its variable is put.
  """
  for name, var in ds.data_vars.items():
    key = str(name)
    if key not in data:
      data[key] = (var.dims, np.full((length, *var.shape[1:]), np.nan), var.attrs)
    values = var.values
    data[key][1][target] = values if kept is None else values[kept]


def _as_slice(rows: np.ndarray) -> slice | np.ndarray:
  """The rows as a slice if they're consecutive, so assigning to them doesn't index each row."""
  if len(rows) and (np.diff(rows) == 1).all():
    return slice(int(rows[0]), int(rows[-1]) + 1)
  return rows


def _on_axis(ds: xr.Dataset, path: Path, axis_name: str, axis: np.ndarray | None, noun: str) -> xr.Dataset:
  """The file's data on the dataset's second axis: NaN at the axis values the file doesn't have. Axis values that are NaN are dropped."""
  if axis is None:
    raise DataError(f"the axis '{axis_name}' is needed to write the data")

  values = ds[axis_name].values
  ds = ds.isel({axis_name: np.isfinite(values)})  # drop NaN axis values
  if len(np.unique(ds[axis_name].values)) != ds.sizes[axis_name]:
    raise DataError(f"{path.name}: the {noun} variable '{axis_name}' has the same value more than once")

  # reindexing would silently drop the values that aren't on the axis
  missing = np.setdiff1d(ds[axis_name].values, axis)
  if missing.size:
    what, axis_label = ("depths", "depth axis") if noun == "depth" else (f"{axis_name} values", "axis")
    raise DataError(
      f"{path.name}: has {what} that aren't on the dataset's {axis_label}: {', '.join(f'{value:g}' for value in missing)}. Rebuild the dataset"
    )

  attrs = ds[axis_name].attrs
  ds = ds.reindex({axis_name: axis})
  ds[axis_name].attrs = attrs
  return ds


def _encoding(ds: xr.Dataset, time_name: str) -> dict:
  """The encoding of a new store: exact times and chunks of about `CHUNK_BYTES` along time with whole second axes."""
  encoding: dict = {time_name: {"units": TIME_UNITS, "dtype": "int64", "chunks": (TIME_CHUNK_BYTES // 8,)}}

  for name, var in ds.data_vars.items():
    additional_dims = [ds.sizes[dim] for dim in var.dims[1:]]  # the second axis, if any
    num_rows = max(1, CHUNK_BYTES // (var.dtype.itemsize * int(np.prod(additional_dims, dtype=int))))
    encoding[name] = {
      "chunks": (num_rows, *additional_dims)
    }  # the second axis is not chunked, so that a chunk of a variable has the whole axis and can be read in one go

  return encoding


def _truncate(session: Session, time_name: str, lower: np.datetime64) -> None:
  """Cuts every array on time at the first time step at or after `lower`.The chunks after that are deleted."""
  times = xr.open_zarr(session.store, consolidated=False, chunks=None)[time_name].values
  keep = int(np.searchsorted(times, lower, side="left"))
  group = zarr.open_group(session.store, mode="r+")
  for _, array in group.arrays():
    dims = array.metadata.dimension_names
    if dims and dims[0] == time_name and array.shape[0] != keep:  # the array has a time dimension and is longer than the new length
      array.resize((keep, *array.shape[1:]))  # the chunks after the new length are deleted and the last chunk is truncated to the new length


def _extents(session: Session, rows: int, warnings: list[str], variables: Sequence[VariableCommon], feature_type: FeatureType) -> Written:
  """The extents of the store after a write and the number of time steps written."""
  written = Written(rows=rows, warnings=warnings)
  time_name = time_variable(variables).key
  if time_name not in array_names(session):
    return written

  store = xr.open_zarr(session.store, consolidated=False, chunks=None)
  times = store[time_name].values
  if len(times):
    written.time_start, written.time_end = utc_datetime(times[0]), utc_datetime(times[-1])

  depth_var = depth_variable(variables, feature_type)
  if depth_var is not None and len(times):
    depths = store[depth_var.key].values
    if np.isfinite(depths).any():
      written.depth_min, written.depth_max = float(np.nanmin(depths)), float(np.nanmax(depths))
  return written


def array_names(session: Session) -> set[str]:
  """The arrays in the root group. A new repository has no root group yet."""
  try:
    return set(zarr.open_group(session.store, mode="r").array_keys())
  except GroupNotFoundError:
    return set()


def _datetime64(value: datetime) -> np.datetime64:
  """`datetime64[ns]` in UTC, without a time zone."""
  return np.datetime64(value.astimezone(UTC).replace(tzinfo=None), "ns")
