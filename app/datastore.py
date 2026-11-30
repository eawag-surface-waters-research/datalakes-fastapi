"""
Writes the data of a  dataset into its Icechunk repository.

The repository's root group is one xarray dataset with:
- `time`: the whole time axis, sorted and unique
- `depth` (`timeSeriesProfile` only): the sorted union of the depths of all files. Values are NaN at the depths it doesn't have.
- one float64 array per variable on `(time,)` or `(time, depth)`, chunked along time with about `CHUNK_BYTES` per chunk.

Two ways to write:
- `write`: the whole dataset (`start=None`) or everything from `start` on: the store is cut at `start` and the files are read again from there and appended. The chunks before `start` stay as they are.
- `rewrite_region`: the time steps between `start` and `end` in place, when the files still have exactly those time steps. Only the chunks of that range are written.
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
from app.file_reading import DataError, depth_variable, read_file, time_variable
from app.inspection import utc_datetime
from app.schemas.variables import VariableCommon

CHUNK_BYTES = 256 * 1024  # uncompressed bytes per chunk of a variable
TIME_CHUNK_BYTES = 1024 * 1024  # the time coordinate is read whole whenever the store is opened, so its chunks are larger
TIME_UNITS = "nanoseconds since 1970-01-01"  # exact for any datetime64[ns]


@dataclass
class SourceFile:
  """An archived file and the time range it covers"""

  path: Path
  time_start: datetime
  time_end: datetime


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
  depths: np.ndarray | None,
  start: datetime | None = None,
) -> Written:
  """
  Writes the whole dataset (`start=None`) or everything from `start` on.
  The store is cut at `start` and the files are read again from there and appended.
  The chunks before `start` stay as they are.

  Returns the number of time steps written and the extents of the store afterwards.
  """
  time_name = time_variable(variables).name
  is_full_data_range = start is None or time_name not in array_names(session)
  if is_full_data_range:
    zarr.open_group(session.store, mode="w")  # an empty root group, so a dataset whose files are all gone has no data
    lower = None
  else:
    lower = _datetime64(start)
    _truncate(session, time_name, lower)  # the store at `start` so that the files are read again from there and appended

  relevant_files = [file for file in files if lower is None or _datetime64(file.time_end) >= lower]
  rows, warnings = 0, []
  is_data_written = not is_full_data_range

  if relevant_files:
    first = lower if lower is not None else min(_datetime64(file.time_start) for file in relevant_files)
    last = max(_datetime64(file.time_end) for file in relevant_files)

    for window_start, window_end in _years(first, last):  # batch files by year to keep memory usage low
      window_start = max(window_start, first)
      relevant_file_paths = [
        file.path for file in relevant_files if _datetime64(file.time_start) < window_end and _datetime64(file.time_end) >= window_start
      ]
      combined_dataset, window_warnings = combine(relevant_file_paths, variables, feature_type, window_start, window_end, depths)
      warnings += window_warnings

      if combined_dataset is None:
        continue

      if is_data_written:
        # data has already been written, so this is an append
        to_icechunk(combined_dataset, session, append_dim=time_name, mode="a-")  # mode "a-" leaves the depth axis alone
      else:
        # this is the first data written, so the store is empty and we can write it as a new dataset
        to_icechunk(combined_dataset, session, mode="w", encoding=_encoding(combined_dataset, time_name))
        is_data_written = True
      rows += combined_dataset.sizes[time_name]

  return _extents(session, rows, warnings, variables, feature_type)


def rewrite_region(
  session: Session,
  files: Sequence[SourceFile],
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  depths: np.ndarray | None,
  start: datetime,
  end: datetime,
) -> Written | None:
  """
  Writes the time steps between `start` and `end` (both included) again from the `files` that cover them.
  Returns `None`, if the files' time steps in that range differ from the store's.
  The store is not cut, so the chunks before `start` and after `end` stay as they are.
  """
  time_name = time_variable(variables).name
  if time_name not in array_names(session):
    return None
  store = xr.open_zarr(session.store, consolidated=False, chunks=None)

  lower, upper = _datetime64(start), _datetime64(end)
  times = store[time_name].values
  first, last = int(np.searchsorted(times, lower, side="left")), int(np.searchsorted(times, upper, side="right"))
  relevant_files = [file for file in files if _datetime64(file.time_start) <= upper and _datetime64(file.time_end) >= lower]
  combined_dataset, warnings = combine(
    [file.path for file in relevant_files], variables, feature_type, lower, upper + np.timedelta64(1, "ns"), depths
  )

  new_times = np.array([], dtype="datetime64[ns]") if combined_dataset is None else combined_dataset[time_name].values
  if not np.array_equal(new_times, times[first:last]) or (
    combined_dataset is not None and not set(combined_dataset.data_vars) <= set(store.data_vars)
  ):
    # the files don't have exactly the time steps of the store in that range, so we can't rewrite it
    return None

  if combined_dataset is not None:
    depth_var = depth_variable(variables, feature_type)
    region = combined_dataset.drop_vars([depth_var.name] if depth_var is not None else [])  # the depth axis is not written
    to_icechunk(region, session, region={time_name: slice(first, last)}, mode="r+")

  return _extents(session, len(new_times), warnings, variables, feature_type)


def combine(
  paths: Sequence[Path],
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  start: np.datetime64,
  end: np.datetime64,
  depths: np.ndarray | None,
) -> tuple[xr.Dataset | None, list[str]]:
  """
  The data of the files in `paths` from `start` to `end` (excluded).
  A time step that's in several files (or several times in one) keeps the values of the file that sorts last by path.
  `None` if no file has data in the range.
  """
  time_name = time_variable(variables).name
  depth_var = depth_variable(variables, feature_type)

  parts: list[xr.Dataset] = []
  for path in sorted(paths):
    ds = read_file(path, variables, feature_type)
    times = ds[time_name].values
    ds = ds.isel({time_name: (times >= start) & (times < end)})
    if not ds.sizes[time_name]:
      continue
    if depth_var is not None:
      ds = _on_depths(ds, path, depth_var.name, depths)
    parts.append(ds)

  if not parts:
    return None, []

  combined = xr.concat(parts, dim=time_name, data_vars="all", coords="minimal", compat="override", join="exact") if len(parts) > 1 else parts[0]

  # a stable sort keeps the time steps of a later file after those of an earlier one
  combined = combined.isel({time_name: np.argsort(combined[time_name].to_numpy(), kind="stable")})
  duplicated = combined.indexes[time_name].duplicated(keep="last")

  warnings: list[str] = []
  if duplicated.any():
    combined = combined.isel({time_name: ~duplicated})
    day = str(start)[:10]
    warnings.append(f"from {day}: {int(duplicated.sum())} time steps are in more than one file, kept the values of the file that sorts last by path")

  # fix the dtypes of the variables to float64
  for name in combined.data_vars:
    variable_name = str(name)
    combined[variable_name] = combined[variable_name].astype("float64")

  return combined, warnings


def _on_depths(ds: xr.Dataset, path: Path, depth_name: str, depths: np.ndarray | None) -> xr.Dataset:
  """The file's data on the dataset's depth axis: NaN at the depths the file doesn't have. Depths that are NaN are dropped."""
  if depths is None:
    raise DataError("a timeSeriesProfile needs a depth axis to be written")

  values = ds[depth_name].values
  ds = ds.isel({depth_name: np.isfinite(values)})  # drop NaN depths
  if len(np.unique(ds[depth_name].values)) != ds.sizes[depth_name]:
    raise DataError(f"{path.name}: the depth variable '{depth_name}' has the same value more than once")

  # reindexing would silently drop the values at depths that aren't on the axis
  missing = np.setdiff1d(ds[depth_name].values, depths)
  if missing.size:
    raise DataError(
      f"{path.name}: has depths that aren't on the dataset's depth axis: {', '.join(f'{value:g}' for value in missing)}. Rebuild the dataset"
    )

  attrs = ds[depth_name].attrs
  ds = ds.reindex({depth_name: depths})
  ds[depth_name].attrs = attrs
  return ds


