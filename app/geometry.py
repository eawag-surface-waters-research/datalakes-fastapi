from typing import Any

"""
Checks for GeoJSON geometries in WGS 84, and their bounding boxes
"""

# How deeply the positions are nested in `coordinates` for each type: a Point's coordinates are one position
POSITION_DEPTH = {"Point": 0, "MultiPoint": 1, "LineString": 1, "MultiLineString": 2, "Polygon": 2, "MultiPolygon": 3}

Bounds = tuple[float, float, float, float]  # lon_min, lat_min, lon_max, lat_max


def check_geometry(geometry: dict[str, Any]) -> None:
  """Raises ValueError if `geometry` isn't a GeoJSON geometry of a type in `POSITION_DEPTH`, with valid longitudes and latitudes."""
  geometry_type = geometry.get("type")
  if geometry_type not in POSITION_DEPTH:
    raise ValueError(f"type must be one of {', '.join(POSITION_DEPTH)}")
  if "coordinates" not in geometry:
    raise ValueError("coordinates are missing")

  positions = list(iter_positions(geometry["coordinates"], POSITION_DEPTH[geometry_type]))
  if not positions:
    raise ValueError("coordinates are empty")

  for position in positions:
    if not (
      isinstance(position, list)
      and len(position) in (2, 3)  # the third number is the altitude
      and all(isinstance(number, int | float) and not isinstance(number, bool) for number in position)
    ):
      raise ValueError(f"{position} isn't a position [longitude, latitude]")

    if not (-180 <= position[0] <= 180 and -90 <= position[1] <= 90):
      raise ValueError(f"{position} is outside -180 to 180 longitude and -90 to 90 latitude")


def iter_positions(coordinates: Any, depth: int):
  """The positions in `coordinates`, nested `depth` lists deep. Raises ValueError if a level isn't a list."""
  if depth == 0:
    yield coordinates
    return

  if not isinstance(coordinates, list):
    raise ValueError(f"{coordinates} should be a list")  # noqa: TRY004

  for item in coordinates:
    yield from iter_positions(item, depth - 1)


def bounds(geometry: dict[str, Any] | None) -> Bounds | None:
  """The bounding box of a geometry that passed `check_geometry`, or `None` without a geometry."""
  if geometry is None:
    return None

  positions = list(iter_positions(geometry["coordinates"], POSITION_DEPTH[geometry["type"]]))
  longitudes = [position[0] for position in positions]
  latitudes = [position[1] for position in positions]

  return min(longitudes), min(latitudes), max(longitudes), max(latitudes)
