from dataclasses import asdict

from fastapi import APIRouter, Response

from app.database import SessionDep
from app.enums import DatasetKind, FeatureType
from app.errors import ApiError, ErrorResponse, not_found
from app.inspection import utc_datetime
from app.models import Dataset
from app.openapi import PUBLIC_TAG
from app.params import After, Before, End, Nearest, Start, parse_cast_selection
from app.reading import in_read_pool, read_casts, select_casts
from app.repos import snapshot_store
from app.routes.data import IfNoneMatch, cast_coordinate, cast_depths, etag_matches
from app.schemas.data import ProfileRead

router = APIRouter(tags=["Data"])

PROFILES_EXAMPLE = [
  {
    "time": "2024-05-14T08:32:00Z",
    "latitude": 46.4525,
    "longitude": 6.589,
    "depth_min": 0.5,
    "depth_max": 305.0,
    "levels": 610,
  },
  {
    "time": "2024-06-11T09:05:00Z",
    "latitude": 46.4526,
    "longitude": 6.5891,
    "depth_min": 0.5,
    "depth_max": 302.5,
    "levels": 605,
  },
]


@router.get(
  "/datasets/{dataset_id}/profiles",
  response_model=list[ProfileRead],
  summary="List the casts of a profile dataset",
  tags=[PUBLIC_TAG],
  responses={
    200: {
      "description": "The casts, oldest first. The dataset's version is also in the `ETag` header.",
      "content": {"application/json": {"example": PROFILES_EXAMPLE}},
    },
    304: {"description": "The dataset hasn't changed since the `ETag` sent in `If-None-Match`. No body."},
    400: {
      "model": ErrorResponse,
      "description": "The dataset isn't a profile dataset, `start` is after `end`, or the selection is contradictory.",
    },
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist, has no data yet, or is a link dataset."},
  },
)
async def list_profiles(
  dataset_id: int,
  session: SessionDep,
  response: Response,
  start: Start = None,
  end: End = None,
  nearest: Nearest = None,
  before: Before = None,
  after: After = None,
  if_none_match: IfNoneMatch = None,
):
  """
  Lists the casts of a `profile` dataset, oldest first, with each cast's time, position and depth range.

  A cast's `time` is the time of its earliest sample. Its `latitude` and `longitude` are its file's, or else the dataset's. With `start` and `end`, the list has the casts whose time is in that range.

  To find a single cast, send `nearest`, `before` or `after` instead of `start` and `end`. The list then has the one cast closest
  to a date, or the cast just before or after a given time. An empty list means there is no such cast.

  Other feature types have no casts (400 with code `not_profile_dataset`).

  **Access:** public.
  """
  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.kind == DatasetKind.link:
    raise ApiError(404, "link_dataset", f"Dataset {dataset_id} is a link dataset. Its data is at {dataset.external_url}")
  if dataset.feature_type != FeatureType.profile:
    raise ApiError(400, "not_profile_dataset", f"Dataset {dataset_id} is a {dataset.feature_type} dataset and has no casts. Use the data endpoint.")
  selection = parse_cast_selection(start, end, nearest, before, after)
  if dataset.snapshot_id is None:
    raise ApiError(404, "no_data", f"Dataset {dataset_id} has no data yet. Sync it first.")

  etag = f'"{dataset_id}-v{dataset.version}"'
  if etag_matches(if_none_match, etag):
    return Response(status_code=304, headers={"ETag": etag})
  response.headers["ETag"] = etag

  casts = await in_read_pool(read_casts, snapshot_store(dataset_id, dataset.snapshot_id))
  selected = select_casts(casts.times, **asdict(selection))
  times = [utc_datetime(time) for time in casts.times[selected]]
  depths = await cast_depths(session, dataset_id, times)

  return [
    ProfileRead(
      time=time,
      latitude=cast_coordinate(latitude, dataset.latitude),
      longitude=cast_coordinate(longitude, dataset.longitude),
      depth_min=depths.get(time, (None, None))[0],
      depth_max=depths.get(time, (None, None))[1],
      levels=int(size),
    )
    for time, latitude, longitude, size in zip(times, casts.latitudes[selected], casts.longitudes[selected], casts.sizes[selected], strict=True)
  ]
