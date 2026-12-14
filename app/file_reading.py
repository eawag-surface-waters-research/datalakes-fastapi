"""
Reads an archived file into the shape its dataset's store keeps:
- `timeSeries` and `timeSeriesProfile`: the dataset's variables, renamed to their keys in the dataset, on a time
  dimension named after the dataset's time variable, and a second axis named after its axis variable, if it has one
  (a `timeSeriesProfile`'s depth).
- `profile`: one cast, with every variable on one sample dimension ("obs") in the file's order.
Missing values are NaN: `_FillValue`, `missing_value` and the variable's `decoding` are applied.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import xarray as xr
from xarray.coding.times import decode_cf_datetime
from xarray.conventions import decode_cf_variable

from app.enums import FeatureType, VariableRole
from app.inspection import file_location, utc_datetime
from app.schemas.variables import VariableBase, VariableCommon

SUPPORTED_FEATURE_TYPES = [FeatureType.time_series, FeatureType.time_series_profile]
DEPTH_CF_NAME = "depth"  # the `cf_name` of the parameter that marks a profile's depth coordinate
SAMPLE_DIM = "obs"  # the dimension of a cast's samples (https://cfconventions.org/Data/cf-conventions/cf-conventions-1.13/cf-conventions.html#_contiguous_ragged_array_representation_of_profiles)
PROFILE_DIM = "profile"  # the dimension of a profile dataset's casts
PROFILE_TIME = "profile_time"  # the cast's time
LATITUDE = "latitude"
LONGITUDE = "longitude"
ROW_SIZE = "row_size"  # the number of the cast's samples
CAST_ARRAYS = (PROFILE_TIME, LATITUDE, LONGITUDE, ROW_SIZE)


@dataclass
class Cast:
  """One cast of a `profile` dataset"""

  time: np.datetime64  # the cast's time: its earliest sample time, datetime64[ns] in UTC
  latitude: float | None  # from a scalar variable or a global attribute. `None` if either is missing or invalid
  longitude: float | None
  samples: xr.Dataset  # the time variable, every coordinate and every data and flag variable


class DataError(Exception):
  """A file's data can't be written, e.g. because a variable isn't on the time dimension."""


def read_file(
  path: Path,
  variables: Sequence[VariableCommon],
  feature_type: FeatureType,
  start: np.datetime64 | None = None,
  end: np.datetime64 | None = None,
) -> xr.Dataset:
  """
  Reads a file and returns its data as an xarray Dataset.
  The file's data for the dataset, in memory: its variables renamed to their keys in the dataset, on a time dimension named after the dataset's
  time variable (and a second axis named after its axis variable, if it has one), with decoded times (time steps
  without a time left out) and missing values as NaN.
  With `start` and `end`, only the rows hat span them are read from the file, so a file much longer than the time range isn't read whole.
  """
  if feature_type not in SUPPORTED_FEATURE_TYPES:
    raise DataError(f"{feature_type} datasets can't be written yet")

  time_var = time_variable(variables)
  axis_var = axis_variable(variables, feature_type)

  with xr.open_dataset(path, decode_times=False, decode_timedelta=False, mask_and_scale=True) as ds:
    time = _time(ds, path, time_var, feature_type)
    time_dim = time.dims[0]
    times = _decode_times(time)
    rows, keep = _time_window(times, start, end)

    axis_dim = None
    if axis_var is not None:
      axis = ds.variables[axis_var.source_name]
      if axis.ndim != 1 or axis.dims[0] == time_dim:
        raise DataError(
          f"{path.name}: {axis_noun(feature_type)} variable '{axis_var.source_name}' has dimensions ({_dims(axis)}), "
          f"a {feature_type} needs one other than time"
        )
      axis_dim = axis.dims[0]

    # a variable's dimensions in the file, and what they're called in the store
    names = {time_dim: time_var.key}
    allowed = [(time_dim,)]
    if axis_var is not None:
      names[axis_dim] = axis_var.key
      allowed += [(time_dim, axis_dim), (axis_dim, time_dim)]

    data: dict[str, tuple[tuple, np.ndarray, dict[str, Any]]] = {}  # variable key -> (dims, values, attrs)
    for variable in variables:
      if variable is time_var or variable is axis_var:
        continue

      var = ds.variables[variable.source_name]
      if var.dims not in allowed:
        expected = " or ".join(f"({', '.join(map(str, dims))})" for dims in allowed[:2])
        raise DataError(f"{path.name}: variable '{variable.source_name}' has dimensions ({_dims(var)}), a {feature_type} needs {expected}")

      var = var.isel({time_dim: rows})

      if var.dims == (axis_dim, time_dim):
        var = var.transpose(time_dim, axis_dim)  # the store always has time first, then the second axis
      dims = tuple(names[dim] for dim in var.dims)

      data[variable.key] = (dims, _apply_decoding(np.asarray(var.values), variable.decoding), _attrs(variable))

    coords = {time_var.key: ((time_var.key,), times[rows], _attrs(time_var, unit=False))}
    if axis_var is not None:
      axis_values = _apply_decoding(np.asarray(ds.variables[axis_var.source_name].values), axis_var.decoding)
      coords[axis_var.key] = ((axis_var.key,), axis_values, _attrs(axis_var))

    out = xr.Dataset(data, coords=coords)

    # leave out the time steps outside the time range and those without a time
    return out if keep.all() else out.isel({time_var.key: keep})


