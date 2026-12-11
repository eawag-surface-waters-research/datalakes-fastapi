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

from app.coverage import flagged, flags_in_store, valid_rows_before
from app.depth_periods import DepthPeriod
from app.file_reading import LATITUDE, LONGITUDE, PROFILE_TIME, ROW_SIZE, SAMPLE_DIM

MAX_CONCURRENT_READS = 4
READ_POOL = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_READS, thread_name_prefix="data-read")  # thread pool for running CPU-bound read operations


async def in_read_pool[T](fn: Callable[..., T], *args) -> T:
  """Runs `fn(*args)` in the read pool. When all its threads are busy, the call waits for a free one."""
  return await asyncio.get_running_loop().run_in_executor(READ_POOL, partial(fn, *args))


@dataclass
class Data:
  times: np.ndarray  # datetime64[ns] in UTC, sorted
  axis: np.ndarray | None  # the values of the dataset's second axis (e.g. depths) in the requested range, sorted. `None` for a dataset without one
  values: dict[str, np.ndarray]  # variable key -> its values on (time,) or (time, axis), NaN where missing


def read_data(
  store: Store,
  time_name: str,
  names: dict[str, bool],
  start: datetime | None,
  end: datetime | None,
  axis_name: str | None = None,
  axis_min: float | None = None,
  axis_max: float | None = None,
) -> Data:
  """
  Reads the variables `names` (name -> whether it has the second axis) from the dataset's store, between `start` and `end` (`None` for no limit),
  and on the second axis `axis_name` (e.g. depth), between `axis_min` and `axis_max` (`None` for no limit).
  """
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    # the time steps are sorted and unique
    times = ds[time_name].values
    lower, upper = _datetime64(start), _datetime64(end)
    first = 0 if lower is None else int(np.searchsorted(times, lower, side="left"))  # the first time step that is >= lower
    last = len(times) if upper is None else int(np.searchsorted(times, upper, side="right"))  # the first time step that is > upper
    time_range = slice(first, last)

    axis, selected_columns = None, slice(None)
    if axis_name is not None:
      axis_values = ds[axis_name].values
      # the axis is sorted too
      left = 0 if axis_min is None else int(np.searchsorted(axis_values, axis_min, side="left"))
      right = len(axis_values) if axis_max is None else int(np.searchsorted(axis_values, axis_max, side="right"))
      selected_columns = slice(left, max(left, right))
      axis = axis_values[selected_columns]

    values = {}
    for name, has_axis in names.items():
      if name in ds:
        selection = {time_name: time_range, axis_name: selected_columns} if has_axis and axis_name is not None else {time_name: time_range}
        values[name] = ds[name].isel(selection).values
      else:
        # a variable added since the data was last written: NaN until the next build writes it
        shape = (last - first, len(axis)) if has_axis and axis is not None else last - first
        values[name] = np.full(shape, np.nan)

  return Data(times=times[time_range], axis=axis, values=values)


def mask_flagged(values_of: dict[str, np.ndarray], flags: dict[str, list[str]]) -> None:
  """
  Replaces the values flagged as bad with NaN. `flags` maps a data variable to the names of its flag variables.
  A value is bad where any of its flags isn't 0.
  A flag with other dimensions than its values is ignored.
  """
  for name, flag_names in flags.items():
    values = values_of[name]
    values_of[name] = np.where(flagged(values, [values_of[flag_name] for flag_name in flag_names]), np.nan, values)


def split_by_depths(data: Data, periods: list[DepthPeriod]) -> list[Data]:
  """
  Splits a `timeSeriesProfile`'s data into one part per period of constant depths, each with only the depths of its period.
  Neighbouring periods with the same depths within the requested depth range are one part.
  """
  assert data.axis is not None  # the depth axis
  if not periods:
    return [data] if len(data.times) else []  # no depths in the file index

  # the rows (time steps) and columns (depths) of each part
  slices: list[tuple[int, int, np.ndarray]] = []
  for first, last, columns in _period_slices(data, periods):
    if slices and np.array_equal(slices[-1][2], columns):
      slices[-1] = (slices[-1][0], last, columns)  # the same depths as the part before, so it continues
    else:  # a new part
      slices.append((first, last, columns))

  return [_select(data, slice(first, last), columns) for first, last, columns in slices]


def merge_depths(data: Data, periods: list[DepthPeriod]) -> Data:
  """
  A `timeSeriesProfile`'s data on one depth axis: the union of the depths of the periods that have time steps in it.
  The values are NaN where a period didn't have a depth.
  """
  assert data.axis is not None  # the depth axis
  columns = np.zeros(len(data.axis), dtype=bool)  # no time steps, no depths
  if not periods:
    return data if len(data.times) else _select(data, slice(None), columns)  # no depths in the file index

  for _, _, period_columns in _period_slices(data, periods):
    columns |= period_columns
  return _select(data, slice(None), columns)


