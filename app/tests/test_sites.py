import pytest
from sqlmodel import select

from app.enums import DatasetStatus
from app.models import Collection, Dataset, Site, SiteType

GENEVA = {
  "name": "Lake Geneva",
  "type": "lake",
  "geometry": {"type": "Polygon", "coordinates": [[[6.1, 46.2], [6.85, 46.2], [6.85, 46.5], [6.1, 46.5], [6.1, 46.2]]]},
  "properties": {"elevation_m": 372, "max_depth_m": 309, "morphology": True},
}
RIVER = {
  "name": "Rhône at Porte du Scex",
  "type": "river",
  "geometry": {"type": "Point", "coordinates": [6.8893, 46.3489]},
  "properties": {"catchment_area_km2": 5244},
}


@pytest.fixture(autouse=True)
async def site_types(session):
  session.add_all([SiteType(name="lake"), SiteType(name="river")])
  await session.flush()


async def create(client, data: dict) -> dict:
  response = await client.post("/sites", json=data)
  assert response.status_code == 201, response.json()
  return response.json()


async def test_create_site(client, session):
  body = await create(client, RIVER)
  assert body == {"id": body["id"], **RIVER}
  site = await session.get(Site, body["id"])
  assert (site.lon_min, site.lat_min, site.lon_max, site.lat_max) == (6.8893, 46.3489, 6.8893, 46.3489)


async def test_create_site_with_only_the_required_fields(client):
  body = await create(client, {"name": "Lake Zurich", "type": "lake"})
  assert body["geometry"] is None
  assert body["properties"] == {}


async def test_create_site_ignores_id_and_unknown_fields(client):
  body = await create(client, {**RIVER, "id": 999, "unknown": 1})
  assert body["id"] != 999
  assert "unknown" not in body
  assert (await client.get("/sites/999")).status_code == 404


