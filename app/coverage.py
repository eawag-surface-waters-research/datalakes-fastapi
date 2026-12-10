"""
When a variable has data: the intervals of a time series' valid values, split at gaps.

A gap is a step between two valid times that is longer than `GAP_FACTOR` times the median of the `NEIGHBOURS` steps before and the
`NEIGHBOURS` steps after it. A few missing values don't split an interval, and neither does a change of sampling rate.
"""

import warnings
from datetime import datetime

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from app.inspection import utc_datetime

NEIGHBOURS = 10  # steps on each side of a step whose median it's compared with
GAP_FACTOR = 3  # how many times longer than that median a step must be to be a gap
BLOCK = 60_000  # steps whose medians are computed at once to bound memory: each needs 2 * NEIGHBOURS floats


def valid_times(times: np.ndarray, values: np.ndarray) -> np.ndarray:
  """The times at which `values`, on `(time,)` or `(time, depth)`, has a valid (not NaN) value, at any depth."""
  valid = np.isfinite(values)
  if valid.ndim > 1:
    valid = valid.any(axis=tuple(range(1, valid.ndim)))
  return times[valid]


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
