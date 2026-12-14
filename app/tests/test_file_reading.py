from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
import xarray as xr

from app.enums import FeatureType, VariableRole
from app.file_reading import (
  SAMPLE_DIM,
  DataError,
  axis_variable,
  cast_depth_variable,
  decode_values,
  depth_variable,
  read_cast,
  read_file,
  read_times,
)
from app.schemas.variables import VariableBase, VariableCommon
from app.tests import TEST_PARAMETER_ID

UNIX_UNITS = "seconds since 1970-01-01 00:00:00"
NEW_YEAR_2024 = 1_704_067_200  # 2024-01-01 00:00:00 UTC
HOUR = 3600

TIME = VariableCommon(key="time", source_name="time", role=VariableRole.time, dimensions=["time"])
TEMPERATURE = VariableCommon(
  key="temperature", source_name="temp", role=VariableRole.data, dimensions=["time"], unit="degC", description="Water temperature"
)
VARIABLES = [TIME, TEMPERATURE]
TS = FeatureType.time_series
TSP = FeatureType.time_series_profile

DEPTH = VariableCommon(key="depth", source_name="depth", role=VariableRole.coordinate, dimensions=["depth"], unit="m")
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
  count = VariableCommon(key="count", source_name="count", role=VariableRole.data, dimensions=["time"], decoding={"missing_values": [-9999]})

  ds = read_file(path, [TIME, count], TS)
  assert np.array_equal(ds["count"].values, [3.0, np.nan], equal_nan=True)


def test_renames_the_time_dimension(tmp_path):
  ds = xr.Dataset(
    {"temp": ("t", np.array([1.0, 2.0]), {"units": "degC"})},
    coords={"datetime": ("t", np.array([NEW_YEAR_2024, NEW_YEAR_2024 + 60], dtype="float64"), {"units": UNIX_UNITS})},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  time = VariableCommon(key="time", source_name="datetime", role=VariableRole.time, dimensions=["t"])
  temperature = TEMPERATURE.model_copy(update={"dimensions": ["t"]})

  data = read_file(tmp_path / "a.nc", [time, temperature], TS)
  assert data["temperature"].dims == ("time",)
  assert list(data["time"].values) == [np.datetime64("2024-01-01T00:00:00"), np.datetime64("2024-01-01T00:01:00")]


def test_time_steps_without_a_time_are_left_out(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, np.nan, NEW_YEAR_2024 + 600], [1.0, 2.0, 3.0])
  assert read_file(path, VARIABLES, TS)["temperature"].values.tolist() == [1.0, 3.0]


def at(hours: int) -> np.datetime64:
  return np.datetime64("2024-01-01T00:00:00", "ns") + np.timedelta64(hours, "h")


def test_a_time_range_reads_only_its_time_steps(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024 + i * HOUR for i in range(5)], [0.0, 1.0, 2.0, 3.0, 4.0])
  ds = read_file(path, VARIABLES, TS, at(1), at(3))  # the end is excluded
  assert ds["temperature"].values.tolist() == [1.0, 2.0]
  assert list(ds["time"].values) == [at(1), at(2)]
  assert np.array_equal(read_times(path, VARIABLES, TS, at(1), at(3)), ds["time"].values)


def test_a_time_range_in_a_file_with_unsorted_times(tmp_path):
  # the rows read span 1 h to 2 h, and the ones outside the range between them are left out. The file's order is kept
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024 + hour * HOUR for hour in [0, 2, 9, np.nan, 1, 5]], [0.0, 2.0, 9.0, 99.0, 1.0, 5.0])
  ds = read_file(path, VARIABLES, TS, at(1), at(3))
  assert ds["temperature"].values.tolist() == [2.0, 1.0]
  assert np.array_equal(read_times(path, VARIABLES, TS, at(1), at(3)), [at(2), at(1)])


def test_a_time_range_without_time_steps_reads_none(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + HOUR], [1.0, 2.0])
  assert read_file(path, VARIABLES, TS, at(5), at(6)).sizes["time"] == 0
  assert len(read_times(path, VARIABLES, TS, at(5), at(6))) == 0


def test_a_time_range_on_a_profile(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024 + i * HOUR for i in range(3)], [1.0, 2.0], [[1, 2], [3, 4], [5, 6]], depth_first=True)
  ds = read_file(path, PROFILE_VARIABLES, TSP, at(1), None)
  assert ds["temperature"].dims == ("time", "depth")
  assert ds["temperature"].values.tolist() == [[3.0, 4.0], [5.0, 6.0]]


def test_other_calendars_are_converted(tmp_path):
  path = netcdf(tmp_path / "a.nc", [0, 1], [1.0, 2.0], time_attrs={"units": "days since 2024-02-28", "calendar": "noleap"})
  times = read_file(path, VARIABLES, TS)["time"].values
  assert times.dtype == np.dtype("datetime64[ns]")
  assert list(times) == [np.datetime64("2024-02-28"), np.datetime64("2024-03-01")]  # a noleap year has no 29 February


