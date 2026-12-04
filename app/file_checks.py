"""
Checks an archived file against the dataset's variables before it's processed.
The variables are the schema every file must match:
- The file is NetCDF (`.nc`) and can be opened
- It has every variable's `source_name`, with the declared dimensions
- No variable is on a dimension of length 1 other than the time dimension and the second axis (e.g. depth), e.g. temp(time, site) with a single site
- Where the variable has a `unit`, the file's `units` attribute is the same string, apart from surrounding whitespace. If `units` is a list, its first value counts.
- Time variables have CF units, e.g. `seconds since 1970-01-01 00:00:00`, and their values decode.
- The second axis (a `timeSeriesProfile`'s depth, or a `timeSeries`'s axis such as wavelength) has no value twice.
  Missing values (NaN after decoding) don't count. A `profile`'s depth coordinate may repeat values, as a cast goes down and up again.

A file collects all its problems.
Variables in the file that the dataset doesn't use are allowed, but they're named in a warning.
Only metadata and the time values are read.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

import numpy as np
import xarray as xr
from xarray.coding.times import decode_cf_datetime

from app.enums import VariableRole
from app.file_reading import decode_values, units_attribute
from app.inspection import CF_TIME_UNITS_PATTERN, utc_datetime
from app.schemas.variables import VariableCommon

CF_TIME_UNITS_EXAMPLE = "seconds since 1970-01-01 00:00:00"


class ProblemCode(StrEnum):
  unsupported_format = "unsupported_format"  # not a `.nc` file
  unreadable_file = "unreadable_file"  # a `.nc` file that can't be opened
  missing_variable = "missing_variable"
  wrong_dimensions = "wrong_dimensions"
  unnecessary_dimension = "unnecessary_dimension"  # a dimension of length 1 that isn't time or depth, e.g. a single site
  unit_mismatch = "unit_mismatch"
  invalid_time_units = "invalid_time_units"
  duplicate_axis_values = (
    "duplicate_axis_values"  # an axis value (e.g. a depth) that occurs more than once, so the file's values can't be put on the axis
  )


@dataclass(frozen=True)
class Problem:
  code: ProblemCode
  file: str  # the file's name
  detail: str  # what was expected and found, without the file's name, so the same problem in many files can be grouped
  variable: str | None = None  # the name of the dataset's variable it's about, if any

  @property
  def message(self) -> str:
    """The problem with the file's name, e.g. for the file index."""
    return f"{self.file}: {self.detail}"


@dataclass
class FileCheck:
  """The outcome of checking one file."""

  problems: list[Problem] = field(default_factory=list)
  warnings: list[str] = field(default_factory=list)
  time_start: datetime | None = None  # the time the file covers, from its time variable. `None` if it can't be decoded
  time_end: datetime | None = None
  axis_values: tuple[float, ...] | None = None  # the decoded values of the second axis (e.g. depth), if it's 1-D. NaN where missing
  depth_min: float | None = None  # the range of the depth variable's valid values, if it has a vertical one. `None` otherwise
  depth_max: float | None = None

  @property
  def ok(self) -> bool:
    return not self.problems

  @property
  def unsupported(self) -> bool:
    """Whether the file isn't NetCDF. A built dataset ignores such files instead of failing them."""
    return any(problem.code == ProblemCode.unsupported_format for problem in self.problems)


def check_file(
  path: Path,
  variables: Sequence[VariableCommon],
  axis_variable: VariableCommon | None = None,
  *,
  profile: bool = False,
  vertical: bool = True,
) -> FileCheck:
  """
  Checks the file at `path` against the dataset's variables.
  - `axis_variable`: the dataset's second axis. Its values are recorded in `axis_values`, as the dataset's axis is the union of the
    values of its files, and must not repeat.
  - `vertical`: the axis is a depth (a `timeSeriesProfile`'s), so the range of its values is also recorded in `depth_min` and `depth_max`.
    Not for a `timeSeries`'s axis, e.g. wavelength.
  - `profile` (one cast per file): `axis_variable` is the cast's depth coordinate. Only its range is recorded, and its values may repeat.
  """
  check = FileCheck()

  if not path.name.lower().endswith(".nc"):
    check.problems.append(
      Problem(
        ProblemCode.unsupported_format,
        path.name,
        "not a NetCDF file (.nc)",
      )
    )
    return check

  try:
    ds = xr.open_dataset(path, decode_times=False, decode_timedelta=False, mask_and_scale=False)
  except Exception as exc:  # noqa: BLE001
    check.problems.append(Problem(ProblemCode.unreadable_file, path.name, f"can't be read as NetCDF: {exc}"))
    return check

  with ds:
    # a file may have a single time step or a single value on its second axis, but no other dimension of length 1
    allowed = {dim for variable in variables if variable.role == VariableRole.time or variable is axis_variable for dim in variable.dimensions}

    for variable in variables:
      label = _label(variable)
      var = ds.variables.get(variable.source_name)
      if var is None:
        check.problems.append(
          Problem(
            ProblemCode.missing_variable,
            path.name,
            f"no variable '{variable.source_name}'{label}",
            variable.name,
          )
        )
        continue

      _check_dimensions(path.name, variable, var, check)
      _check_unnecessary_dimensions(path.name, variable, var, allowed, check)

      if variable is axis_variable and var.ndim == 1:
        values = decode_values(var, variable)
        if (vertical or profile) and np.isfinite(values).any():
          check.depth_min, check.depth_max = float(np.nanmin(values)), float(np.nanmax(values))
        if not profile:
          check.axis_values = tuple(float(value) for value in values)
          _check_unique_axis_values(path.name, variable, check.axis_values, check, vertical)
      if variable.role == VariableRole.time:
        _check_time(path.name, variable, var, check)
      elif variable.unit is not None:
        _check_unit(path.name, variable, var, check)

    used = {variable.source_name for variable in variables}
    unused = sorted(str(key) for key in ds.variables if str(key) not in used)
    if unused:
      check.warnings.append(f"{path.name}: variables not used by the dataset: {', '.join(unused)}")

  return check