def _encoding(ds: xr.Dataset, time_name: str) -> dict:
  """The encoding of a new store: exact times and chunks of about `CHUNK_BYTES` along time with whole depth axes."""
  encoding: dict = {time_name: {"units": TIME_UNITS, "dtype": "int64", "chunks": (TIME_CHUNK_BYTES // 8,)}}

  for name, var in ds.data_vars.items():
    additional_dims = [ds.sizes[dim] for dim in var.dims[1:]]  # the depth axis, if any
    num_rows = max(1, CHUNK_BYTES // (var.dtype.itemsize * int(np.prod(additional_dims, dtype=int))))
    encoding[name] = {
      "chunks": (num_rows, *additional_dims)
    }  # the depth axis is not chunked, so that a chunk of a variable has the whole depth axis and can be read in one go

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
  time_name = time_variable(variables).name
  if time_name not in array_names(session):
    return written

  store = xr.open_zarr(session.store, consolidated=False, chunks=None)
  times = store[time_name].values
  if len(times):
    written.time_start, written.time_end = utc_datetime(times[0]), utc_datetime(times[-1])

  depth_var = depth_variable(variables, feature_type)
  if depth_var is not None and len(times):
    depths = store[depth_var.name].values
    if np.isfinite(depths).any():
      written.depth_min, written.depth_max = float(np.nanmin(depths)), float(np.nanmax(depths))
  return written


def array_names(session: Session) -> set[str]:
  """The arrays in the root group. A new repository has no root group yet."""
  try:
    return set(zarr.open_group(session.store, mode="r").array_keys())
  except GroupNotFoundError:
    return set()


def _years(first: np.datetime64, last: np.datetime64) -> list[tuple[np.datetime64, np.datetime64]]:
  """The calendar years (UTC) from the one of `first` to the one of `last`, each as (start, end excluded)."""
  first_year, last_year = int(str(first)[:4]), int(str(last)[:4])
  return [(np.datetime64(f"{year}-01-01", "ns"), np.datetime64(f"{year + 1}-01-01", "ns")) for year in range(first_year, last_year + 1)]


def _datetime64(value: datetime) -> np.datetime64:
  """`datetime64[ns]` in UTC, without a time zone."""
  return np.datetime64(value.astimezone(UTC).replace(tzinfo=None), "ns")
