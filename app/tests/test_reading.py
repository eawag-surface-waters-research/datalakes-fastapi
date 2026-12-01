from datetime import UTC, datetime

import numpy as np

from app.depth_periods import DepthPeriod
from app.reading import Data, split_by_depths

DEPTHS = np.array([0.5, 1.0, 1.5, 2.0])  # the requested depths of the dataset's depth axis


def hours(*values: int) -> np.ndarray:
  return np.array([f"2024-01-01T{value:02}:00" for value in values], dtype="datetime64[ns]")


def data(times: np.ndarray) -> Data:
  """Temperatures on time and depth with the value `10 * hour + column`, and a surface temperature on time only."""
  temperature = np.array([[10 * hour + column for column in range(len(DEPTHS))] for hour in range(len(times))], dtype="float64")
  return Data(times=times, depths=DEPTHS, values={"temperature": temperature, "surface": np.arange(len(times), dtype="float64")})


def at(hour: int) -> datetime:
  return datetime(2024, 1, 1, hour, tzinfo=UTC)


def test_each_period_gets_its_time_steps_and_its_depths():
  periods = [DepthPeriod(at(0), (0.5, 1.0, 2.0)), DepthPeriod(at(2), (0.5, 1.5, 2.0, 3.0))]
  first, second = split_by_depths(data(hours(0, 1, 2, 3)), periods)

  assert first.times.tolist() == hours(0, 1).tolist()
  assert first.depths.tolist() == [0.5, 1.0, 2.0]
  assert first.values["temperature"].tolist() == [[0, 1, 3], [10, 11, 13]]
  assert first.values["surface"].tolist() == [0, 1]

  assert second.times.tolist() == hours(2, 3).tolist()
  assert second.depths.tolist() == [0.5, 1.5, 2.0]  # 3.0 m isn't in the requested depths
  assert second.values["temperature"].tolist() == [[20, 22, 23], [30, 32, 33]]


def test_periods_without_time_steps_have_no_part():
  periods = [DepthPeriod(at(0), (0.5,)), DepthPeriod(at(2), (1.0,)), DepthPeriod(at(5), (0.5,))]
  parts = split_by_depths(data(hours(3, 4)), periods)  # only the second period has time steps
  assert [part.depths.tolist() for part in parts] == [[1.0]]
  assert split_by_depths(data(hours()), periods) == []


def test_time_steps_before_the_first_period_belong_to_it():
  [part] = split_by_depths(data(hours(0, 1)), [DepthPeriod(at(1), (0.5,))])
  assert part.times.tolist() == hours(0, 1).tolist()


def test_without_periods_the_data_is_one_part():
  # e.g. files whose depths weren't recorded yet
  [part] = split_by_depths(data(hours(0, 1)), [])
  assert part.depths.tolist() == DEPTHS.tolist()
  assert split_by_depths(data(hours()), []) == []


def test_periods_with_the_same_requested_depths_are_one_part():
  # the periods differ only at 1.0 m and 1.5 m, which the request leaves out
  requested = Data(times=hours(0, 1, 2, 3), depths=np.array([0.5, 2.0]), values={"surface": np.arange(4.0)})
  periods = [DepthPeriod(at(0), (0.5, 1.0, 2.0)), DepthPeriod(at(2), (0.5, 1.5, 2.0))]
  [part] = split_by_depths(requested, periods)
  assert part.times.tolist() == hours(0, 1, 2, 3).tolist()
  assert part.depths.tolist() == [0.5, 2.0]


def test_only_neighbouring_periods_are_joined():
  periods = [DepthPeriod(at(0), (0.5,)), DepthPeriod(at(1), (1.0,)), DepthPeriod(at(2), (0.5,))]
  parts = split_by_depths(data(hours(0, 1, 2)), periods)
  assert [part.depths.tolist() for part in parts] == [[0.5], [1.0], [0.5]]
