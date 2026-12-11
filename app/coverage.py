"""
When a variable has data: the intervals of a time series' valid values, split at gaps, or a profile's casts with valid values.

A gap is a step between two valid times that is longer than `GAP_FACTOR` times the median of the `NEIGHBOURS` steps before and the
`NEIGHBOURS` steps after it. A few missing values don't split an interval, and neither does a change of sampling rate.

After a write that changed the data from a time on, the coverage before that time is kept and only the rest is computed again:
"""

import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import xarray as xr
from numpy.lib.stride_tricks import sliding_window_view

from app.datastore import _datetime64
from app.file_reading import PROFILE_TIME, ROW_SIZE
from app.inspection import utc_datetime

NEIGHBOURS = 10  # steps on each side of a step whose median it's compared with
GAP_FACTOR = 3  # how many times longer than that median a step must be to be a gap
READ_BYTES = 64 * 1024 * 1024  # bytes of a variable read from the store at once
BLOCK = 60_000  # steps whose medians are computed at once to bound memory: each needs 2 * NEIGHBOURS floats
FIRST_READ_ROWS = 1024  # rows read at first when looking back for the valid times before a change. Doubled until enough are found

type Interval = tuple[datetime, datetime]


@dataclass
class Recomputed:
  """A variable's coverage computed again: `intervals` replace its stored intervals that end at or after `since`, or all of them without `since`."""

  intervals: list[Interval]
  since: datetime | None = None

  def applied_to(self, stored: list[Interval]) -> list[Interval]:
    """The variable's whole coverage, once its `stored` intervals are replaced."""
    kept = [] if self.since is None else [interval for interval in stored if interval[1] < self.since]
    return kept + self.intervals


def time_series_coverage(
  ds: xr.Dataset,
  time_key: str,
  keys: Sequence[str],
  stored: dict[str, list[Interval]] | None = None,
  changed_from: datetime | None = None,
  flags: dict[str, list[str]] | None = None,
) -> dict[str, Recomputed]:
  """
  The intervals of each of the variables `keys` of a time series store, on `(time,)` or `(time, axis)`.
  With the `stored` intervals of each variable, from before a write that changed the data from `changed_from` on, only the intervals
  from there on are computed again.
  With `flags` (variable -> the names of its flag variables), the values flagged as bad aren't valid.
  """
  times = ds[time_key].values
  key_flags = {key: flags_in_store(ds, key, (flags or {}).get(key, [])) for key in keys}
  if stored is None or changed_from is None:
    return {key: Recomputed(intervals(valid_times(times, ds[key], key_flags[key]))) for key in keys}
  return {key: _updated_intervals(times, ds[key], stored.get(key, []), changed_from, key_flags[key]) for key in keys}


def cast_coverage(
  ds: xr.Dataset, keys: Sequence[str], changed_from: datetime | None = None, flags: dict[str, list[str]] | None = None
) -> dict[str, Recomputed]:
  """
  The casts of each of the variables `keys` of a profile store, on `obs`, with a valid value in at least one of their samples.
  Each cast is an interval that starts and ends at its time.
  After a write that changed the casts from `changed_from` on, only those casts are checked again: a cast's coverage depends only on
  its own samples.
  With `flags` (variable -> the names of its flag variables), the values flagged as bad aren't valid.
  """
  times = ds[PROFILE_TIME].values
  sizes = ds[ROW_SIZE].values.astype("int64")
  first = 0 if changed_from is None else int(np.searchsorted(times, _datetime64(changed_from)))
  ends = np.cumsum(sizes)  # a cast's samples end where the next cast's start
  starts = ends - sizes
  offset = int(starts[first]) if first < len(times) else int(ends[-1]) if len(ends) else 0  # the first sample read

  coverage = {}
  for key in keys:
    key_flags = flags_in_store(ds, key, (flags or {}).get(key, []))
    valid = _valid(ds[key][offset:], [flag[offset:] for flag in key_flags])
    valid_before = np.concatenate(([0], np.cumsum(valid)))  # valid samples before each sample read, and in all of them at the end
    has_valid = valid_before[ends[first:] - offset] > valid_before[starts[first:] - offset]  # the cast has a valid sample. An empty cast has none
    coverage[key] = Recomputed([(utc_datetime(time), utc_datetime(time)) for time in times[first:][has_valid]], changed_from)
  return coverage


def _updated_intervals(
  times: np.ndarray, values: xr.DataArray, stored: list[Interval], changed_from: datetime, flags: Sequence[xr.DataArray] = ()
) -> Recomputed:
  """
  The intervals of a variable after a write that changed its data from `changed_from` on, given its `stored` intervals before it.
  All are computed again if the variable has too few valid times before the change, or if the stored intervals don't hold the time
  they're joined at (they're missing or stale).
  """
  changed = int(np.searchsorted(times, _datetime64(changed_from)))
  before = valid_rows_before(values, changed, 2 * NEIGHBOURS + 1, flags)
  if len(before) < 2 * NEIGHBOURS + 1:
    return Recomputed(intervals(valid_times(times, values, flags)))  # close to the start of the data: computing everything costs little

  rows = np.concatenate((before, changed + np.flatnonzero(_valid(values[changed:], [flag[changed:] for flag in flags]))))
  join = NEIGHBOURS  # the valid time from which gap decisions can change, with `NEIGHBOURS` valid times before it for their medians
  join_time = utc_datetime(times[rows[join]])
  holding = [interval for interval in stored if interval[0] <= join_time <= interval[1]]
  if not holding:
    return Recomputed(intervals(valid_times(times, values, flags)))

  recomputed = intervals(times[rows], first=join)
  recomputed[0] = (holding[0][0], recomputed[0][1])  # the interval that holds the join starts where the stored one does
  return Recomputed(recomputed, since=join_time)  # replaces the interval that holds the join and those after it


