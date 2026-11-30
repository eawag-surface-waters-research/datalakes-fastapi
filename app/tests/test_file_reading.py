from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from app.enums import FeatureType, VariableRole
from app.file_reading import DataError, decode_depths, read_file
from app.schemas.variables import VariableCommon

UNIX_UNITS = "seconds since 1970-01-01 00:00:00"
NEW_YEAR_2024 = 1_704_067_200  # 2024-01-01 00:00:00 UTC

TIME = VariableCommon(name="time", source_name="time", role=VariableRole.time, dimensions=["time"])
TEMPERATURE = VariableCommon(
  name="temperature", source_name="temp", role=VariableRole.data, dimensions=["time"], unit="degC", description="Water temperature"
)
VARIABLES = [TIME, TEMPERATURE]
TS = FeatureType.time_series
TSP = FeatureType.time_series_profile

DEPTH = VariableCommon(name="depth", source_name="depth", role=VariableRole.coordinate, dimensions=["depth"], unit="m")
PROFILE_TEMPERATURE = TEMPERATURE.model_copy(update={"dimensions": ["time", "depth"]})
PROFILE_VARIABLES = [TIME, DEPTH, PROFILE_TEMPERATURE]


def netcdf(path: Path, times, temps, time_attrs: dict | None = None, temp_attrs: dict | None = None, **extra) -> Path:
  ds = xr.Dataset(
    {"temp": ("time", np.asarray(temps, dtype="float64"), {"units": "degC", **(temp_attrs or {})}), **extra},
    coords={"time": ("time", np.asarray(times, dtype="float64"), time_attrs or {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


def utc(*args) -> datetime:
  return datetime(*args, tzinfo=UTC)


def test_missing_values_become_nan(tmp_path):
  path = netcdf(
    tmp_path / "a.nc",
    [NEW_YEAR_2024 + 600 * i for i in range(5)],
    [1.0, -9999.0, 1e36, -1.0, 5.0],
    temp_attrs={"missing_value": -1.0},
  )
  variable = TEMPERATURE.model_copy(update={"decoding": {"missing_values": [-9999], "valid_max": 1e31}})

  values = read_file(path, [TIME, variable], TS)["temperature"].values
  assert np.array_equal(values, [1.0, np.nan, np.nan, np.nan, 5.0], equal_nan=True)


def test_integer_variable_with_decoding_becomes_float(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + 600], [1.0, 2.0], count=("time", np.array([3, -9999], dtype="int32")))
  count = VariableCommon(name="count", source_name="count", role=VariableRole.data, dimensions=["time"], decoding={"missing_values": [-9999]})

  ds = read_file(path, [TIME, count], TS)
  assert np.array_equal(ds["count"].values, [3.0, np.nan], equal_nan=True)


def test_renames_the_time_dimension(tmp_path):
  ds = xr.Dataset(
    {"temp": ("t", np.array([1.0, 2.0]), {"units": "degC"})},
    coords={"datetime": ("t", np.array([NEW_YEAR_2024, NEW_YEAR_2024 + 60], dtype="float64"), {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  time = VariableCommon(name="time", source_name="datetime", role=VariableRole.time, dimensions=["t"])
  temperature = TEMPERATURE.model_copy(update={"dimensions": ["t"]})

  data = read_file(tmp_path / "a.nc", [time, temperature], TS)
  assert data["temperature"].dims == ("time",)
  assert list(data["time"].values) == [np.datetime64("2024-01-01T00:00:00"), np.datetime64("2024-01-01T00:01:00")]


def test_time_steps_without_a_time_are_left_out(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, np.nan, NEW_YEAR_2024 + 600], [1.0, 2.0, 3.0])
  assert read_file(path, VARIABLES, TS)["temperature"].values.tolist() == [1.0, 3.0]


def test_other_calendars_are_converted(tmp_path):
  path = netcdf(tmp_path / "a.nc", [0, 1], [1.0, 2.0], time_attrs={"units": "days since 2024-02-28", "calendar": "noleap"})
  times = read_file(path, VARIABLES, TS)["time"].values
  assert times.dtype == np.dtype("datetime64[ns]")
  assert list(times) == [np.datetime64("2024-02-28"), np.datetime64("2024-03-01")]  # a noleap year has no 29 February


def test_variable_not_on_the_time_dimension_fails(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0], depth=("depth", np.array([1.0, 2.0])))
  depth = VariableCommon(name="depth", source_name="depth", role=VariableRole.coordinate, dimensions=["depth"])
  with pytest.raises(DataError, match=r"a.nc: variable 'depth' has dimensions \(depth\), a timeSeries needs \(time\)"):
    read_file(path, [*VARIABLES, depth], TS)


def test_needs_one_time_variable(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0])
  with pytest.raises(DataError, match="exactly one time variable, it has 0"):
    read_file(path, [TEMPERATURE], TS)


# timeSeriesProfile


def profile_netcdf(path: Path, times, depths, temps, depth_first: bool = False, **extra) -> Path:
  """A file with temp(time, depth), or temp(depth, time) if `depth_first`."""
  temps = np.asarray(temps, dtype="float64")
  temp = ("depth", "time") if depth_first else ("time", "depth")
  ds = xr.Dataset(
    {"temp": (temp, temps.T if depth_first else temps, {"units": "degC"}), **extra},
    coords={
      "time": ("time", np.asarray(times, dtype="float64"), {"units": UNIX_UNITS}),
      "depth": ("depth", np.asarray(depths, dtype="float64"), {"units": "m"}),
    },
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


def test_profile_reads_time_and_depth(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0, 5.0, 10.0], [[1.0, 2.0, 3.0]], depth_first=True)

  ds = read_file(path, PROFILE_VARIABLES, TSP)
  assert ds["temperature"].dims == ("time", "depth")  # temp(depth, time) is transposed
  assert ds["temperature"].values.tolist() == [[1.0, 2.0, 3.0]]
  assert ds["depth"].values.tolist() == [1.0, 5.0, 10.0]
  assert ds["depth"].attrs == {"units": "m"}


def test_decoded_depths_are_the_ones_read(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0, -999.0, 10.0, 99.0], [[1.0, 2.0, 3.0, 4.0]])
  with xr.open_dataset(path) as ds:
    ds.load()
  ds["depth"].attrs["missing_value"] = -999.0
  ds.to_netcdf(tmp_path / "b.nc")
  depth = DEPTH.model_copy(update={"decoding": {"valid_max": 50}})
  variables = [TIME, depth, PROFILE_TEMPERATURE]

  with xr.open_dataset(tmp_path / "b.nc", mask_and_scale=False) as raw:
    decoded = decode_depths(raw.variables["depth"], depth)
  assert np.array_equal(decoded, [1.0, np.nan, 10.0, np.nan], equal_nan=True)
  assert np.array_equal(decoded, read_file(tmp_path / "b.nc", variables, TSP)["depth"].values, equal_nan=True)


def test_profile_renames_the_dimensions(tmp_path):
  ds = xr.Dataset(
    {"T": (("t", "z"), np.array([[1.0, 2.0]]), {"units": "degC"}), "battery": ("t", np.array([12.5]))},
    coords={"datetime": ("t", np.array([NEW_YEAR_2024], dtype="float64"), {"units": UNIX_UNITS}), "Z": ("z", np.array([2.0, 4.0]))},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  variables = [
    VariableCommon(name="time", source_name="datetime", role=VariableRole.time, dimensions=["t"]),
    VariableCommon(name="depth", source_name="Z", role=VariableRole.coordinate, dimensions=["z"]),
    VariableCommon(name="temperature", source_name="T", role=VariableRole.data, dimensions=["t", "z"]),
    VariableCommon(name="battery", source_name="battery", role=VariableRole.data, dimensions=["t"]),
  ]

  data = read_file(tmp_path / "a.nc", variables, TSP)
  assert data["temperature"].dims == ("time", "depth")
  assert data["battery"].dims == ("time",)  # variables on time only are fine
  assert data["depth"].values.tolist() == [2.0, 4.0]


def test_profile_needs_one_depth_variable(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0], [[1.0]])
  with pytest.raises(DataError, match=r"exactly one coordinate variable on its depth dimension, e.g. depth\(depth\), the dataset has 0"):
    read_file(path, [TIME, PROFILE_TEMPERATURE], TSP)

  pressure = DEPTH.model_copy(update={"name": "pressure"})
  with pytest.raises(DataError, match="the dataset has 2: depth, pressure"):
    read_file(path, [*PROFILE_VARIABLES, pressure], TSP)


def test_profile_depth_that_varies_over_time_fails(tmp_path):
  # depth(time, sensor): measured, e.g. by pressure sensors on a mooring line that moves
  ds = xr.Dataset(
    {
      "temp": (("time", "sensor"), np.array([[1.0, 2.0]]), {"units": "degC"}),
      "depth": (("time", "sensor"), np.array([[1.2, 2.1]]), {"units": "m"}),
    },
    coords={"time": ("time", np.array([NEW_YEAR_2024], dtype="float64"), {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  depth = DEPTH.model_copy(update={"dimensions": ["time", "sensor"]})
  temperature = TEMPERATURE.model_copy(update={"dimensions": ["time", "sensor"]})
  with pytest.raises(DataError, match="exactly one coordinate variable on its depth dimension"):
    read_file(tmp_path / "a.nc", [TIME, depth, temperature], TSP)


def test_profile_variable_on_another_dimension_fails(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0], [[1.0]], spectrum=("wavelength", np.array([1.0, 2.0])))
  spectrum = VariableCommon(name="spectrum", source_name="spectrum", role=VariableRole.data, dimensions=["wavelength"])
  message = r"a.nc: variable 'spectrum' has dimensions \(wavelength\), a timeSeriesProfile needs \(time\) or \(time, depth\)"
  with pytest.raises(DataError, match=message):
    read_file(path, [*PROFILE_VARIABLES, spectrum], TSP)


def test_profile_datasets_cant_be_written_yet(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0])
  with pytest.raises(DataError, match="profile datasets can't be written yet"):
    read_file(path, VARIABLES, FeatureType.profile)
