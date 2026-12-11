from datetime import UTC, datetime

import numpy as np
import xarray as xr

from app import coverage
from app.depth_periods import DepthPeriod
from app.file_reading import PROFILE_TIME, ROW_SIZE, SAMPLE_DIM
from app.reading import Data, latest_cast_values, latest_values, mask_flagged, split_by_depths

DEPTHS = np.array([0.5, 1.0, 1.5, 2.0])  # the requested depths of the dataset's depth axis


def hours(*values: int) -> np.ndarray:
  return np.array([f"2024-01-01T{value:02}:00" for value in values], dtype="datetime64[ns]")


def data(times: np.ndarray) -> Data:
  """Temperatures on time and depth with the value `10 * hour + column`, and a surface temperature on time only."""
  temperature = np.array([[10 * hour + column for column in range(len(DEPTHS))] for hour in range(len(times))], dtype="float64")
  return Data(times=times, axis=DEPTHS, values={"temperature": temperature, "surface": np.arange(len(times), dtype="float64")})


def at(hour: int) -> datetime:
  return datetime(2024, 1, 1, hour, tzinfo=UTC)


def test_each_period_gets_its_time_steps_and_its_depths():
  periods = [DepthPeriod(at(0), (0.5, 1.0, 2.0)), DepthPeriod(at(2), (0.5, 1.5, 2.0, 3.0))]
  first, second = split_by_depths(data(hours(0, 1, 2, 3)), periods)

  assert first.times.tolist() == hours(0, 1).tolist()
  assert first.axis.tolist() == [0.5, 1.0, 2.0]
  assert first.values["temperature"].tolist() == [[0, 1, 3], [10, 11, 13]]
  assert first.values["surface"].tolist() == [0, 1]

  assert second.times.tolist() == hours(2, 3).tolist()
  assert second.axis.tolist() == [0.5, 1.5, 2.0]  # 3.0 m isn't in the requested depths
  assert second.values["temperature"].tolist() == [[20, 22, 23], [30, 32, 33]]


def test_periods_without_time_steps_have_no_part():
  periods = [DepthPeriod(at(0), (0.5,)), DepthPeriod(at(2), (1.0,)), DepthPeriod(at(5), (0.5,))]
  parts = split_by_depths(data(hours(3, 4)), periods)  # only the second period has time steps
  assert [part.axis.tolist() for part in parts] == [[1.0]]
  assert split_by_depths(data(hours()), periods) == []


def test_time_steps_before_the_first_period_belong_to_it():
  [part] = split_by_depths(data(hours(0, 1)), [DepthPeriod(at(1), (0.5,))])
  assert part.times.tolist() == hours(0, 1).tolist()


def test_without_periods_the_data_is_one_part():
  # e.g. files whose depths weren't recorded yet
  [part] = split_by_depths(data(hours(0, 1)), [])
  assert part.axis.tolist() == DEPTHS.tolist()
  assert split_by_depths(data(hours()), []) == []


def test_periods_with_the_same_requested_depths_are_one_part():
  # the periods differ only at 1.0 m and 1.5 m, which the request leaves out
  requested = Data(times=hours(0, 1, 2, 3), axis=np.array([0.5, 2.0]), values={"surface": np.arange(4.0)})
  periods = [DepthPeriod(at(0), (0.5, 1.0, 2.0)), DepthPeriod(at(2), (0.5, 1.5, 2.0))]
  [part] = split_by_depths(requested, periods)
  assert part.times.tolist() == hours(0, 1, 2, 3).tolist()
  assert part.axis.tolist() == [0.5, 2.0]


def test_only_neighbouring_periods_are_joined():
  periods = [DepthPeriod(at(0), (0.5,)), DepthPeriod(at(1), (1.0,)), DepthPeriod(at(2), (0.5,))]
  parts = split_by_depths(data(hours(0, 1, 2)), periods)
  assert [part.axis.tolist() for part in parts] == [[0.5], [1.0], [0.5]]


