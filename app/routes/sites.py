from typing import Annotated

from fastapi import APIRouter, Body, Query
from sqlalchemy import func, update
from sqlmodel import col, select

from app.auth import OWNER_RESPONSES, REQUIRE_OWNER, REQUIRE_USER, USER_RESPONSES
from app.database import SessionDep
from app.errors import ApiError, ErrorResponse, not_found
from app.geometry import bounds
from app.models import Collection, Dataset, Site, SiteType
from app.openapi import PUBLIC_TAG
from app.params import Bbox, parse_bbox
from app.references import Reference, check_references
from app.schemas import SiteCreate, SiteRead, SiteTypeBase, SiteUpdate

router = APIRouter(prefix="/sites", tags=["Sites"])

REFERENCES: dict[str, Reference] = {
  "type": Reference("Site type", SiteType, SiteTypeBase),
}

RIVER = {
  "name": "Rhône at Porte du Scex",
  "type": "river",
  "geometry": {"type": "Point", "coordinates": [6.8893, 46.3489]},
  "properties": {"catchment_area_km2": 5244},
}


@router.get("", response_model=list[SiteRead], summary="List sites", tags=[PUBLIC_TAG])
async def list_sites(
  session: SessionDep,
  type: Annotated[str | None, Query(description="Only sites of this type (a value from the `site_types` vocabulary).", examples=["lake"])] = None,
  q: Annotated[str | None, Query(min_length=1, description="Text to search for in the name, case-insensitive.", examples=["geneva"])] = None,
  bbox: Bbox = None,
):
  """
  Lists sites, sorted by name.

  `bbox` keeps the sites whose geometry overlaps the box. Sites without a geometry are left out.

  **Access:** public.
  """
  query = select(Site)
  if type is not None:
    query = query.where(Site.type == type)
  if q:
    query = query.where(col(Site.name).icontains(q, autoescape=True))
  if bbox:
    min_lon, min_lat, max_lon, max_lat = parse_bbox(bbox)
    query = query.where(col(Site.lon_max) >= min_lon, col(Site.lon_min) <= max_lon, col(Site.lat_max) >= min_lat, col(Site.lat_min) <= max_lat)

  query = query.order_by(func.lower(Site.name), col(Site.id))  # by ID too, to make the sort stable
  return (await session.exec(query)).all()


@router.post(
  "",
  response_model=SiteRead,
  status_code=201,
  summary="Create a site",
  dependencies=REQUIRE_USER,
  responses={
    **USER_RESPONSES,
    422: {"model": ErrorResponse, "description": "The site is invalid, e.g. its type isn't in the `site_types` vocabulary."},
  },
)
async def create_site(
  data: Annotated[SiteCreate, Body(openapi_examples={"river": {"summary": "A river station", "value": RIVER}})], session: SessionDep
):
  """
  Creates a site. The ID is always assigned automatically: an `id` in the body is ignored.

  **Access:** user, because a new dataset may need a new site.
  """
  await check_references(session, data, REFERENCES)
  site = Site.model_validate(data)
  set_bounds(site)

  session.add(site)
  await session.commit()
  await session.refresh(site)
  return site


@router.get(
  "/{site_id}",
  response_model=SiteRead,
  summary="Get a site",
  tags=[PUBLIC_TAG],
  responses={404: {"model": ErrorResponse, "description": "The resource doesn't exist."}},
)
async def get_site(site_id: int, session: SessionDep):
  """
  Returns a site. Its datasets are listed by `GET /datasets?site_id=`.

  **Access:** public.
  """
  site = await session.get(Site, site_id)
  if site is None:
    raise not_found("Site", site_id)
  return site


@router.patch(
  "/{site_id}",
  response_model=SiteRead,
  summary="Update a site",
  dependencies=REQUIRE_OWNER,
  responses={
    **OWNER_RESPONSES,
    404: {"model": ErrorResponse, "description": "The site doesn't exist."},
    422: {"model": ErrorResponse, "description": "The change is invalid, e.g. a type that isn't in the `site_types` vocabulary."},
  },
)
async def update_site(
  site_id: int,
  data: Annotated[
    SiteUpdate,
    Body(
      openapi_examples={
        "properties": {"summary": "Replace the properties", "value": {"properties": {"elevation_m": 372, "max_depth_m": 309, "morphology": True}}}
      }
    ),
  ],
  session: SessionDep,
):
  """
  Only the fields sent are changed. `properties` is replaced as a whole. Increases the `version` of the site's datasets, since their metadata includes the site.

  **Access:** owner.
  """
  site = await session.get(Site, site_id)
  if site is None:
    raise not_found("Site", site_id)
  await check_references(session, data, REFERENCES)

  changes = data.model_dump(exclude_unset=True)
  changed = {field: value for field, value in changes.items() if getattr(site, field) != value}
  if changed:
    site.sqlmodel_update(changed)
    set_bounds(site)
    session.add(site)
    await session.exec(update(Dataset).where(col(Dataset.site_id) == site_id).values(version=Dataset.version + 1))  # type: ignore[call-overload]
    await session.commit()
    await session.refresh(site)

  return site


@router.delete(
  "/{site_id}",
  status_code=204,
  summary="Delete a site",
  dependencies=REQUIRE_OWNER,
  responses={
    **OWNER_RESPONSES,
    204: {"description": "The site was deleted."},
    404: {"model": ErrorResponse, "description": "The site doesn't exist."},
    409: {
      "model": ErrorResponse,
      "description": "Datasets or collections still refer to the site.",
      "content": {"application/json": {"example": {"detail": "Site 1 is used by 37 datasets and 1 collection", "code": "in_use"}}},
    },
  },
)
async def delete_site(site_id: int, session: SessionDep):
  """
  Deletes a site that no dataset or collection refers to.

  **Access:** owner
  """
  # Locked, so no dataset or collection can start to refer to it between the check and the delete
  site = await session.get(Site, site_id, with_for_update=True)
  if site is None:
    raise not_found("Site", site_id)

  datasets = (await session.exec(select(func.count()).select_from(Dataset).where(col(Dataset.site_id) == site_id))).one()
  collections = (await session.exec(select(func.count()).select_from(Collection).where(col(Collection.site_id) == site_id))).one()
  if datasets or collections:
    users = [count_of(datasets, "dataset"), count_of(collections, "collection")]
    raise ApiError(409, "in_use", f"Site {site_id} is used by {' and '.join(user for user in users if user)}")

  await session.delete(site)
  await session.commit()


def set_bounds(site: Site) -> None:
  """Keeps the bounding box used by `?bbox=` in sync with the geometry."""
  site.lon_min, site.lat_min, site.lon_max, site.lat_max = bounds(site.geometry) or (None, None, None, None)


def count_of(count: int, noun: str) -> str:
  """E.g. `1 collection` or `37 datasets`, or an empty string for none."""
  if not count:
    return ""
  return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
