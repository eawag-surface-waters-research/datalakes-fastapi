"""
Writes the casts of a `profile` dataset into its Icechunk repository as a CF contiguous ragged array
(https://cfconventions.org/Data/cf-conventions/cf-conventions-1.13/cf-conventions.html#_contiguous_ragged_array_representation_of_profiles).

The repository's root group is one xarray dataset with two dimensions:
- `profile`: one value per cast, sorted by the cast's time: `profile_time`, `latitude`, `longitude` and`row_size` (the number of the cast's samples)
- `obs`: the samples of all casts back to back, each cast in its file's order: the time variable, every coordinate and every data  and flag variable. A cast's samples start at the sum of the `row_size` of the casts before it.

There are two ways to write:
- `write_casts`: all casts (`start=None`) or the casts from `start` on: the store is cut before the first cast at or after `start`, and the files' casts from there on are read again and appended. The chunks before stay as they are.
- `rewrite_casts`: the casts between `start` and `end` in place, when the files still have exactly those casts with the same number of samples. Only the chunks of those casts are written.

A file is one cast. Both read the casts in time order and write them in batches of about `WRITE_BATCH_BYTES` to bound memory.
"""

from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path

import numpy as np
import xarray as xr
import zarr
from icechunk import Session
from icechunk.xarray import to_icechunk

from app.datastore import CHUNK_BYTES, TIME_CHUNK_BYTES, TIME_UNITS, WRITE_BATCH_BYTES, SourceFile, Written, _datetime64, array_names
from app.file_reading import CAST_ARRAYS, LATITUDE, LONGITUDE, PROFILE_DIM, PROFILE_TIME, ROW_SIZE, SAMPLE_DIM, Cast, read_cast, time_variable
from app.inspection import utc_datetime
from app.schemas.variables import VariableCommon

SAMPLE_CHUNK = CHUNK_BYTES // 8  # samples per chunk of a variable on `obs`
CAST_CHUNK = TIME_CHUNK_BYTES // 8  # casts per chunk of an array on `profile`, which is read whole whenever the store is opened
GROUP_ATTRS = {"featureType": "profile"}


