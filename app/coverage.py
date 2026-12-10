"""
When a variable has data: the intervals of a time series' valid values, split at gaps, or a profile's casts with valid values.

A gap is a step between two valid times that is longer than `GAP_FACTOR` times the median of the `NEIGHBOURS` steps before and the
`NEIGHBOURS` steps after it. A few missing values don't split an interval, and neither does a change of sampling rate.
"""

import warnings
from collections.abc import Sequence
from datetime import datetime

import numpy as np
import xarray as xr
from numpy.lib.stride_tricks import sliding_window_view

from app.file_reading import PROFILE_TIME, ROW_SIZE
from app.inspection import utc_datetime

NEIGHBOURS = 10  # steps on each side of a step whose median it's compared with
GAP_FACTOR = 3  # how many times longer than that median a step must be to be a gap
READ_BYTES = 64 * 1024 * 1024  # bytes of a variable read from the store at once
BLOCK = 60_000  # steps whose medians are computed at once to bound memory: each needs 2 * NEIGHBOURS floats


def time_series_coverage(ds: xr.Dataset, time_key: str, keys: Sequence[str]) -> dict[str, list[tuple[datetime, datetime]]]:
  """The intervals of each of the variables `keys` of a time series store, on `(time,)` or `(time, axis)`."""
  times = ds[time_key].values
  return {key: intervals(valid_times(times, ds[key])) for key in keys}


def cast_coverage(ds: xr.Dataset, keys: Sequence[str]) -> dict[str, list[tuple[datetime, datetime]]]:
  """
  The casts of each of the variables `keys` of a profile store, on `obs`, with a valid value in at least one of their samples.
  Each cast is an interval that starts and ends at its time.
  """
  times = ds[PROFILE_TIME].values
  ends = np.cumsum(ds[ROW_SIZE].values.astype("int64"))  # a cast's samples end where the next cast's start
  starts = ends - ds[ROW_SIZE].values.astype("int64")

  coverage = {}
  for key in keys:
    valid_before = np.concatenate(([0], np.cumsum(_valid(ds[key]))))  # valid samples before each sample, and in all of them at the end
    has_valid = valid_before[ends] > valid_before[starts]  # the cast has a valid sample. An empty cast has none
    coverage[key] = [(utc_datetime(time), utc_datetime(time)) for time in times[has_valid]]
  return coverage


def valid_times(times: np.ndarray, values: np.ndarray | xr.DataArray) -> np.ndarray:
  """The times at which `values`, on `(time,)` or `(time, axis)`, has a valid (not NaN) value, at any depth."""
  return times[_valid(values)]


def _valid(values: np.ndarray | xr.DataArray) -> np.ndarray:
  """Whether `values` has a valid value along its first dimension, at any position on the others. Read `READ_BYTES` at a time."""
  row_bytes = 8 * max(1, int(np.prod(values.shape[1:])))
  rows = max(1, READ_BYTES // row_bytes)
  valid = np.empty(values.shape[0], dtype=bool)

  for first in range(0, values.shape[0], rows):
    block = np.isfinite(np.asarray(values[first : first + rows]))
    valid[first : first + rows] = block.reshape(len(block), -1).any(axis=1)

  return valid


def intervals(times: np.ndarray) -> list[tuple[datetime, datetime]]:
  """
  The intervals of sorted, unique valid `times` (`datetime64`), split at gaps.
  A single valid time is an interval that starts and ends at it.
  """
  if len(times) == 0:
    return []

  steps = np.diff(times.astype("datetime64[ns]").astype("int64")).astype("float64")
  gaps = np.flatnonzero(steps > GAP_FACTOR * neighbour_medians(steps))  # step `i` is between `times[i]` and `times[i + 1]`

  starts = times[np.concatenate(([0], gaps + 1))]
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
