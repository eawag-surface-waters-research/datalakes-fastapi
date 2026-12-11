from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import xarray as xr

from app import coverage
from app.coverage import BLOCK, Recomputed, cast_coverage, intervals, neighbour_medians, time_series_coverage, valid_times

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
    "temperature": Recomputed([(at(times[0]), at(times[39])), (at(times[60]), at(times[99]))]),
    "oxygen": Recomputed([(at(times[0]), at(times[99]))]),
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
  assert cast_coverage(ds, ["temperature"]) == {"temperature": Recomputed([(at(times[0]), at(times[0])), (at(times[2]), at(times[2]))])}


def test_with_flags_flagged_values_arent_valid():
  """A flagged value isn't valid. A missing flag keeps the value, a flag of another shape or not in the store is ignored."""
  times = every(10, 100)
  temperature = np.full((100, 2), 5.0)
  qual = np.zeros((100, 2))
  qual[40:60] = 1  # flagged at every depth: a gap
  qual[70:80, 0] = 1  # flagged at one depth: still valid at the other
  qual[85:87] = np.nan  # missing flags
  ds = xr.Dataset(
    {"temperature": (("time", "depth"), temperature), "temperature_qual": (("time", "depth"), qual), "on_time": ("time", np.ones(100))},
    coords={"time": times, "depth": [1.0, 2.0]},
  )
  flags = {"temperature": ["temperature_qual", "on_time", "added_qual"]}
  assert time_series_coverage(ds, "time", ["temperature"], flags=flags) == {
    "temperature": Recomputed([(at(times[0]), at(times[39])), (at(times[60]), at(times[99]))])
  }


def test_cast_coverage_with_flags_leaves_out_casts_with_only_flagged_values():
  times = every(60 * 24, 3)
  ds = xr.Dataset(
    {
      "profile_time": ("profile", times),
      "row_size": ("profile", [2, 2, 1]),
      "temperature": ("obs", [5.0, 5.0, 6.0, 6.0, 7.0]),
      "temperature_qual": ("obs", [0.0, 1.0, 1.0, 1.0, np.nan]),
    }
  )
  expected = Recomputed([(at(times[0]), at(times[0])), (at(times[2]), at(times[2]))])
  assert cast_coverage(ds, ["temperature"], flags={"temperature": ["temperature_qual"]}) == {"temperature": expected}
  # after a write from the second cast on, only the casts from there on are checked
  updated = cast_coverage(ds, ["temperature"], at(times[1]), flags={"temperature": ["temperature_qual"]})
  assert updated == {"temperature": Recomputed([(at(times[2]), at(times[2]))], since=at(times[1]))}


# after a write that changed the data from a time on, only the coverage from there on is computed again


def chain(times: np.ndarray, values: np.ndarray) -> xr.Dataset:
  return xr.Dataset({"temperature": (("time", "depth"), values)}, coords={"time": times, "depth": [1.0, 2.0]})


def irregular_chain() -> tuple[np.ndarray, np.ndarray]:
  """400 time steps every 10 minutes, then every minute, with missing values, a long gap and depths without values."""
  times = np.concatenate((every(10, 200), every(1, 200, START + np.timedelta64(3000, "m"))))
  values = np.full((400, 2), 5.0)
  values[50:53] = np.nan  # a few missing values
  values[100:160] = np.nan  # a long gap
  values[170:180, 0] = np.nan  # one depth missing
  values[300:400:7] = np.nan
  return times, values


def changed_data(times: np.ndarray, values: np.ndarray, row: int, change: str) -> tuple[np.ndarray, np.ndarray]:
  """The data after a write from `row` on: the rows before stay as they are."""
  times, values = times.copy(), values.copy()
  if change == "append":
    more = every(1, 50, times[-1] + np.timedelta64(1, "m"))
    return np.concatenate((times, more)), np.concatenate((values, np.full((50, 2), 6.0)))
  if change == "remove":
    return times[:row], values[:row]
  if change == "blank":
    values[row:] = np.nan
    return times, values
  if change == "fill":
    values[row:] = 7.0
    return times, values
  raise ValueError(change)


