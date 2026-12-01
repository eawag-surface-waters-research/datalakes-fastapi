"""
Writes the casts of a `profile` dataset into its Icechunk repository as a CF contiguous ragged array
(https://cfconventions.org/Data/cf-conventions/cf-conventions-1.13/cf-conventions.html#_contiguous_ragged_array_representation_of_profiles).

The repository's root group is one xarray dataset with two dimensions:
- `profile`: one value per cast, sorted by the cast's time: `profile_time`, `latitude`, `longitude` and`row_size` (the number of the cast's samples)
- `obs`: the samples of all casts back to back, each cast in its file's order: the time variable, every coordinate and every data  and flag variable. A cast's samples start at the sum of the `row_size` of the casts before it.

There are two ways to write:
- `write_casts`: all casts (`start=None`) or the casts from `start` on: the store is cut before the first cast at or after `start`, and the files' casts from there on are read again and appended. The chunks before stay as they are.
- `rewrite_casts`: the casts between `start` and `end` in place, when the files still have exactly those casts with the same number of samples. Only the chunks of those casts are written.

A file is one cast.
"""

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import numpy as np
import xarray as xr
import zarr
from icechunk import Session
from icechunk.xarray import to_icechunk

from app.datastore import CHUNK_BYTES, TIME_CHUNK_BYTES, TIME_UNITS, SourceFile, Written, _datetime64, _years, array_names
from app.file_reading import CAST_ARRAYS, LATITUDE, LONGITUDE, PROFILE_DIM, PROFILE_TIME, ROW_SIZE, SAMPLE_DIM, Cast, read_cast, time_variable
from app.inspection import utc_datetime
from app.schemas.variables import VariableCommon

SAMPLE_CHUNK = CHUNK_BYTES // 8  # samples per chunk of a variable on `obs`
CAST_CHUNK = TIME_CHUNK_BYTES // 8  # casts per chunk of an array on `profile`, which is read whole whenever the store is opened
GROUP_ATTRS = {"featureType": "profile"}


def write_casts(session: Session, files: Sequence[SourceFile], variables: Sequence[VariableCommon], start: datetime | None = None) -> Written:
  """
  Writes all casts (`start=None`) or the casts from `start` on: the store is cut before the first cast at or after `start`, and
  the casts of the files from there on are appended, one calendar year at a time to bound memory.

  Returns the number of casts written and the time extents of the store afterwards.
  """
  is_full = start is None or PROFILE_TIME not in array_names(session)
  if is_full:
    zarr.open_group(session.store, mode="w")  # an empty root group, so a dataset whose files are all gone has no data
    lower = None
  else:
    lower = _datetime64(start)
    _truncate(session, lower)

  relevant_files = [file for file in files if lower is None or _datetime64(file.time_start) >= lower]
  rows, warnings = 0, []
  is_data_written = not is_full

  if relevant_files:
    first = lower if lower is not None else min(_datetime64(file.time_start) for file in relevant_files)
    last = max(_datetime64(file.time_start) for file in relevant_files)

    for window_start, window_end in _years(first, last):
      window_start = max(window_start, first)
      paths = [file.path for file in relevant_files if window_start <= _datetime64(file.time_start) < window_end]
      combined, window_warnings = combine_casts(paths, variables, window_start, window_end)
      warnings += window_warnings
      if combined is None:
        continue

      casts, samples = combined
      if is_data_written:
        to_icechunk(samples, session, append_dim=SAMPLE_DIM, mode="a")
        to_icechunk(casts, session, append_dim=PROFILE_DIM, mode="a")
      else:
        time_name = time_variable(variables).name
        to_icechunk(samples, session, mode="w", encoding=_sample_encoding(samples, time_name))
        to_icechunk(casts, session, mode="a", encoding=_cast_encoding(casts))
        is_data_written = True
      rows += casts.sizes[PROFILE_DIM]

  return _extents(session, rows, warnings)


def rewrite_casts(
  session: Session, files: Sequence[SourceFile], variables: Sequence[VariableCommon], start: datetime, end: datetime
) -> Written | None:
  """
  Writes the casts between `start` and `end` (both included) again from the `files` whose cast is in that range.
  Returns `None` if the files' casts in that range differ from the store's: other cast times, other numbers of samples, or variables
  the store doesn't have. The store is not cut, so the chunks of the other casts stay as they are.
  """
  if PROFILE_TIME not in array_names(session):
    return None
  store = xr.open_zarr(session.store, consolidated=False, chunks=None)

  lower, upper = _datetime64(start), _datetime64(end)
  times, sizes = store[PROFILE_TIME].values, store[ROW_SIZE].values
  first, last = int(np.searchsorted(times, lower, side="left")), int(np.searchsorted(times, upper, side="right"))
  paths = [file.path for file in files if lower <= _datetime64(file.time_start) <= upper]
  combined, warnings = combine_casts(paths, variables, lower, upper + np.timedelta64(1, "ns"))

  if combined is None:
    return None if last > first else _extents(session, 0, warnings)

  casts, samples = combined
  if (
    not np.array_equal(casts[PROFILE_TIME].values, times[first:last])
    or not np.array_equal(casts[ROW_SIZE].values, sizes[first:last])
    or not set(samples.data_vars) <= set(store.data_vars)
  ):
    return None

  offset = int(sizes[:first].sum())
  to_icechunk(samples, session, region={SAMPLE_DIM: slice(offset, offset + samples.sizes[SAMPLE_DIM])}, mode="r+")
  to_icechunk(casts[[LATITUDE, LONGITUDE]], session, region={PROFILE_DIM: slice(first, last)}, mode="r+")  # a cast may have moved
  return _extents(session, casts.sizes[PROFILE_DIM], warnings)


