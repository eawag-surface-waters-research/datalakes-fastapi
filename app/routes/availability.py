from datetime import UTC, datetime, time, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Response
from sqlmodel import col, func, select

from app.database import SessionDep
from app.enums import DatasetKind, DatasetStatus, FeatureType, VariableRole
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Coverage, Dataset, Site, Variable
from app.openapi import PUBLIC_TAG
from app.params import Bbox, End, Expand, Start, parse_bbox, parse_time_range
from app.references import Reference, expand_references
from app.routes.data import IfNoneMatch, etag_matches
from app.schemas import SiteRead
from app.schemas.coverage import AvailabilityInterval, AvailabilityRead, DatasetAvailabilityRead

router = APIRouter(tags=["Availability"])

REFERENCES: dict[str, Reference] = {"site_id": Reference("Site", Site, SiteRead)}

AvailabilityVariable = Annotated[str, Query(description="The data variable, by key. Flags have no availability.", examples=["temperature"])]
AvailabilityMask = Annotated[
  bool,
  Query(
    description="Leave out the values flagged as bad: those where one of their flag variables isn't 0. A missing flag keeps the value. With `false`, flagged values count as valid."
  ),
]

AVAILABILITY_EXAMPLE = {
  "dataset_id": 123,
  "version": 14,
  "feature_type": "timeSeriesProfile",
  "variable": "temperature",
  "intervals": [
    {"start": "2019-03-07T00:00:00Z", "end": "2021-07-14T09:20:00Z"},
    {"start": "2021-08-02T11:00:00Z", "end": "2024-10-29T23:50:00Z"},
  ],
  "days": None,
}


@router.get(
  "/datasets/{dataset_id}/availability",
  response_model=AvailabilityRead,
  summary="When a dataset has data for a variable",
  tags=[PUBLIC_TAG],
  responses={
    200: {
      "description": "The availability. The dataset's version is also in the `ETag` header.",
      "content": {"application/json": {"example": AVAILABILITY_EXAMPLE}},
    },
    304: {"description": "The dataset hasn't changed since the `ETag` sent in `If-None-Match`. No body."},
    400: {"model": ErrorResponse, "description": "A data variable the dataset doesn't have, or `start` is after `end`."},
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist, has no data yet, or is a link dataset."},
  },
)
async def get_availability(
  dataset_id: int,
  session: SessionDep,
  response: Response,
  variable: AvailabilityVariable,
  start: Start = None,
  end: End = None,
  mask: AvailabilityMask = True,
  if_none_match: IfNoneMatch = None,
):
  """
  Returns when one variable of the dataset has valid data.
  It's computed while the data is built, so it answers without reading the data. The shape depends on the dataset's `feature_type`:

  - **`timeSeries` and `timeSeriesProfile`:** `intervals`, the periods with valid data. A time counts when the variable has a valid
    value there, at any depth. An interval ends at a gap: a step between two valid values that is longer than 3 times the median of
    the 10 steps before and the 10 steps after it. A few missing values don't split an interval, and neither does a change of sampling rate.
  - **`profile`:** `days`, the days (UTC) with at least one cast with a valid value of the variable.

  With `start` and `end`, only the intervals or days that overlap the range are returned.

  By default (`mask=true`), the values flagged as bad don't count as valid. With `mask=false`, they do.

  - **Drafts:** work like any other dataset.
  - **Link datasets** have no data here (404 with code `link_dataset`).

  **Access:** public.
  """
  dataset = await session.get(Dataset, dataset_id)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.kind == DatasetKind.link:
    raise ApiError(404, "link_dataset", f"Dataset {dataset_id} is a link dataset. Its data is at {dataset.external_url}")
  start_time, end_time = parse_time_range(start, end)
  if dataset.snapshot_id is None or dataset.feature_type is None:
    raise ApiError(404, "no_data", f"Dataset {dataset_id} has no data yet. Sync it first.")

  query = select(Variable).where(Variable.dataset_id == dataset_id, Variable.role == VariableRole.data).order_by(col(Variable.id))
  data_variables = (await session.exec(query)).all()
  selected = next((data_variable for data_variable in data_variables if data_variable.key == variable), None)
  if selected is None:
    keys = ", ".join(data_variable.key for data_variable in data_variables) or "none"
    raise ApiError(400, "unknown_variable", f"Dataset {dataset_id} has no data variable '{variable}'. Data variables: {keys}")

  etag = f'"{dataset_id}-v{dataset.version}"'
  if etag_matches(if_none_match, etag):
    return Response(status_code=304, headers={"ETag": etag})
  response.headers["ETag"] = etag

  profile = dataset.feature_type == FeatureType.profile
  if profile:
    # the days that overlap the range: the casts from the start of `start`'s day to the end of `end`'s day
    start_time = None if start_time is None else datetime.combine(start_time.astimezone(UTC).date(), time.min, UTC)
    end_time = None if end_time is None else datetime.combine(end_time.astimezone(UTC).date() + timedelta(days=1), time.min, UTC)

  query = select(Coverage.start, Coverage.end).where(Coverage.variable_id == selected.id, Coverage.masked == mask)
  if start_time is not None:
    query = query.where(col(Coverage.end) >= start_time)
  if end_time is not None:
    query = query.where(col(Coverage.start) < end_time) if profile else query.where(col(Coverage.start) <= end_time)
  rows = (await session.exec(query.order_by(col(Coverage.start)))).all()

  body = AvailabilityRead(
    dataset_id=dataset_id, version=dataset.version, feature_type=dataset.feature_type, variable=variable, intervals=None, days=None
  )
  if profile:
    body.days = sorted({cast.astimezone(UTC).date() for cast, _ in rows})
  else:
    body.intervals = [
      AvailabilityInterval(start=max(row_start, start_time) if start_time else row_start, end=min(row_end, end_time) if end_time else row_end)
      for row_start, row_end in rows
    ]
  return body