def _period_slices(data: Data, periods: list[DepthPeriod]) -> list[tuple[int, int, np.ndarray]]:
  """
  The rows (time steps, from first to last) and the columns (a mask of the depths) of each period that has time steps in the data.
  """
  assert data.axis is not None
  # the time steps of a period run from its start to the next period's start. The first one also takes any earlier time steps
  starts = np.array([_datetime64(period.start) for period in periods[1:]], dtype="datetime64[ns]")
  bounds = [0, *np.searchsorted(data.times, starts, side="left").tolist(), len(data.times)]
  return [
    (first, last, np.isin(data.axis, period.depths))  # the depths of the period among the requested ones
    for period, first, last in zip(periods, bounds[:-1], bounds[1:], strict=True)
    if first < last  # periods without time steps are left out
  ]


def _select(data: Data, rows: slice, columns: np.ndarray) -> Data:
  """The data on some of its time steps and depths."""
  assert data.axis is not None
  values = {name: array[rows, columns] if array.ndim == 2 else array[rows] for name, array in data.values.items()}
  return Data(times=data.times[rows], axis=data.axis[columns], values=values)


@dataclass
class Casts:
  """The casts of a profile dataset"""

  times: np.ndarray  # datetime64[ns] in UTC: each cast's earliest sample time
  latitudes: np.ndarray  # NaN where unknown
  longitudes: np.ndarray
  sizes: np.ndarray  # the number of each cast's samples


def read_casts(store: Store) -> Casts:
  """Reads the casts of a profile dataset's store, without any of their samples."""
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    return Casts(
      times=ds[PROFILE_TIME].values,
      latitudes=ds[LATITUDE].values,
      longitudes=ds[LONGITUDE].values,
      sizes=ds[ROW_SIZE].values,
    )


def select_casts(
  times: np.ndarray,
  start: datetime | None = None,
  end: datetime | None = None,
  nearest: datetime | None = None,
  before: datetime | None = None,
  after: datetime | None = None,
) -> slice:
  """
  The casts selected from the sorted cast `times`, as a slice of them:
  - `nearest`: the cast closest in time. Of two equally close casts, the earlier one
  - `before`: the latest cast strictly before the time
  - `after`: the earliest cast strictly after the time
  - otherwise: the casts from `start` to `end`, both included (`None` for no limit)

  An empty slice if there is no such cast. Only one of `nearest`, `before` and `after` may be given, without `start` and `end`.
  """
  if nearest is not None:
    if not len(times):
      return slice(0, 0)

    target = _datetime64(nearest)

    right = int(np.searchsorted(times, target, side="left"))  # the first cast at or after the time
    if right == len(times) or (right > 0 and target - times[right - 1] <= times[right] - target):
      return slice(right - 1, right)  # the cast before is as close or closer

    return slice(right, right + 1)

  if before is not None:
    index = int(np.searchsorted(times, _datetime64(before), side="left"))  # casts before this index are strictly before
    return slice(index - 1, index) if index > 0 else slice(0, 0)

  if after is not None:
    index = int(np.searchsorted(times, _datetime64(after), side="right"))  # casts from this index on are strictly after
    return slice(index, index + 1) if index < len(times) else slice(0, 0)

  # the casts from `start` to `end`, both included
  first = 0 if start is None else int(np.searchsorted(times, _datetime64(start), side="left"))
  last = len(times) if end is None else int(np.searchsorted(times, _datetime64(end), side="right"))

  return slice(first, max(first, last))


@dataclass
class CastData:
  """One cast of a profile dataset with the values of some of its variables, on its samples in the file's order."""

  index: int  # the cast's position among the dataset's casts
  time: np.datetime64  # the cast's time, its earliest sample time
  latitude: float  # NaN where unknown
  longitude: float
  size: int  # the number of the cast's samples
  values: dict[str, np.ndarray]  # variable key -> its values on the samples, NaN where missing (NaT for times)


def read_cast_data(store: Store, names: list[str], selection: dict[str, datetime | None] | None) -> CastData | None:
  """
  Reads one cast of a profile dataset: the values of the variables `names`.
  Without a `selection`, the latest cast is read.
  `None` if there is no such cast.
  """
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    times, sizes = ds[PROFILE_TIME].values, ds[ROW_SIZE].values
    selected = select_casts(times, **selection) if selection else slice(max(len(times) - 1, 0), len(times))

    if selected.stop - selected.start != 1:
      # no or more than one cast selected
      return None

    index = selected.start
    offset, size = int(sizes[:index].sum()), int(sizes[index])  # the first sample of the cast and its number of samples
    samples = slice(offset, offset + size)

    values = {}
    for name in names:
      if name in ds:
        values[name] = ds[name].isel({SAMPLE_DIM: samples}).values

    return CastData(
      index=index,
      time=times[index],
      latitude=float(ds[LATITUDE].values[index]),
      longitude=float(ds[LONGITUDE].values[index]),
      size=size,
      values=values,
    )