def _label(variable: VariableCommon) -> str:
  """How a message names the dataset's variable, if its name differs from the source_name."""
  return "" if variable.name == variable.source_name else f" (source of '{variable.name}')"


def _check_dimensions(name: str, variable: VariableCommon, var: xr.Variable, check: FileCheck) -> None:
  found = [str(dim) for dim in var.dims]
  if sorted(found) != sorted(variable.dimensions):
    check.problems.append(
      Problem(
        ProblemCode.wrong_dimensions,
        name,
        f"variable '{variable.source_name}'{_label(variable)} has dimensions ({', '.join(found)}), expected ({', '.join(variable.dimensions)})",
        variable.name,
      )
    )


def _check_unnecessary_dimensions(name: str, variable: VariableCommon, var: xr.Variable, allowed: set[str], check: FileCheck) -> None:
  unnecessary = [str(dim) for dim, size in zip(var.dims, var.shape, strict=True) if str(dim) not in allowed and size == 1]

  if unnecessary:
    check.problems.append(
      Problem(
        ProblemCode.unnecessary_dimension,
        name,
        f"variable '{variable.source_name}'{_label(variable)} has dimensions of length 1 other than time and depth: ({', '.join(unnecessary)}). "
        "Remove them from the file",
        variable.name,
      )
    )


def _check_unique_axis_values(name: str, variable: VariableCommon, axis_values: tuple[float, ...], check: FileCheck, vertical: bool) -> None:
  values = np.asarray(axis_values)
  values = values[np.isfinite(values)]
  unique, counts = np.unique(values, return_counts=True)
  repeated = unique[counts > 1]

  if repeated.size:
    check.problems.append(
      Problem(
        ProblemCode.duplicate_axis_values,
        name,
        f"{'depth' if vertical else 'axis'} variable '{variable.source_name}'{_label(variable)} has the same value more than once: "
        f"{', '.join(f'{value:g}' for value in repeated)}. Each {'depth' if vertical else 'value'} must occur once",
        variable.name,
      )
    )


def _check_unit(name: str, variable: VariableCommon, var: xr.Variable, check: FileCheck) -> None:
  assert variable.unit is not None
  units = units_attribute(var)
  if units == variable.unit.strip():
    return
  what = "no units attribute" if units is None else f"units {units!r}"
  check.problems.append(
    Problem(
      ProblemCode.unit_mismatch,
      name,
      f"variable '{variable.source_name}'{_label(variable)} has {what}, expected {variable.unit!r}",
      variable.name,
    )
  )


def _check_time(name: str, variable: VariableCommon, var: xr.Variable, check: FileCheck) -> None:
  """Checks that the time variable has CF units and decodes, and records the time range the file covers."""
  units = units_attribute(var)
  if not (units and CF_TIME_UNITS_PATTERN.match(units)):
    check.problems.append(
      Problem(
        ProblemCode.invalid_time_units,
        name,
        f"time variable '{variable.source_name}'{_label(variable)} has units {units!r}, not CF units like {CF_TIME_UNITS_EXAMPLE!r}",
        variable.name,
      )
    )
    return

  values = np.asarray(var.values).ravel()
  if values.dtype.kind not in ["i", "u", "f"]:
    check.problems.append(
      Problem(
        ProblemCode.invalid_time_units,
        name,
        f"time variable '{variable.source_name}'{_label(variable)} has {values.dtype} values, expected numbers",
        variable.name,
      )
    )
    return

  # leave out missing values, which would decode to nonsense dates
  values = values[np.isfinite(values)] if values.dtype.kind == "f" else values
  for attribute in ["_FillValue", "missing_value"]:
    if (missing := var.attrs.get(attribute, var.encoding.get(attribute))) is not None:
      values = values[~np.isin(values, np.atleast_1d(missing))]
  if values.size == 0:
    check.warnings.append(f"{name}: time variable '{variable.source_name}'{_label(variable)} has no values")
    return

  calendar = var.attrs.get("calendar")
  try:
    first, last = decode_cf_datetime(np.array([values.min(), values.max()]), units, calendar)
    check.time_start, check.time_end = utc_datetime(first), utc_datetime(last)
  except (ValueError, OverflowError, TypeError) as exc:
    check.problems.append(
      Problem(
        ProblemCode.invalid_time_units,
        name,
        f"time variable '{variable.source_name}'{_label(variable)} can't be decoded with units {units!r}: {exc}",
        variable.name,
      )
    )