def test_variable_not_on_the_time_dimension_fails(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0], offset=("depth", np.array([1.0, 2.0])))
  offset = VariableCommon(key="offset", source_name="offset", role=VariableRole.data, dimensions=["depth"])
  with pytest.raises(DataError, match=r"a.nc: variable 'offset' has dimensions \(depth\), a timeSeries needs \(time\)"):
    read_file(path, [*VARIABLES, offset], TS)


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
    decoded = decode_values(raw.variables["depth"], depth)
  assert np.array_equal(decoded, [1.0, np.nan, 10.0, np.nan], equal_nan=True)
  assert np.array_equal(decoded, read_file(tmp_path / "b.nc", variables, TSP)["depth"].values, equal_nan=True)


def test_profile_renames_the_dimensions(tmp_path):
  ds = xr.Dataset(
    {"T": (("t", "z"), np.array([[1.0, 2.0]]), {"units": "degC"}), "battery": ("t", np.array([12.5]))},
    coords={"datetime": ("t", np.array([NEW_YEAR_2024], dtype="float64"), {"units": UNIX_UNITS}), "Z": ("z", np.array([2.0, 4.0]))},
  )
  ds.to_netcdf(tmp_path / "a.nc")
  variables = [
    VariableCommon(key="time", source_name="datetime", role=VariableRole.time, dimensions=["t"]),
    VariableCommon(key="depth", source_name="Z", role=VariableRole.coordinate, dimensions=["z"]),
    VariableCommon(key="temperature", source_name="T", role=VariableRole.data, dimensions=["t", "z"]),
    VariableCommon(key="battery", source_name="battery", role=VariableRole.data, dimensions=["t"]),
  ]

  data = read_file(tmp_path / "a.nc", variables, TSP)
  assert data["temperature"].dims == ("time", "depth")
  assert data["battery"].dims == ("time",)  # variables on time only are fine
  assert data["depth"].values.tolist() == [2.0, 4.0]


def test_profile_needs_one_depth_variable(tmp_path):
  path = profile_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0], [[1.0]])
  with pytest.raises(DataError, match=r"exactly one coordinate variable on its depth dimension, e.g. depth\(depth\), the dataset has 0"):
    read_file(path, [TIME, PROFILE_TEMPERATURE], TSP)

  pressure = DEPTH.model_copy(update={"key": "pressure"})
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
  spectrum = VariableCommon(key="spectrum", source_name="spectrum", role=VariableRole.data, dimensions=["wavelength"])
  message = r"a.nc: variable 'spectrum' has dimensions \(wavelength\), a timeSeriesProfile needs \(time\) or \(time, depth\)"
  with pytest.raises(DataError, match=message):
    read_file(path, [*PROFILE_VARIABLES, spectrum], TSP)


def test_profile_datasets_cant_be_written_yet(tmp_path):
  path = netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [1.0])
  with pytest.raises(DataError, match="profile datasets can't be written yet"):
    read_file(path, VARIABLES, FeatureType.profile)


# a timeSeries with an axis that isn't vertical, e.g. the wavelength of spectra

WAVELENGTH = VariableCommon(key="wavelength", source_name="wavelength", role=VariableRole.coordinate, dimensions=["wavelength"], unit="nm")
RSR = VariableCommon(key="rsr", source_name="rsr", role=VariableRole.data, dimensions=["wavelength", "time"], unit="1/sr")
SPECTRAL_VARIABLES = [TIME, WAVELENGTH, RSR]