def valid_rows_before(values: xr.DataArray, row: int, count: int, flags: Sequence[xr.DataArray] = ()) -> np.ndarray:
  """
  The rows of the last `count` valid values before `row`, or all of them if there are fewer. Read backwards, more rows each time.
  With `flags`, the values they flag as bad aren't valid.
  """
  found: list[np.ndarray] = []
  total, end, rows = 0, row, FIRST_READ_ROWS
  max_rows = max(FIRST_READ_ROWS, READ_BYTES // (8 * max(1, int(np.prod(values.shape[1:])))))

  while end > 0 and total < count:
    start = max(0, end - rows)
    valid_rows = start + np.flatnonzero(_valid(values[start:end], [flag[start:end] for flag in flags]))
    found.insert(0, valid_rows)
    total += len(valid_rows)
    end, rows = start, min(rows * 2, max_rows)
  return np.concatenate(found)[-count:] if found else np.array([], dtype="int64")


def valid_times(times: np.ndarray, values: np.ndarray | xr.DataArray, flags: Sequence[np.ndarray | xr.DataArray] = ()) -> np.ndarray:
  """
  The times at which `values`, on `(time,)` or `(time, axis)`, has a valid (not NaN) value, at any depth.
  With `flags`, the values they flag as bad aren't valid.
  """
  return times[_valid(values, flags)]


def _valid(values: np.ndarray | xr.DataArray, flags: Sequence[np.ndarray | xr.DataArray] = ()) -> np.ndarray:
  """
  Whether `values` has a valid value along its first dimension, at any position on the others. Read `READ_BYTES` at a time.
  With `flags`, the values they flag as bad aren't valid.
  """
  row_bytes = 8 * max(1, int(np.prod(values.shape[1:])))
  rows = max(1, READ_BYTES // row_bytes)
  valid = np.empty(values.shape[0], dtype=bool)

  for first in range(0, values.shape[0], rows):
    block = np.asarray(values[first : first + rows])
    block = np.isfinite(block) & ~flagged(block, [np.asarray(flag[first : first + rows]) for flag in flags])
    valid[first : first + rows] = block.reshape(len(block), -1).any(axis=1)

  return valid


def flags_in_store(ds: xr.Dataset, name: str, flag_names: Sequence[str]) -> list[xr.DataArray]:
  """
  The flags `flag_names` of the variable `name` that can mask it: those in the store, with its dimensions.
  A flag added since the data was last written is missing, and a missing flag keeps the values.
  """
  return [ds[flag_name] for flag_name in flag_names if flag_name in ds and ds[flag_name].shape == ds[name].shape]


def flagged(values: np.ndarray, flags: Sequence[np.ndarray]) -> np.ndarray:
  """
  Where `values` is flagged as bad: where any of its flags isn't 0. A missing flag (NaN) keeps the value.
  A flag with other dimensions than the values is ignored.
  """
  bad = np.zeros(values.shape, dtype=bool)
  for flag in flags:
    if flag.shape == values.shape:
      bad |= ~np.isnan(flag) & (flag != 0)
  return bad


def intervals(times: np.ndarray, first: int = 0) -> list[Interval]:
  """
  The intervals of sorted, unique valid `times` (`datetime64`), split at gaps.
  A single valid time is an interval that starts and ends at it.
  With `first`, the intervals start at `times[first]`: the times before it only serve for the medians of the steps after it.
  """
  if len(times) == 0:
    return []

  steps = np.diff(times.astype("datetime64[ns]").astype("int64")).astype("float64")
  gaps = np.flatnonzero(steps > GAP_FACTOR * neighbour_medians(steps))  # step `i` is between `times[i]` and `times[i + 1]`
  gaps = gaps[gaps >= first]

  starts = times[np.concatenate(([first], gaps + 1))]
  ends = times[np.concatenate((gaps, [len(times) - 1]))]
  return [(utc_datetime(start), utc_datetime(end)) for start, end in zip(starts, ends, strict=True)]


def neighbour_medians(steps: np.ndarray) -> np.ndarray:
  """For each step, the median of the `NEIGHBOURS` steps before and after it, without the step itself. NaN if it has none."""
  padding = np.full(NEIGHBOURS, np.nan)
  padded = np.concatenate((padding, steps, padding))
  medians = np.empty(len(steps))

  for first in range(0, len(steps), BLOCK):
    last = min(first + BLOCK, len(steps))

    # the window of step `i` is `padded[i : i + 2 * NEIGHBOURS + 1]`, with the step itself in the middle
    windows = sliding_window_view(padded[first : last + 2 * NEIGHBOURS], 2 * NEIGHBOURS + 1)
    neighbours = np.delete(windows, NEIGHBOURS, axis=1)

    with warnings.catch_warnings():
      # a step without neighbours (the only step) has a median of NaN, which is never a gap
      warnings.filterwarnings("ignore", "All-NaN slice encountered", RuntimeWarning)
      medians[first:last] = np.nanmedian(neighbours, axis=1)
  return medians