def read_times(
  path: Path, variables: Sequence[VariableCommon], feature_type: FeatureType, start: np.datetime64 | None = None, end: np.datetime64 | None = None
) -> np.ndarray:
  """The times of the time steps that `read_file` reads from the file with the same arguments, in the file's order. Reads only the time variable."""
  if feature_type not in SUPPORTED_FEATURE_TYPES:
    raise DataError(f"{feature_type} datasets can't be written yet")

  time_var = time_variable(variables)
  with xr.open_dataset(path, decode_times=False, decode_timedelta=False, mask_and_scale=True) as ds:
    times = _decode_times(_time(ds, path, time_var, feature_type))
  rows, keep = _time_window(times, start, end)
  return times[rows][keep]


def _time(ds: xr.Dataset, path: Path, time_var: VariableCommon, feature_type: FeatureType) -> xr.Variable:
  """The file's time variable"""
  time = ds.variables[time_var.source_name]
  if time.ndim != 1:
    raise DataError(f"{path.name}: time variable '{time_var.source_name}' has dimensions ({_dims(time)}), a {feature_type} needs one")
  return time


def _time_window(times: np.ndarray, start: np.datetime64 | None, end: np.datetime64 | None) -> tuple[slice, np.ndarray]:
  """
  Which rows of a file with these decoded `times` to read: a slice that spans the time steps from `start` to `end` (excluded) that have
  a time, and which of the rows in that slice are those time steps.
  """
  keep = ~np.isnat(times)
  if start is not None:
    keep &= times >= start
  if end is not None:
    keep &= times < end

  inside = np.flatnonzero(keep)
  rows = slice(int(inside[0]), int(inside[-1]) + 1) if inside.size else slice(0, 0)
  return rows, keep[rows]


def time_variable[V: VariableCommon](variables: Sequence[V]) -> V:
  times = [variable for variable in variables if variable.role == VariableRole.time]
  if len(times) != 1:
    raise DataError(f"a dataset needs exactly one time variable, it has {len(times)}")
  return times[0]