@dataclass
class Latest:
  """A variable's latest valid value: the time step (or cast) at which it last had a valid value at any position on its axis."""

  time: np.datetime64  # the time step's time, or the cast's time
  values: np.ndarray  # the values at that time: 0-dimensional on `(time,)`, one per axis value on `(time, axis)`, one per sample of a cast
  axis: np.ndarray | None  # the values of the axis (e.g. the depths), or the cast's depths. `None` for a variable on `(time,)` only


def read_latest(
  store: Store, time_name: str, names: dict[str, bool], axis_name: str | None = None, flags: dict[str, list[str]] | None = None
) -> dict[str, Latest | None]:
  """
  The latest valid value of each of the variables `names` (name -> whether it has the second axis `axis_name`) of a time series store.
  `None` for a variable without a valid value. With `flags` (data variable -> the names of its flag variables), the values flagged
  as bad aren't valid: they're masked first.
  """
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    return latest_values(ds, time_name, names, axis_name, flags)


def latest_values(
  ds: xr.Dataset, time_name: str, names: dict[str, bool], axis_name: str | None = None, flags: dict[str, list[str]] | None = None
) -> dict[str, Latest | None]:
  """`read_latest` on an open dataset."""
  times = ds[time_name].values
  axis = ds[axis_name].values if axis_name is not None else None

  latest: dict[str, Latest | None] = {}
  for name, has_axis in names.items():
    if name not in ds:
      latest[name] = None  # a variable added since the data was last written
      continue
    name_flags = flags_in_store(ds, name, (flags or {}).get(name, []))
    rows = valid_rows_before(ds[name], ds[name].shape[0], 1, name_flags)
    if not len(rows):
      latest[name] = None
      continue
    row = int(rows[-1])
    values = ds[name][row].values
    values = np.where(flagged(values, [flag[row].values for flag in name_flags]), np.nan, values)
    latest[name] = Latest(time=times[row], values=values, axis=axis if has_axis else None)
  return latest


def read_latest_cast(store: Store, names: list[str], depth_name: str, flags: dict[str, list[str]] | None = None) -> dict[str, Latest | None]:
  """
  The values of each of the variables `names` in the latest cast of a profile store, with the cast's depths from `depth_name`.
  `None` for a variable without a valid value in that cast. With `flags` (data variable -> the names of its flag variables), the
  values flagged as bad are masked first.
  """
  with xr.open_zarr(store, consolidated=False, chunks=None) as ds:
    return latest_cast_values(ds, names, depth_name, flags)


def latest_cast_values(ds: xr.Dataset, names: list[str], depth_name: str, flags: dict[str, list[str]] | None = None) -> dict[str, Latest | None]:
  """`read_latest_cast` on an open dataset."""
  times, sizes = ds[PROFILE_TIME].values, ds[ROW_SIZE].values.astype("int64")
  if not len(times):
    return dict.fromkeys(names)

  samples = slice(int(sizes[:-1].sum()), int(sizes.sum()))  # the samples of the latest cast
  depths = ds[depth_name][samples].values

  latest: dict[str, Latest | None] = {}
  for name in names:
    if name not in ds:
      latest[name] = None  # a variable added since the data was last written
      continue
    values = ds[name][samples].values
    name_flags = flags_in_store(ds, name, (flags or {}).get(name, []))
    values = np.where(flagged(values, [flag[samples].values for flag in name_flags]), np.nan, values)
    latest[name] = Latest(time=times[-1], values=values, axis=depths) if np.isfinite(values).any() else None

  return latest


def select_samples(cast: CastData, depth_name: str, depth_min: float | None, depth_max: float | None) -> None:
  """Keeps only the samples whose depth is between `depth_min` and `depth_max` (both included). Samples without a depth are left out."""
  if depth_min is None and depth_max is None:
    return

  depths = cast.values[depth_name]
  keep = np.isfinite(depths)
  if depth_min is not None:
    keep &= depths >= depth_min
  if depth_max is not None:
    keep &= depths <= depth_max

  cast.values = {name: values[keep] for name, values in cast.values.items()}


def _datetime64(value: datetime | None) -> np.datetime64 | None:
  """A time as the stores keep it: `datetime64[ns]` in UTC, without a time zone."""
  return None if value is None else np.datetime64(value.astimezone(UTC).replace(tzinfo=None), "ns")