def spectral_netcdf(path: Path, times, wavelengths, values, **extra) -> Path:
  """A file with rsr(wavelength, time), as the WISP station writes them. `values` are on (time, wavelength)."""
  ds = xr.Dataset(
    {"rsr": (("wavelength", "time"), np.asarray(values, dtype="float64").T, {"units": "1/sr"}), **extra},
    coords={
      "time": ("time", np.asarray(times, dtype="float64"), {"units": UNIX_UNITS}),
      "wavelength": ("wavelength", np.asarray(wavelengths, dtype="float64"), {"units": "nm"}),
    },
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


def test_spectra_are_read_on_time_and_wavelength(tmp_path):
  ed = ("time", np.array([0.0, 1.0]))  # a sensor setting on time only
  path = spectral_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + 900], [400.0, 401.0, 402.0], [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], ed=ed)
  variables = [*SPECTRAL_VARIABLES, VariableCommon(key="ed", source_name="ed", role=VariableRole.data, dimensions=["time"])]

  ds = read_file(path, variables, TS)
  assert ds["rsr"].dims == ("time", "wavelength")  # rsr(wavelength, time) is transposed
  assert ds["rsr"].values.tolist() == [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
  assert ds["wavelength"].values.tolist() == [400.0, 401.0, 402.0]
  assert ds["wavelength"].attrs == {"units": "nm"}
  assert ds["ed"].dims == ("time",)


def test_a_time_series_axis_isnt_vertical():
  assert axis_variable(VARIABLES, TS) is None  # a timeSeries without an axis
  assert axis_variable(SPECTRAL_VARIABLES, TS) is WAVELENGTH
  assert depth_variable(SPECTRAL_VARIABLES, TS) is None  # so it gives no depth extents and isn't selected with a depth range
  assert axis_variable(PROFILE_VARIABLES, TSP) is depth_variable(PROFILE_VARIABLES, TSP) is DEPTH


def test_a_time_series_has_at_most_one_axis(tmp_path):
  path = spectral_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [400.0], [[1.0]])
  band = WAVELENGTH.model_copy(update={"key": "band", "source_name": "band", "dimensions": ["band"]})
  with pytest.raises(
    DataError, match=r"a timeSeries can have at most one coordinate variable on a dimension other than time, .* has 2: wavelength, band"
  ):
    read_file(path, [*SPECTRAL_VARIABLES, band], TS)


def test_a_time_series_axis_on_time_fails(tmp_path):
  path = spectral_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [400.0], [[1.0]], band=(("wavelength", "time"), np.array([[1.0]])))
  band = WAVELENGTH.model_copy(update={"key": "band", "source_name": "band"})  # declared on (wavelength), but 2-D in the file
  with pytest.raises(DataError, match=r"a.nc: axis variable 'band' has dimensions \(wavelength, time\), a timeSeries needs one other than time"):
    read_file(path, [TIME, band, RSR], TS)


# a profile: one cast per file, every variable on one sample dimension, as in datasets 674 and 667
DEPTH_PARAMETER = 2
PRESSURE_PARAMETER = 18
CAST_TIME = VariableBase(key="time", source_name="time", role=VariableRole.time, dimensions=["time"], parameter_id=1)
CAST_DEPTH = VariableBase(key="depth", source_name="depth", role=VariableRole.coordinate, dimensions=["time"], unit="m", parameter_id=DEPTH_PARAMETER)
CAST_PRESSURE = VariableBase(
  key="pressure", source_name="Press", role=VariableRole.coordinate, dimensions=["time"], unit="dbar", parameter_id=PRESSURE_PARAMETER
)
CAST_TEMPERATURE = VariableBase(key="temperature", source_name="Temp", role=VariableRole.data, dimensions=["time"], unit="degC", parameter_id=5)
CAST_VARIABLES = [CAST_TIME, CAST_DEPTH, CAST_PRESSURE, CAST_TEMPERATURE]


def cast_netcdf(path: Path, times, depths, temps, attrs: dict | None = None, **extra) -> Path:
  depths = np.asarray(depths, dtype="float64")
  ds = xr.Dataset(
    {
      "Temp": ("time", np.asarray(temps, dtype="float64"), {"units": "degC"}),
      "depth": ("time", depths, {"units": "m"}),
      "Press": ("time", depths * 1.01, {"units": "dbar"}),
      **extra,
    },
    coords={"time": ("time", np.asarray(times, dtype="float64"), {"units": UNIX_UNITS})},
    attrs=attrs or {},
  )
  ds.to_netcdf(path=path, engine="netcdf4", format="NETCDF4")
  return path


def test_cast_keeps_its_samples_in_the_files_order(tmp_path):
  # a soak at the surface without depth, down to 1.5 m and up again; one sample without a time
  times = [NEW_YEAR_2024 + 10, NEW_YEAR_2024 + 11, np.nan, NEW_YEAR_2024 + 13, NEW_YEAR_2024 + 14]
  path = cast_netcdf(tmp_path / "a.nc", times, [np.nan, 0.5, 1.5, 1.0, 0.5], [8.0, 7.9, 6.0, 6.5, 7.8])

  cast = read_cast(path, CAST_VARIABLES)
  assert cast.time == np.datetime64("2024-01-01T00:00:10", "ns")
  assert list(cast.samples.data_vars) == ["time", "depth", "pressure", "temperature"]
  assert all(var.dims == (SAMPLE_DIM,) for var in cast.samples.data_vars.values())
  assert np.array_equal(cast.samples["depth"].values, [np.nan, 0.5, 1.5, 1.0, 0.5], equal_nan=True)
  assert np.allclose(cast.samples["pressure"].values, [np.nan, 0.505, 1.515, 1.01, 0.505], equal_nan=True)
  assert cast.samples["temperature"].values.tolist() == [8.0, 7.9, 6.0, 6.5, 7.8]
  assert np.isnat(cast.samples["time"].values[2])
  assert cast.samples["time"].values[4] == np.datetime64("2024-01-01T00:00:14", "ns")
  assert cast.samples["temperature"].attrs == {"units": "degC"}