def axis_variable[V: VariableCommon](variables: Sequence[V], feature_type: FeatureType) -> V | None:
  """
  The second axis of a dataset whose data is on time and one other dimension: the one coordinate variable on a single dimension
  other than time's. Its values make up the store's second axis, the union of the files' values.
  - `timeSeriesProfile`: the depth axis, which it must have.
  - `timeSeries`: an optional axis that isn't vertical, e.g. the wavelength of spectra. `None` if it has none.
  - `profile`: `None`.
  """
  if feature_type not in SUPPORTED_FEATURE_TYPES:
    return None

  time_dims = time_variable(variables).dimensions
  axes = [
    variable
    for variable in variables
    if variable.role == VariableRole.coordinate and len(variable.dimensions) == 1 and variable.dimensions != time_dims
  ]
  found = f": {', '.join(variable.key for variable in axes)}" if axes else ""

  if feature_type == FeatureType.time_series:
    if len(axes) > 1:
      raise DataError(
        f"a timeSeries can have at most one coordinate variable on a dimension other than time, e.g. wavelength(wavelength), the dataset has {len(axes)}{found}"
      )
    return axes[0] if axes else None

  if len(axes) != 1:
    raise DataError(
      f"a timeSeriesProfile needs exactly one coordinate variable on its depth dimension, e.g. depth(depth), the dataset has {len(axes)}{found}"
    )
  return axes[0]


def axis_noun(feature_type: FeatureType) -> str:
  """How messages name the second axis: `depth` for a `timeSeriesProfile`, `axis` otherwise."""
  return "depth" if feature_type == FeatureType.time_series_profile else "axis"


def depth_variable[V: VariableCommon](variables: Sequence[V], feature_type: FeatureType) -> V | None:
  """
  The vertical axis: the second axis of a `timeSeriesProfile`, which gives the dataset's depth extents and is selected with a depth range.
  `None` for a `timeSeries`.
  """
  if feature_type != FeatureType.time_series_profile:
    return None
  return axis_variable(variables, feature_type)


def cast_depth_variable(variables: Sequence[VariableBase], depth_parameter_id: int | None) -> VariableBase:
  """
  Checks that the variables fit a `profile` and returns its depth coordinate.
  Every variable must have the time variable's one dimension, the cast's samples.
  Other coordinates, such as pressure, are allowed.
  """
  time = time_variable(variables)
  if len(time.dimensions) != 1:
    raise DataError(f"the time variable '{time.key}' has dimensions ({', '.join(time.dimensions)}), a profile needs one: the cast's samples")

  if others := [variable.key for variable in variables if variable.dimensions != time.dimensions]:
    raise DataError(f"in a profile every variable is on the time variable's dimension ({time.dimensions[0]}), these aren't: {', '.join(others)}")

  if taken := [variable.key for variable in variables if variable.key in CAST_ARRAYS]:
    raise DataError(f"in a profile the names {', '.join(CAST_ARRAYS)} are kept for the casts' own values, rename: {', '.join(taken)}")

  coordinates = [variable for variable in variables if variable.role == VariableRole.coordinate]
  depths = [variable for variable in coordinates if depth_parameter_id is not None and variable.parameter_id == depth_parameter_id]
  if len(depths) != 1:
    found = f": {', '.join(variable.key for variable in depths)}" if depths else ""
    raise DataError(f"a profile needs exactly one coordinate variable with the parameter depth, the dataset has {len(depths)}{found}")

  return depths[0]


