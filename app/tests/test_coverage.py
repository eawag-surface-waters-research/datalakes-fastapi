from datetime import UTC, datetime, timedelta

import numpy as np
import xarray as xr

from app import coverage
from app.coverage import BLOCK, cast_coverage, intervals, neighbour_medians, time_series_coverage, valid_times

START = np.datetime64("2024-01-01T00:00", "ns")


def every(minutes: float, count: int, start: np.datetime64 = START) -> np.ndarray:
  """`count` times `minutes` apart from `start`."""
  return start + (np.arange(count) * minutes * 60e9).astype("timedelta64[ns]")


def at(time: np.datetime64) -> datetime:
  return time.astype("datetime64[us]").item().replace(tzinfo=UTC)


def test_no_times_no_intervals():
  assert intervals(np.array([], dtype="datetime64[ns]")) == []


def test_a_single_time_is_an_interval():
  assert intervals(every(10, 1)) == [(at(START), at(START))]


def test_regular_data_is_one_interval():
  times = every(10, 1000)
  assert intervals(times) == [(at(times[0]), at(times[-1]))]


def test_a_few_missing_values_dont_split_an_interval():
  times = np.delete(every(10, 1000), [500, 501])  # a 30-minute step: 3 times the median, not more
  assert intervals(times) == [(at(times[0]), at(times[-1]))]


def test_a_long_gap_splits_an_interval():
  times = np.delete(every(10, 1000), range(500, 600))
  assert intervals(times) == [(at(times[0]), at(times[499])), (at(times[500]), at(times[-1]))]


def test_a_step_just_over_three_times_the_median_is_a_gap():
  times = every(10, 100)
  times[50:] += np.timedelta64(21, "m")  # a 31-minute step
  assert intervals(times) == [(at(times[0]), at(times[49])), (at(times[50]), at(times[-1]))]


def test_a_change_of_sampling_rate_doesnt_split_an_interval():
  slow_then_fast = np.concatenate((every(10, 500), every(1, 500, START + np.timedelta64(5000, "m"))))
  fast_then_slow = np.concatenate((every(1, 500), every(10, 500, START + np.timedelta64(500, "m"))))
  assert intervals(slow_then_fast) == [(at(slow_then_fast[0]), at(slow_then_fast[-1]))]
  assert intervals(fast_then_slow) == [(at(fast_then_slow[0]), at(fast_then_slow[-1]))]


def test_sparse_data_has_gaps():
  months = np.array([f"2020-{month:02}-15" for month in range(1, 13)] + [f"2021-{month:02}-15" for month in range(7, 13)], dtype="datetime64[ns]")
  assert intervals(months) == [(at(months[0]), at(months[11])), (at(months[12]), at(months[-1]))]


def test_a_gap_near_the_ends_of_the_data():
  times = np.concatenate((every(10, 3), every(10, 100, START + np.timedelta64(1, "D"))))
  assert intervals(times) == [(at(times[0]), at(times[2])), (at(times[3]), at(times[-1]))]


def test_two_times_are_one_interval():
  times = every(60 * 24 * 365, 2)  # one step, without neighbours to compare it with
  assert intervals(times) == [(at(times[0]), at(times[1]))]


def test_medians_are_the_same_across_blocks():
  rng = np.random.default_rng(0)
  steps = rng.uniform(1, 100, BLOCK + 50)
  expected = [np.median(np.concatenate((steps[max(i - 10, 0) : i], steps[i + 1 : i + 11]))) for i in (0, 5, BLOCK - 3, BLOCK, BLOCK + 7, BLOCK + 49)]
  assert neighbour_medians(steps)[[0, 5, BLOCK - 3, BLOCK, BLOCK + 7, BLOCK + 49]].tolist() == expected


def test_valid_times_of_a_time_series():
  times = every(10, 4)
  assert valid_times(times, np.array([1.0, np.nan, 3.0, np.nan])).tolist() == times[[0, 2]].tolist()


def test_a_time_is_valid_with_a_value_at_any_depth():
  times = every(10, 3)
  values = np.array([[np.nan, 1.0], [np.nan, np.nan], [2.0, np.nan]])
  assert valid_times(times, values).tolist() == times[[0, 2]].tolist()


def test_intervals_are_utc():
  assert intervals(every(10, 1))[0][0] == datetime(2024, 1, 1, tzinfo=UTC)
  assert intervals(every(10, 2))[0][1] - intervals(every(10, 2))[0][0] == timedelta(minutes=10)


def test_valid_times_are_read_in_blocks(monkeypatch):
  monkeypatch.setattr(coverage, "READ_BYTES", 16)  # one row of two depths at a time
  times = every(10, 5)
  values = np.array([[np.nan, 1.0], [np.nan, np.nan], [2.0, np.nan], [np.nan, np.nan], [3.0, 3.0]])
  assert valid_times(times, xr.DataArray(values)).tolist() == times[[0, 2, 4]].tolist()


def test_time_series_coverage_has_the_intervals_of_each_variable():
  times = every(10, 100)
  temperature = np.full((100, 2), 5.0)
  temperature[40:60] = np.nan  # missing at every depth
  oxygen = np.full(100, 8.0)
  ds = xr.Dataset({"temperature": (("time", "depth"), temperature), "oxygen": ("time", oxygen)}, coords={"time": times, "depth": [1.0, 2.0]})

  assert time_series_coverage(ds, "time", ["temperature", "oxygen"]) == {
    "temperature": [(at(times[0]), at(times[39])), (at(times[60]), at(times[99]))],
    "oxygen": [(at(times[0]), at(times[99]))],
  }


def test_cast_coverage_has_the_casts_with_a_valid_value():
  times = every(60 * 24, 4)
  # four casts of 2, 0, 3 and 1 samples: the second is empty and the fourth has no valid value
  ds = xr.Dataset(
    {
      "profile_time": ("profile", times),
      "row_size": ("profile", [2, 0, 3, 1]),
      "temperature": ("obs", [5.0, np.nan, np.nan, np.nan, 6.0, np.nan]),
    }
  )
  assert cast_coverage(ds, ["temperature"]) == {"temperature": [(at(times[0]), at(times[0])), (at(times[2]), at(times[2]))]}