@pytest.mark.parametrize(
  ("data", "field"),
  [
    ({"type": "lake"}, "name"),
    ({"name": "", "type": "lake"}, "name"),
    ({"name": "Lake Zurich"}, "type"),
    ({**RIVER, "geometry": {"type": "Circle", "coordinates": [6.8, 46.3]}}, "geometry"),
    ({**RIVER, "geometry": {"type": "Point"}}, "geometry"),
    ({**RIVER, "geometry": {"type": "Point", "coordinates": [[6.8, 46.3]]}}, "geometry"),
    ({**RIVER, "geometry": {"type": "Point", "coordinates": [46.3, 186.8]}}, "geometry"),
    ({**RIVER, "geometry": {"type": "Polygon", "coordinates": [[6.1, 46.2], [6.9, 46.2]]}}, "geometry"),
    ({**RIVER, "geometry": {"type": "LineString", "coordinates": []}}, "geometry"),
  ],
)
async def test_create_invalid_site_is_rejected(client, data, field):
  response = await client.post("/sites", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"
  assert response.json()["detail"].startswith(f"{field}: ")


async def test_create_site_with_unknown_type_is_rejected(client):
  response = await client.post("/sites", json={"name": "Lake Zurich", "type": "glacier"})
  assert response.status_code == 422
  assert response.json() == {"detail": "Site type glacier not found", "code": "unknown_reference"}


async def test_get_site(client):
  created = await create(client, GENEVA)
  response = await client.get(f"/sites/{created['id']}")
  assert response.status_code == 200
  assert response.json() == created


async def test_get_unknown_site(client):
  response = await client.get("/sites/999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Site 999 not found", "code": "not_found"}


async def names(client, **params) -> list[str]:
  response = await client.get("/sites", params=params)
  assert response.status_code == 200
  return [site["name"] for site in response.json()]


async def test_list_sites_sorted_by_name(client):
  for name in ("lake Zurich", "Lake Geneva", "Aare"):
    await create(client, {"name": name, "type": "lake"})
  assert await names(client) == ["Aare", "Lake Geneva", "lake Zurich"]  # case-insensitive


async def test_list_sites_by_type_and_text(client):
  await create(client, GENEVA)
  await create(client, RIVER)
  assert await names(client, type="river") == [RIVER["name"]]
  assert await names(client, type="glacier") == []
  assert await names(client, q="GENEVA") == ["Lake Geneva"]  # case-insensitive
  assert await names(client, q="%") == []  # only a literal %, not any text
  assert await names(client, type="lake", q="rhône") == []  # filters combine with AND


async def test_list_sites_by_bbox(client):
  await create(client, GENEVA)
  await create(client, RIVER)
  await create(client, {"name": "No geometry", "type": "lake"})
  assert await names(client, bbox="6.0,46.0,7.0,47.0") == ["Lake Geneva", RIVER["name"]]
  assert await names(client, bbox="6.8,46.4,7.0,47.0") == ["Lake Geneva"]  # overlaps the lake's corner only
  assert await names(client, bbox="6.87,46.3,6.95,46.4") == [RIVER["name"]]
  assert await names(client, bbox="8.0,47.0,9.0,48.0") == []


async def test_list_sites_with_invalid_bbox(client):
  response = await client.get("/sites", params={"bbox": "7.0,46.0,6.0,47.0"})
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_bbox"


async def test_update_site(client, session):
  created = await create(client, GENEVA)
  response = await client.patch(f"/sites/{created['id']}", json={"name": "Lac Léman", "properties": {"max_depth_m": 310}})
  assert response.status_code == 200
  assert response.json() == created | {"name": "Lac Léman", "properties": {"max_depth_m": 310}}  # properties are replaced as a whole
  assert (await client.get(f"/sites/{created['id']}")).json() == response.json()


async def test_update_site_geometry_updates_its_bounds(client, session):
  created = await create(client, GENEVA)
  response = await client.patch(f"/sites/{created['id']}", json={"geometry": RIVER["geometry"]})
  assert response.status_code == 200
  assert await names(client, bbox="6.87,46.3,6.95,46.4") == ["Lake Geneva"]

  await client.patch(f"/sites/{created['id']}", json={"geometry": None})
  site = await session.get(Site, created["id"])
  assert (site.lon_min, site.lat_min, site.lon_max, site.lat_max) == (None, None, None, None)


async def test_update_site_increases_the_version_of_its_datasets(client, session):
  site = await create(client, GENEVA)
  other = await create(client, RIVER)
  at_site = Dataset(title="At the site", site_id=site["id"])
  elsewhere = Dataset(title="Elsewhere", site_id=other["id"])
  session.add_all([at_site, elsewhere])
  await session.commit()

  await client.patch(f"/sites/{site['id']}", json={"name": "Lac Léman"})
  await client.patch(f"/sites/{site['id']}", json={"name": "Lac Léman"})  # no change, no new version
  await session.refresh(at_site)
  await session.refresh(elsewhere)
  assert at_site.version == 2
  assert elsewhere.version == 1


@pytest.mark.parametrize("field", ["name", "type", "properties"])
async def test_update_site_field_cant_be_null(client, field):
  created = await create(client, GENEVA)
  response = await client.patch(f"/sites/{created['id']}", json={field: None})
  assert response.status_code == 422
  assert response.json() == {"detail": f"{field}: Can't be null", "code": "validation_error"}


@pytest.mark.parametrize(
  "data",
  [
    {"name": ""},
    {"geometry": {"type": "Point", "coordinates": [6.8]}},
    {"id": 5},
  ],
)
async def test_invalid_update_is_rejected(client, data):
  created = await create(client, GENEVA)
  response = await client.patch(f"/sites/{created['id']}", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


async def test_update_site_with_unknown_type_is_rejected(client):
  created = await create(client, GENEVA)
  response = await client.patch(f"/sites/{created['id']}", json={"type": "glacier"})
  assert response.status_code == 422
  assert response.json() == {"detail": "Site type glacier not found", "code": "unknown_reference"}


async def test_update_unknown_site(client):
  response = await client.patch("/sites/999", json={"name": "Lake Zurich"})
  assert response.status_code == 404
  assert response.json() == {"detail": "Site 999 not found", "code": "not_found"}


async def test_delete_site(client, session):
  created = await create(client, GENEVA)
  response = await client.delete(f"/sites/{created['id']}")
  assert response.status_code == 204
  assert response.content == b""
  assert (await client.get(f"/sites/{created['id']}")).status_code == 404


async def test_delete_unknown_site(client):
  response = await client.delete("/sites/999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Site 999 not found", "code": "not_found"}


@pytest.mark.parametrize(
  ("datasets", "collections", "detail"),
  [
    (2, 1, "2 datasets and 1 collection"),
    (1, 0, "1 dataset"),
    (0, 2, "2 collections"),
  ],
)
async def test_site_in_use_cant_be_deleted(client, session, datasets, collections, detail):
  site_id = (await create(client, GENEVA))["id"]
  session.add_all([Dataset(title=f"Dataset {i}", site_id=site_id, status=DatasetStatus.draft) for i in range(datasets)])
  session.add_all([Collection(slug=f"collection-{i}", name=f"Collection {i}", site_id=site_id) for i in range(collections)])
  await session.commit()

  response = await client.delete(f"/sites/{site_id}")
  assert response.status_code == 409
  assert response.json() == {"detail": f"Site {site_id} is used by {detail}", "code": "in_use"}
  assert (await session.exec(select(Site).where(Site.id == site_id))).one_or_none() is not None