def read_cast(path: Path, variables: Sequence[VariableCommon]) -> Cast:
  """
  Reads a file of a `profile` dataset as one cast: every variable on "obs", renamed to its key in the dataset.
  The cast's time is its earliest sample time.
  """
  time_var = time_variable(variables)

  with xr.open_dataset(path, decode_times=False, decode_timedelta=False, mask_and_scale=True) as ds:
    time = ds.variables[time_var.source_name]
    if time.ndim != 1:
      raise DataError(f"{path.name}: time variable '{time_var.source_name}' has dimensions ({_dims(time)}), a profile needs one")
    sample_dim = time.dims[0]

    data: dict[str, tuple[str, np.ndarray, dict[str, str]]] = {}  # variable key -> (dimension, values, attrs)
    for variable in variables:
      if variable is time_var:
        continue
      var = ds.variables[variable.source_name]
      if var.dims != (sample_dim,):
        raise DataError(f"{path.name}: variable '{variable.source_name}' has dimensions ({_dims(var)}), a profile needs ({sample_dim})")
      # the store always has one sample dimension "obs"
      data[variable.key] = (SAMPLE_DIM, _apply_decoding(np.asarray(var.values), variable.decoding), _attrs(variable))

    times = _decode_times(time)
    if np.isnat(times).all():
      raise DataError(f"{path.name}: time variable '{time_var.source_name}' has no valid time")
    location = file_location(ds)

  return Cast(
    time=times[~np.isnat(times)].min(),
    latitude=location.latitude if location else None,
    longitude=location.longitude if location else None,
    samples=xr.Dataset({time_var.key: (SAMPLE_DIM, times, _attrs(time_var, unit=False)), **data}),
  )


def decode_values(var: xr.Variable, variable: VariableCommon) -> np.ndarray:
  """
  A coordinate's values (e.g. depths) as `float64`, with the variable's `decoding` applied. Missing values are NaN.
  """
  decoded = decode_cf_variable(variable.source_name, var, mask_and_scale=True, decode_times=False, decode_timedelta=False)
  return _apply_decoding(np.asarray(decoded.values, dtype="float64"), variable.decoding)


def units_attribute(var: xr.Variable) -> str | None:
  """The `units` attribute without surrounding whitespace. If it's a list, its first value. `None` if it's missing or empty."""
  units = var.attrs.get("units")
  if units is not None and not isinstance(units, str):
    values = np.atleast_1d(units)
    units = str(values[0]) if values.size else None
  return (units or "").strip() or None


def _dims(var: xr.Variable) -> str:
  return ", ".join(map(str, var.dims))


def _decode_times(time: xr.Variable) -> np.ndarray:
  """The time values as `datetime64[ns]`. Missing times (NaN after masking) are NaT."""
  units = units_attribute(time)
  values = np.asarray(time.values)
  missing = np.isnan(values) if values.dtype.kind == "f" else np.zeros(values.shape, dtype=bool)
  decoded = np.full(values.shape, np.datetime64("NaT", "ns"))

  if (~missing).any():
    # decode the non-missing values
    # `decode_cf_datetime` returns `cftime.datetime` for calendars other than the standard one, which can't be cast to `datetime64[ns]`, so convert them to UTC first
    valid = decode_cf_datetime(values[~missing], units, time.attrs.get("calendar"))
    if valid.dtype.kind != "M":  # cftime dates, from a calendar other than the standard one
      valid = np.array([np.datetime64(utc_datetime(value).replace(tzinfo=None), "ns") for value in valid])
    decoded[~missing] = valid.astype("datetime64[ns]")

  return decoded


def _apply_decoding(values: np.ndarray, decoding: dict[str, Any] | None) -> np.ndarray:
  """Turns the placeholders in the variable's `decoding` into NaN: `missing_values`, and values outside `valid_min` and `valid_max`."""
  if not decoding or values.dtype.kind not in ["i", "u", "f"]:
    return values

  missing = np.zeros(values.shape, dtype=bool)
  if decoding.get("missing_values"):
    missing |= np.isin(values, decoding["missing_values"])
  if decoding.get("valid_min") is not None:
    missing |= values < decoding["valid_min"]
  if decoding.get("valid_max") is not None:
    missing |= values > decoding["valid_max"]

  if not missing.any():
    return values

  values = values.astype(values.dtype if values.dtype.kind == "f" else np.float64, copy=True)  # needs to be float to hold NaN
  values[missing] = np.nan

  return values


def _attrs(variable: VariableCommon, unit: bool = True) -> dict[str, str]:
  attrs = {}
  if unit and variable.unit:
    attrs["units"] = variable.unit
  if variable.description:
    attrs["description"] = variable.description

  return attrs