def write_casts(session: Session, files: Sequence[SourceFile], variables: Sequence[VariableCommon], start: datetime | None = None) -> Written:
  """
  Writes all casts (`start=None`) or the casts from `start` on: the store is cut before the first cast at or after `start`, and
  the casts of the files from there on are appended, in batches of about `WRITE_BATCH_BYTES` to bound memory.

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

  for batch in _batches(relevant_files, variables, lower, None):
    casts, samples, batch_warnings = combine_casts(batch, variables)
    warnings += batch_warnings
    batch.clear()  # the casts and samples are in memory now, so the batch's files can be released

    if is_data_written:
      to_icechunk(samples, session, append_dim=SAMPLE_DIM, mode="a")
      to_icechunk(casts, session, append_dim=PROFILE_DIM, mode="a")
    else:
      time_name = time_variable(variables).key
      to_icechunk(samples, session, mode="w", encoding=_sample_encoding(samples, time_name))
      to_icechunk(casts, session, mode="a", encoding=_cast_encoding(casts))
      is_data_written = True
    rows += casts.sizes[PROFILE_DIM]
    del casts, samples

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
  relevant_files = [file for file in files if lower <= _datetime64(file.time_start) <= upper]

  # a batch at a time, from the store's first cast in the range on. A batch that differs from the store stops the rewrite.
  # What was written before it is replaced when the caller writes everything from `start` on instead
  cast, warnings = first, []
  for batch in _batches(relevant_files, variables, lower, upper + np.timedelta64(1, "ns")):
    casts, samples, batch_warnings = combine_casts(batch, variables)
    warnings += batch_warnings
    batch.clear()
    count = casts.sizes[PROFILE_DIM]
    if (
      not np.array_equal(casts[PROFILE_TIME].values, times[cast : cast + count])
      or not np.array_equal(casts[ROW_SIZE].values, sizes[cast : cast + count])
      or not set(samples.data_vars) <= set(store.data_vars)
    ):
      return None

    offset = int(sizes[:cast].sum())
    to_icechunk(samples, session, region={SAMPLE_DIM: slice(offset, offset + samples.sizes[SAMPLE_DIM])}, mode="r+")
    to_icechunk(casts[[LATITUDE, LONGITUDE]], session, region={PROFILE_DIM: slice(cast, cast + count)}, mode="r+")  # a cast may have moved
    cast += count
    del casts, samples

  if cast != last:
    return None  # the store has casts in the range that the files don't
  return _extents(session, last - first, warnings)


def _batches(
  files: Sequence[SourceFile], variables: Sequence[VariableCommon], start: np.datetime64 | None, end: np.datetime64 | None
) -> Iterator[list[tuple[Path, Cast]]]:
  """
  The casts of the files whose time is from `start` to `end` in batches of about `WRITE_BATCH_BYTES` as float64.
  Files with the same time are in the same batch, so `combine_casts` can keep the last one by path.
  The file index's `time_start` of a file is its cast's time.
  """
  ordered = sorted(files, key=lambda file: (file.time_start, str(file.path)))
  batch: list[tuple[Path, Cast]] = []
  size = 0
  for index, file in enumerate(ordered):
    cast = read_cast(file.path, variables)
    if (start is None or cast.time >= start) and (end is None or cast.time < end):
      batch.append((file.path, cast))
      size += 8 * cast.samples.sizes[SAMPLE_DIM] * len(cast.samples.data_vars)

    is_last_of_its_time = index + 1 == len(ordered) or ordered[index + 1].time_start != file.time_start
    if batch and size >= WRITE_BATCH_BYTES and is_last_of_its_time:
      yield batch
      batch, size = [], 0

  if batch:
    yield batch


def combine_casts(batch: Sequence[tuple[Path, Cast]], variables: Sequence[VariableCommon]) -> tuple[xr.Dataset, xr.Dataset, list[str]]:
  """
  The casts of a batch, sorted by time: their values on `profile`, their samples on `obs` (every variable but the time as float64),
  and warnings. Of casts with the same time, the one of the file that sorts last by path is kept.
  """
  by_time: dict[np.datetime64, Cast] = {}
  duplicates = 0
  for _, cast in sorted(batch, key=lambda item: item[0]):
    duplicates += cast.time in by_time
    by_time[cast.time] = cast  # a later path replaces an earlier one

  ordered = [by_time[time] for time in sorted(by_time)]
  warnings = []
  if duplicates:
    warnings.append(
      f"from {str(ordered[0].time)[:10]}: {duplicates} casts have the same time as another file's, kept the file that sorts last by path"
    )

  casts = xr.Dataset(
    {
      PROFILE_TIME: (PROFILE_DIM, np.array([cast.time for cast in ordered], dtype="datetime64[ns]")),
      LATITUDE: (PROFILE_DIM, np.array([np.nan if cast.latitude is None else cast.latitude for cast in ordered]), {"units": "degrees_north"}),
      LONGITUDE: (PROFILE_DIM, np.array([np.nan if cast.longitude is None else cast.longitude for cast in ordered]), {"units": "degrees_east"}),
      ROW_SIZE: (PROFILE_DIM, np.array([cast.samples.sizes[SAMPLE_DIM] for cast in ordered], dtype="int64"), {"sample_dimension": SAMPLE_DIM}),
    }
  )

  # each variable's samples joined straight into float64, so they aren't copied twice. The time stays datetime64
  time_name = time_variable(variables).key
  samples = xr.Dataset(
    {
      name: (
        SAMPLE_DIM,
        np.concatenate([cast.samples[name].values for cast in ordered], dtype=None if name == time_name else "float64"),
        var.attrs,
      )
      for name, var in ordered[0].samples.data_vars.items()
    }
  )
  # the group's attributes, for CF readers. Each write sets the group's attributes to its dataset's, so both have them
  casts.attrs = samples.attrs = GROUP_ATTRS
  return casts, samples, warnings


def cast_times(session: Session) -> tuple[np.ndarray, np.ndarray]:
  """The store's cast times and the number of samples of each cast."""
  store = xr.open_zarr(session.store, consolidated=False, chunks=None)
  return store[PROFILE_TIME].values, store[ROW_SIZE].values


def expected_arrays(variables: Sequence[VariableCommon]) -> set[str]:
  """The arrays a profile store has for these variables: one per variable on `obs`, and the casts' own on `profile`."""
  return {variable.key for variable in variables} | set(CAST_ARRAYS)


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