@pytest.mark.parametrize("change", ["append", "remove", "blank", "fill"])
def test_updated_intervals_are_those_computed_from_scratch(monkeypatch, change):
  monkeypatch.setattr(coverage, "FIRST_READ_ROWS", 4)  # look back in several reads
  old_times, old_values = irregular_chain()
  stored = time_series_coverage(chain(old_times, old_values), "time", ["temperature"])["temperature"].intervals

  for row in range(1, 400, 3) if change != "append" else [400]:
    times, values = changed_data(old_times, old_values, row, change)
    changed_from = at(old_times[row]) if row < 400 else at(times[400])
    updated = time_series_coverage(chain(times, values), "time", ["temperature"], {"temperature": stored}, changed_from)["temperature"]
    assert updated.applied_to(stored) == time_series_coverage(chain(times, values), "time", ["temperature"])["temperature"].intervals, (change, row)


@pytest.mark.parametrize("change", ["append", "remove", "blank", "fill"])
def test_updated_masked_intervals_are_those_computed_from_scratch(monkeypatch, change):
  monkeypatch.setattr(coverage, "FIRST_READ_ROWS", 4)
  old_times, old_values = irregular_chain()
  flags = {"temperature": ["temperature_qual"]}

  def flagged_chain(times: np.ndarray, values: np.ndarray) -> xr.Dataset:
    qual = np.zeros(values.shape)
    qual[200:260] = 1  # a long flagged gap
    qual[20:300:5, 1] = 1
    return chain(times, values).assign(temperature_qual=(("time", "depth"), qual))

  stored = time_series_coverage(flagged_chain(old_times, old_values), "time", ["temperature"], flags=flags)["temperature"].intervals
  for row in range(1, 400, 7) if change != "append" else [400]:
    times, values = changed_data(old_times, old_values, row, change)
    changed_from = at(old_times[row]) if row < 400 else at(times[400])
    ds = flagged_chain(times, values)
    updated = time_series_coverage(ds, "time", ["temperature"], {"temperature": stored}, changed_from, flags)["temperature"]
    assert updated.applied_to(stored) == time_series_coverage(ds, "time", ["temperature"], flags=flags)["temperature"].intervals, (change, row)


def test_a_late_change_replaces_only_the_last_intervals():
  old_times, old_values = irregular_chain()
  stored = time_series_coverage(chain(old_times, old_values), "time", ["temperature"])["temperature"].intervals
  times, values = changed_data(old_times, old_values, 390, "fill")
  updated = time_series_coverage(chain(times, values), "time", ["temperature"], {"temperature": stored}, at(times[390]))["temperature"]
  assert updated.since == at(times[378])  # the 11th valid time before the change: row 384 has no value
  assert updated.intervals == [stored[-1]]  # the last interval stays as it was, the ones before aren't touched


def test_stale_stored_intervals_are_computed_again():
  times, values = irregular_chain()
  ds = chain(times, values)
  expected = time_series_coverage(ds, "time", ["temperature"])
  assert time_series_coverage(ds, "time", ["temperature"], {"temperature": []}, at(times[350])) == expected  # since is None: replaces all
  assert time_series_coverage(ds, "time", ["temperature"], {}, at(times[350])) == expected


def casts(times: np.ndarray, sizes: list[int], values: list[float]) -> xr.Dataset:
  return xr.Dataset({"profile_time": ("profile", times), "row_size": ("profile", sizes), "temperature": ("obs", values)})


@pytest.mark.parametrize("first", range(5))
def test_updated_casts_are_those_computed_from_scratch(first):
  times = every(60 * 24, 5)
  sizes = [2, 0, 3, 1, 2]
  old = casts(times, sizes, [5.0, np.nan, np.nan, np.nan, 6.0, np.nan, 7.0, 7.0])
  stored = cast_coverage(old, ["temperature"])["temperature"].intervals
  # the casts from `first` on were written again, with other values: every sample valid
  values = old["temperature"].values.copy()
  values[sum(sizes[:first]) :] = 1.0
  new = casts(times, sizes, values.tolist())
  updated = cast_coverage(new, ["temperature"], at(times[first]))["temperature"]
  assert updated.since == at(times[first])
  assert updated.applied_to(stored) == cast_coverage(new, ["temperature"])["temperature"].intervals


def test_appended_casts_are_added_to_the_stored_ones():
  times = every(60 * 24, 3)
  new = casts(times, [1, 1, 1], [5.0, np.nan, 6.0])
  # only the appended cast is checked
  assert cast_coverage(new, ["temperature"], at(times[2])) == {"temperature": Recomputed([(at(times[2]), at(times[2]))], since=at(times[2]))}