def test_mask_flagged_masks_every_flag_value_but_0():
  """A value is bad where its flag isn't 0, whatever the value. A missing flag keeps the value."""
  values = {"temperature": np.array([1.0, 2.0, 3.0, 4.0, 5.0]), "temperature_qual": np.array([0.0, 1.0, 2.0, -1.0, np.nan])}
  data = Data(times=hours(0, 1, 2, 3, 4), axis=None, values=values)
  mask_flagged(data.values, {"temperature": ["temperature_qual"]})
  assert np.array_equal(data.values["temperature"], [1.0, np.nan, np.nan, np.nan, 5.0], equal_nan=True)
  assert np.array_equal(data.values["temperature_qual"], [0.0, 1.0, 2.0, -1.0, np.nan], equal_nan=True)  # the flag stays as it is


def test_mask_flagged_combines_flags_and_ignores_a_flag_of_another_shape():
  temperature = np.arange(8, dtype="float64").reshape(2, 4)
  first, second = np.zeros((2, 4)), np.zeros((2, 4))
  first[0, 1], second[1, 3] = 1, 1
  on_time = np.array([1.0, 1.0])  # on time alone, for values on time and depth: ignored
  data = Data(times=hours(0, 1), axis=DEPTHS, values={"temperature": temperature, "first": first, "second": second, "on_time": on_time})
  mask_flagged(data.values, {"temperature": ["first", "second", "on_time"]})
  assert np.array_equal(data.values["temperature"], [[0, np.nan, 2, 3], [4, 5, 6, np.nan]], equal_nan=True)


NAN = np.nan


def test_latest_is_the_last_valid_value_of_each_variable():
  ds = xr.Dataset(
    {
      "temperature": ("time", [1.0, 2.0, 3.0, NAN]),
      "wind": ("time", [4.0, NAN, NAN, NAN]),
      "empty": ("time", [NAN, NAN, NAN, NAN]),
    },
    coords={"time": hours(0, 1, 2, 3)},
  )
  latest = latest_values(ds, "time", {"temperature": False, "wind": False, "empty": False, "added": False})

  assert latest["temperature"].time == hours(2)[0]
  assert latest["temperature"].values.tolist() == 3.0
  assert latest["temperature"].axis is None
  assert latest["wind"].time == hours(0)[0]
  assert latest["empty"] is None
  assert latest["added"] is None  # not in the store yet


def test_latest_on_an_axis_is_the_last_time_step_with_any_valid_value():
  temperature = [[1.0, 2.0, 3.0], [4.0, NAN, NAN], [NAN, NAN, NAN]]
  ds = xr.Dataset(
    {"temperature": (("time", "depth"), temperature), "surface": ("time", [1.0, 2.0, 3.0])},
    coords={"time": hours(0, 1, 2), "depth": [0.5, 1.0, 1.5]},
  )
  latest = latest_values(ds, "time", {"temperature": True, "surface": False}, "depth")

  assert latest["temperature"].time == hours(1)[0]
  assert np.array_equal(latest["temperature"].values, [4.0, NAN, NAN], equal_nan=True)
  assert latest["temperature"].axis.tolist() == [0.5, 1.0, 1.5]
  assert latest["surface"].time == hours(2)[0]
  assert latest["surface"].axis is None


def test_latest_reads_back_over_several_blocks(monkeypatch):
  monkeypatch.setattr(coverage, "FIRST_READ_ROWS", 2)
  values = np.full(100, NAN)
  values[10] = 7.0
  ds = xr.Dataset({"temperature": ("time", values)}, coords={"time": np.arange(100).astype("datetime64[h]").astype("datetime64[ns]")})
  assert latest_values(ds, "time", {"temperature": False})["temperature"].values.tolist() == 7.0