@router.get(
  "/availability",
  response_model=list[DatasetAvailabilityRead],
  response_model_exclude_unset=True,  # leaves out `site` unless it's expanded
  summary="Which datasets have data in a period and area",
  tags=[PUBLIC_TAG],
  responses={400: {"model": ErrorResponse, "description": "The request makes no sense, e.g. `start` is after `end`."}},
)
async def search_availability(
  session: SessionDep,
  start: Annotated[str, Query(description="Start of the period, inclusive. A date or a full ISO 8601 timestamp.", examples=["2023-01-01"])],
  end: Annotated[
    str, Query(description="End of the period, inclusive. A date (the whole day) or a full ISO 8601 timestamp.", examples=["2023-12-31"])
  ],
  bbox: Bbox = None,
  site_id: Annotated[int | None, Query(description="Only datasets at this site.", examples=[1])] = None,
  parameter: Annotated[
    int | None,
    Query(description="Only datasets measuring this parameter, and only the variables measuring it count towards `first` and `last`.", examples=[5]),
  ] = None,
  mask: AvailabilityMask = True,
  expand: Expand = True,
):
  """
  Lists the published datasets with valid data between `start` and `end`, by title, with their first and last valid value in the
  period. For `timeSeries` and `timeSeriesProfile` that's a value inside one of their intervals, for `profile` a cast (see
  `GET /datasets/{dataset_id}/availability`).

  By default (`mask=true`), the values flagged as bad don't count as valid. With `mask=false`, they do.

  Drafts and link datasets are left out.

  Each dataset has its `site` in full, unless `expand=false`.

  **Access:** public.
  """
  start_time, end_time = parse_time_range(start, end)
  assert start_time is not None and end_time is not None  # both are required

  first_value = func.min(func.greatest(Coverage.start, start_time))  # the intervals are cut to the period
  last_value = func.max(func.least(Coverage.end, end_time))
  query = (
    select(Dataset.id, Dataset.title, Dataset.feature_type, Dataset.site_id, Dataset.latitude, Dataset.longitude, first_value, last_value)
    .select_from(Coverage)
    .join(Dataset, col(Dataset.id) == col(Coverage.dataset_id))
    .where(Dataset.status == DatasetStatus.published, Coverage.masked == mask, col(Coverage.end) >= start_time, col(Coverage.start) <= end_time)
  )

  if parameter is not None:
    query = query.join(Variable, col(Variable.id) == col(Coverage.variable_id)).where(Variable.parameter_id == parameter)
  if site_id is not None:
    query = query.where(Dataset.site_id == site_id)
  if bbox:
    min_lon, min_lat, max_lon, max_lat = parse_bbox(bbox)
    query = query.where(col(Dataset.longitude).between(min_lon, max_lon), col(Dataset.latitude).between(min_lat, max_lat))

  query = query.group_by(col(Dataset.id)).order_by(func.lower(Dataset.title).nulls_last(), col(Dataset.id))

  datasets = [
    DatasetAvailabilityRead(
      dataset_id=dataset_id, title=title, feature_type=feature_type, site_id=site, latitude=latitude, longitude=longitude, first=first, last=last
    )
    for dataset_id, title, feature_type, site, latitude, longitude, first, last in (await session.exec(query)).all()
  ]

  if expand:
    await expand_references(session, datasets, REFERENCES)
  return datasets
