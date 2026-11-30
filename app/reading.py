"""
Reads the data of a dataset from a snapshot of its Icechunk repository.

Because the read operations are CPU-bound, they run in a thread pool. When all its threads are busy, the calls wait for a free one.
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

import numpy as np
import xarray as xr
from zarr.abc.store import Store

MAX_CONCURRENT_READS = 4
READ_POOL = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_READS, thread_name_prefix="data-read")  # thread pool for running CPU-bound read operations


async def in_read_pool[T](fn: Callable[..., T], *args) -> T:
  """Runs `fn(*args)` in the read pool. When all its threads are busy, the call waits for a free one."""
  return await asyncio.get_running_loop().run_in_executor(READ_POOL, partial(fn, *args))


@dataclass
class Data:
  times: np.ndarray  # datetime64[ns] in UTC, sorted
  depths: np.ndarray | None  # the dataset's depths in the depth range, sorted. `None` for a dataset without depth
  values: dict[str, np.ndarray]  # variable name -> its values on (time,) or (time, depth), NaN where missing


def read_data(
  store: Store,
  time_name: str,
  names: dict[str, bool],
  start: datetime | None,
  end: datetime | None,
  depth_name: str | None = None,
  depth_min: float | None = None,
  depth_max: float | None = None,
) -> Data:
  """
  Reads the variables `names` (name -> whether it has the depth dimension) from the dataset's store, between `start` and `end` (`None` for no limit).
  """
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    # the time steps are sorted and unique
    times = ds[time_name].values
    lower, upper = _datetime64(start), _datetime64(end)
    first = 0 if lower is None else int(np.searchsorted(times, lower, side="left"))  # the first time step that is >= lower
    last = len(times) if upper is None else int(np.searchsorted(times, upper, side="right"))  # the first time step that is > upper
    time_range = slice(first, last)

    depths, selected_columns = None, slice(None)
    if depth_name is not None:
      depth_axis = ds[depth_name].values
      # the depth axis is sorted too
      left = 0 if depth_min is None else int(np.searchsorted(depth_axis, depth_min, side="left"))
      right = len(depth_axis) if depth_max is None else int(np.searchsorted(depth_axis, depth_max, side="right"))
      selected_columns = slice(left, max(left, right))
      depths = depth_axis[selected_columns]

    values = {}
    for name, has_depth in names.items():
      if name in ds:
        selection = {time_name: time_range, depth_name: selected_columns} if has_depth and depth_name is not None else {time_name: time_range}
        values[name] = ds[name].isel(selection).values
      else:
        # a variable added since the data was last written: NaN until the next build writes it
        shape = (last - first, len(depths)) if has_depth and depths is not None else last - first
        values[name] = np.full(shape, np.nan)

  return Data(times=times[time_range], depths=depths, values=values)


def _datetime64(value: datetime | None) -> np.datetime64 | None:
  """A time as the stores keep it: `datetime64[ns]` in UTC, without a time zone."""
  return None if value is None else np.datetime64(value.astimezone(UTC).replace(tzinfo=None), "ns")