def test_cast_time_is_its_earliest_sample_time(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024 + 5, NEW_YEAR_2024, NEW_YEAR_2024 + 9], [0.5, 1.0, 1.5], [1.0, 2.0, 3.0])
  assert read_cast(path, CAST_VARIABLES).time == np.datetime64("2024-01-01T00:00:00", "ns")


def test_cast_without_a_valid_time_fails(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [np.nan, np.nan], [0.5, 1.0], [1.0, 2.0])
  with pytest.raises(DataError, match="has no valid time"):
    read_cast(path, CAST_VARIABLES)


def test_cast_applies_decoding(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + 1], [-9999.0, 1.0], [-9999.0, 2.0])
  decoded = {"decoding": {"missing_values": [-9999]}}
  variables = [CAST_TIME, CAST_DEPTH.model_copy(update=decoded), CAST_PRESSURE, CAST_TEMPERATURE.model_copy(update=decoded)]

  samples = read_cast(path, variables).samples
  assert np.array_equal(samples["depth"].values, [np.nan, 1.0], equal_nan=True)
  assert np.array_equal(samples["temperature"].values, [np.nan, 2.0], equal_nan=True)


def test_cast_location_from_global_attributes(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [0.5], [1.0], attrs={"latitude": 46.49, "longitude": 6.67})
  cast = read_cast(path, CAST_VARIABLES)
  assert (cast.latitude, cast.longitude) == (46.49, 6.67)


def test_cast_location_from_scalar_variables(tmp_path):
  lat, lon = ((), 46.5, {"units": "degrees_north"}), ((), 6.6, {"units": "degrees_east"})
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [0.5], [1.0], attrs={"latitude": 1.0, "longitude": 1.0}, lat=lat, lon=lon)
  cast = read_cast(path, CAST_VARIABLES)
  assert (cast.latitude, cast.longitude) == (46.5, 6.6)


def test_cast_without_a_full_location_has_none(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024], [0.5], [1.0], attrs={"latitude": 46.49})
  cast = read_cast(path, CAST_VARIABLES)
  assert (cast.latitude, cast.longitude) == (None, None)


def test_cast_variable_on_another_dimension_fails(tmp_path):
  path = cast_netcdf(tmp_path / "a.nc", [NEW_YEAR_2024, NEW_YEAR_2024 + 1], [0.5, 1.0], [1.0, 2.0], spectrum=("band", [1.0, 2.0, 3.0]))
  spectrum = VariableBase(parameter_id=TEST_PARAMETER_ID, key="spectrum", source_name="spectrum", role=VariableRole.data, dimensions=["time"])
  with pytest.raises(DataError, match=r"variable 'spectrum' has dimensions \(band\), a profile needs \(time\)"):
    read_cast(path, [*CAST_VARIABLES, spectrum])


def test_cast_depth_variable_is_the_coordinate_with_the_depth_parameter():
  assert cast_depth_variable(CAST_VARIABLES, DEPTH_PARAMETER) is CAST_DEPTH


@pytest.mark.parametrize(
  ("variables", "message"),
  [
    ([CAST_TIME, CAST_PRESSURE, CAST_TEMPERATURE], "exactly one coordinate variable with the parameter depth, the dataset has 0"),
    (
      [*CAST_VARIABLES, CAST_DEPTH.model_copy(update={"key": "depth2", "source_name": "depth2"})],
      "exactly one coordinate variable with the parameter depth, the dataset has 2: depth, depth2",
    ),
    (
      [*CAST_VARIABLES, CAST_TEMPERATURE.model_copy(update={"key": "grid", "dimensions": ["time", "depth"]})],
      r"every variable is on the time variable's dimension \(time\), these aren't: grid",
    ),
    ([CAST_TIME.model_copy(update={"dimensions": ["time", "depth"]}), CAST_DEPTH], r"time variable 'time' has dimensions \(time, depth\)"),
    (
      [*CAST_VARIABLES, CAST_TEMPERATURE.model_copy(update={"key": "latitude"})],
      "the names profile_time, latitude, longitude, row_size are kept for the casts' own values, rename: latitude",
    ),
  ],
)
def test_variables_that_dont_fit_a_profile(variables, message):
  with pytest.raises(DataError, match=message):
    cast_depth_variable(variables, DEPTH_PARAMETER)


def test_depth_coordinate_needs_the_depth_parameter_to_exist():
  with pytest.raises(DataError, match="the dataset has 0"):
    cast_depth_variable(CAST_VARIABLES, None)
