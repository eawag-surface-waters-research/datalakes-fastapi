from datetime import UTC, datetime, timedelta

from app.depth_periods import DepthPeriod, FileDepths, depth_periods

A = (0.5, 1.0, 2.0)
B = (0.5, 1.5, 2.0, 3.0)


def day(number: int) -> datetime:
  return datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=number - 1)


def file(path: str, first: int, last: int, depths: tuple[float, ...]) -> FileDepths:
  """A file from the start of day `first` to the end of day `last`."""
  return FileDepths(path=path, time_start=day(first), time_end=day(last + 1) - timedelta(minutes=10), depths=depths)


def after(last: int) -> datetime:
  """Just after the last time step of a file that ends on day `last`."""
  return day(last + 1) - timedelta(minutes=10) + timedelta(microseconds=1)


def test_no_files():
  assert depth_periods([]) == []


def test_files_with_the_same_depths_make_one_period():
  files = [file("a.nc", 1, 31, A), file("b.nc", 32, 60, A), file("c.nc", 61, 91, A)]
  assert depth_periods(files) == [DepthPeriod(day(1), A)]


def test_other_depths_start_a_period_at_their_first_file():
  files = [file("a.nc", 1, 31, A), file("b.nc", 32, 60, B)]
  assert depth_periods(files) == [DepthPeriod(day(1), A), DepthPeriod(day(32), B)]


def test_depths_that_come_back_make_a_new_period():
  files = [file("a.nc", 1, 31, A), file("b.nc", 32, 60, B), file("c.nc", 61, 91, A)]
  assert depth_periods(files) == [DepthPeriod(day(1), A), DepthPeriod(day(32), B), DepthPeriod(day(61), A)]


def test_the_order_of_the_files_doesnt_matter():
  files = [file("c.nc", 61, 91, A), file("a.nc", 1, 31, A), file("b.nc", 32, 60, B)]
  assert depth_periods(files) == [DepthPeriod(day(1), A), DepthPeriod(day(32), B), DepthPeriod(day(61), A)]


def test_a_gap_doesnt_start_a_period():
  assert depth_periods([file("a.nc", 1, 10, A), file("b.nc", 20, 30, A)]) == [DepthPeriod(day(1), A)]
  # with other depths, the period starts at the next file, not at the end of the gap's first file
  assert depth_periods([file("a.nc", 1, 10, A), file("b.nc", 20, 30, B)]) == [DepthPeriod(day(1), A), DepthPeriod(day(20), B)]


def test_the_later_file_wins_where_files_overlap():
  files = [file("a.nc", 1, 31, A), file("b.nc", 20, 60, B)]
  assert depth_periods(files) == [DepthPeriod(day(1), A), DepthPeriod(day(20), B)]


def test_a_short_file_inside_a_long_one_makes_three_periods():
  files = [file("a.nc", 1, 90, A), file("b.nc", 32, 60, B)]
  assert depth_periods(files) == [DepthPeriod(day(1), A), DepthPeriod(day(32), B), DepthPeriod(after(60), A)]


def test_overlapping_files_with_the_same_depths_make_one_period():
  files = [file("a.nc", 1, 31, A), file("b.nc", 20, 60, A)]
  assert depth_periods(files) == [DepthPeriod(day(1), A)]


def test_files_that_start_together_are_decided_by_their_path():
  files = [file("b.nc", 1, 31, B), file("a.nc", 1, 31, A)]
  assert depth_periods(files) == [DepthPeriod(day(1), B)]


def test_a_file_ending_inside_another_hands_back_to_the_one_still_running():
  # c.nc starts last and wins, then b.nc (started after a.nc) takes over again until it ends, then a.nc
  files = [file("a.nc", 1, 90, A), file("b.nc", 10, 50, B), file("c.nc", 20, 30, A)]
  assert depth_periods(files) == [
    DepthPeriod(day(1), A),
    DepthPeriod(day(10), B),
    DepthPeriod(day(20), A),
    DepthPeriod(after(30), B),
    DepthPeriod(after(50), A),
  ]