def combine_casts(
  paths: Sequence[Path], variables: Sequence[VariableCommon], start: np.datetime64, end: np.datetime64
) -> tuple[tuple[xr.Dataset, xr.Dataset] | None, list[str]]:
  """
  The casts of the files in `paths` whose time is from `start` to `end` (excluded), sorted by time: their values on `profile` and
  their samples on `obs`. Of casts with the same time, the one of the file that sorts last by path is kept.
  `None` if no file has a cast in the range.
  """
  by_time: dict[np.datetime64, Cast] = {}
  duplicates = 0
  for path in sorted(paths):
    cast = read_cast(path, variables)
    if start <= cast.time < end:
      duplicates += cast.time in by_time
      by_time[cast.time] = cast  # a later path replaces an earlier one

  if not by_time:
    return None, []

  warnings = []
  if duplicates:
    warnings.append(f"from {str(start)[:10]}: {duplicates} casts have the same time as another file's, kept the file that sorts last by path")

  ordered = [by_time[time] for time in sorted(by_time)]
  casts = xr.Dataset(
    {
      PROFILE_TIME: (PROFILE_DIM, np.array([cast.time for cast in ordered], dtype="datetime64[ns]")),
      LATITUDE: (PROFILE_DIM, np.array([np.nan if cast.latitude is None else cast.latitude for cast in ordered]), {"units": "degrees_north"}),
      LONGITUDE: (PROFILE_DIM, np.array([np.nan if cast.longitude is None else cast.longitude for cast in ordered]), {"units": "degrees_east"}),
      ROW_SIZE: (PROFILE_DIM, np.array([cast.samples.sizes[SAMPLE_DIM] for cast in ordered], dtype="int64"), {"sample_dimension": SAMPLE_DIM}),
    }
  )
  samples = xr.concat([cast.samples for cast in ordered], dim=SAMPLE_DIM, data_vars="all") if len(ordered) > 1 else ordered[0].samples
  time_name = time_variable(variables).name
  for name in samples.data_vars:
    if name != time_name:
      samples[name] = samples[name].astype("float64")
  # the group's attributes, for CF readers. Each write sets the group's attributes to its dataset's, so both have them
  casts.attrs = samples.attrs = GROUP_ATTRS
  return (casts, samples), warnings


def cast_times(session: Session) -> tuple[np.ndarray, np.ndarray]:
  """The store's cast times and the number of samples of each cast."""
  store = xr.open_zarr(session.store, consolidated=False, chunks=None)
  return store[PROFILE_TIME].values, store[ROW_SIZE].values


def expected_arrays(variables: Sequence[VariableCommon]) -> set[str]:
  """The arrays a profile store has for these variables: one per variable on `obs`, and the casts' own on `profile`."""
  return {variable.name for variable in variables} | set(CAST_ARRAYS)


def _sample_encoding(samples: xr.Dataset, time_name: str) -> dict:
  """Exact times, and chunks of about `CHUNK_BYTES` along `obs`."""
  encoding: dict = {name: {"chunks": (SAMPLE_CHUNK,)} for name in samples.data_vars}
  encoding[time_name] |= {"units": TIME_UNITS, "dtype": "int64"}
  return encoding


def _cast_encoding(casts: xr.Dataset) -> dict:
  encoding: dict = {name: {"chunks": (CAST_CHUNK,)} for name in casts.data_vars}
  encoding[PROFILE_TIME] |= {"units": TIME_UNITS, "dtype": "int64"}
  return encoding


def _truncate(session: Session, lower: np.datetime64) -> None:
  """Cuts the store before the first cast at or after `lower`: the arrays on `profile` there, and those on `obs` at its first sample."""
  times, sizes = cast_times(session)
  keep = int(np.searchsorted(times, lower, side="left"))
  lengths = {PROFILE_DIM: keep, SAMPLE_DIM: int(sizes[:keep].sum())}
  group = zarr.open_group(session.store, mode="r+")

  for _, array in group.arrays():
    dims = array.metadata.dimension_names
    length = lengths.get(dims[0]) if dims else None
    if length is not None and array.shape[0] != length:
      array.resize((length,))


def _extents(session: Session, rows: int, warnings: list[str]) -> Written:
  """The store's time extents (its first and last cast) after a write. The depth extents come from the file index."""
  written = Written(rows=rows, warnings=warnings)
  if PROFILE_TIME not in array_names(session):
    return written
  times, _ = cast_times(session)
  if len(times):
    written.time_start, written.time_end = utc_datetime(times[0]), utc_datetime(times[-1])
  return written