def test_latest_with_flags_is_the_last_value_not_flagged():
  """A flagged value isn't valid. A flag that is missing, or not in the store, keeps the value. A flag of another shape is ignored."""
  temperature = [[1.0, 2.0, 3.0], [4.0, 5.0, NAN], [6.0, 7.0, 8.0]]
  temperature_qual = [[0.0, 0.0, 0.0], [1.0, NAN, 0.0], [1.0, 1.0, 1.0]]
  ds = xr.Dataset(
    {
      "temperature": (("time", "depth"), temperature),
      "temperature_qual": (("time", "depth"), temperature_qual),
      "on_time": ("time", [1.0, 1.0, 1.0]),
      "surface": ("time", [1.0, 2.0, 3.0]),
    },
    coords={"time": hours(0, 1, 2), "depth": [0.5, 1.0, 1.5]},
  )
  flags = {"temperature": ["temperature_qual", "on_time", "added_qual"], "surface": ["added_qual"]}
  latest = latest_values(ds, "time", {"temperature": True, "surface": False, "temperature_qual": True}, "depth", flags)

  assert latest["temperature"].time == hours(1)[0]
  assert np.array_equal(latest["temperature"].values, [NAN, 5.0, NAN], equal_nan=True)
  assert latest["surface"].values.tolist() == 3.0
  assert latest["temperature_qual"].time == hours(2)[0]  # the flag itself isn't masked


def test_latest_with_flags_reads_back_over_several_blocks(monkeypatch):
  monkeypatch.setattr(coverage, "FIRST_READ_ROWS", 2)
  values, flag = np.arange(100, dtype="float64"), np.ones(100)
  flag[10] = 0
  times = np.arange(100).astype("datetime64[h]").astype("datetime64[ns]")
  ds = xr.Dataset({"temperature": ("time", values), "temperature_qual": ("time", flag)}, coords={"time": times})
  latest = latest_values(ds, "time", {"temperature": False}, flags={"temperature": ["temperature_qual"]})
  assert latest["temperature"].values.tolist() == 10.0


def casts(sizes: list[int], **values: list[float]) -> xr.Dataset:
  """A profile store with casts of `sizes` samples, an hour apart, and the variables `values` on their samples."""
  samples = sum(sizes)
  return xr.Dataset(
    {
      PROFILE_TIME: ("profile", hours(*range(len(sizes)))),
      ROW_SIZE: ("profile", sizes),
      "depth": (SAMPLE_DIM, 0.5 * np.arange(1, samples + 1)),
      **{name: (SAMPLE_DIM, variable) for name, variable in values.items()},
    }
  )


def test_latest_cast_is_the_last_cast_for_every_variable():
  # three casts of 2, 3 and 2 samples. Oxygen has no valid value in the last cast
  ds = casts([2, 3, 2], temperature=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0, NAN], oxygen=[1.0, 2.0, NAN, 4.0, NAN, NAN, NAN])
  latest = latest_cast_values(ds, ["temperature", "oxygen", "added"], "depth")

  assert latest["temperature"].time == hours(2)[0]
  assert np.array_equal(latest["temperature"].values, [6.0, NAN], equal_nan=True)
  assert latest["temperature"].axis.tolist() == [3.0, 3.5]
  assert latest["oxygen"] is None  # it has valid values in earlier casts, but not in the latest
  assert latest["added"] is None  # not in the store yet


def test_an_empty_latest_cast_has_no_values():
  assert latest_cast_values(casts([2, 0], temperature=[1.0, 2.0]), ["temperature"], "depth") == {"temperature": None}


def test_no_casts_no_latest_values():
  assert latest_cast_values(casts([], temperature=[]), ["temperature"], "depth") == {"temperature": None}


def test_latest_cast_with_flags_masks_its_flagged_values():
  ds = casts([2, 2], temperature=[1.0, 2.0, 3.0, 4.0], temperature_qual=[0.0, 0.0, 0.0, 1.0], oxygen=[1.0, 2.0, 3.0, 4.0], oxygen_qual=[0, 0, 1, 1])
  flags = {"temperature": ["temperature_qual"], "oxygen": ["oxygen_qual"]}
  latest = latest_cast_values(ds, ["temperature", "oxygen"], "depth", flags)

  assert np.array_equal(latest["temperature"].values, [3.0, NAN], equal_nan=True)
  assert latest["oxygen"] is None  # every value of the latest cast is flagged: it's still the latest cast
