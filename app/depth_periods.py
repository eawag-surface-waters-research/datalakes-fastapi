import heapq
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class FileDepths:
  """A file of the index with the time range it covers and its depths."""

  path: str
  time_start: datetime
  time_end: datetime
  depths: tuple[float, ...]


@dataclass(frozen=True)
class DepthPeriod:
  """A period of constant depths. It ends where the next one starts and the last one has no end."""

  start: datetime
  depths: tuple[float, ...]


def depth_periods(files: Sequence[FileDepths]) -> list[DepthPeriod]:
  """
  Calculate the periods of constant depths from a list of files with their time ranges and depths.
  The files can overlap, in which case the later file wins where they do.
  Gaps between files are ignored, so the depths change at the next file.
  """
  # files are sorted by their start time and then by their path so that the later file wins where they overlap
  ranked = sorted(files, key=lambda file: (file.time_start, file.path))

  # the times at which the file that decides the depths can change: a file starts, or the time after a file's last time step
  starts = [(file.time_start, rank) for rank, file in enumerate(ranked)]
  ends = sorted((file.time_end + timedelta(microseconds=1), rank) for rank, file in enumerate(ranked))
  times = sorted({time for time, _ in starts} | {time for time, _ in ends})

  periods: list[DepthPeriod] = []
  active: list[int] = []
  ended: set[int] = set()
  next_start = next_end = 0

  for time in times:
    while next_end < len(ends) and ends[next_end][0] <= time:  # the file that ends at this time is no longer active
      ended.add(ends[next_end][1])
      next_end += 1

    while next_start < len(starts) and starts[next_start][0] <= time:  # the file that starts at this time is now active
      heapq.heappush(active, -starts[next_start][1])
      next_start += 1

    while active and -active[0] in ended:  # the file that was active is no longer active, so remove it from the heap
      heapq.heappop(active)

    if not active:
      continue  # a gap between files: the depths change at the next file

    depths = ranked[-active[0]].depths  # the file with the latest start time that is still active decides the depths
    if not periods or periods[-1].depths != depths:
      periods.append(DepthPeriod(start=time, depths=depths))

  return periods
