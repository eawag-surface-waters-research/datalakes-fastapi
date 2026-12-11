from datetime import UTC, datetime

import pytest

from app.enums import DatasetKind, DatasetStatus, FeatureType
from app.models import Collection, CollectionDataset, Dataset, Site, SiteType

LEXPLORE = {
  "name": "LéXPLORE",
  "description": "Floating platform for research on Lake Geneva.",
  "link": "https://wp.unil.ch/lexplore/",
  "image_url": "https://datalakes-eawag.s3.eu-central-1.amazonaws.com/collections/lexplore.jpg",
  "geometry": {"type": "Point", "coordinates": [6.6588, 46.5004]},
  "properties": {"water_depth_m": 110, "in_operation_since": 2019},
}
GENEVA = {"name": "Lake Geneva", "type": "lake", "geometry": None, "properties": {}}


@pytest.fixture
async def site(session) -> dict:
  session.add(SiteType(name="lake"))
  await session.flush()
  site = Site(**GENEVA)
  session.add(site)
  await session.commit()
  return {"id": site.id, **GENEVA}


async def create(client, data: dict) -> dict:
  response = await client.post("/collections", json=data)
  assert response.status_code == 201, response.json()
  return response.json()


async def add_datasets(session, collection_id: int, *datasets: Dataset) -> None:
  session.add_all(datasets)
  await session.flush()
  session.add_all([CollectionDataset(collection_id=collection_id, dataset_id=dataset.id) for dataset in datasets])
  await session.commit()


def without_datasets(collection: dict) -> dict:
  """A collection as listed: without its datasets"""
  return {key: value for key, value in collection.items() if key != "datasets"}


def published(title: str | None, **fields) -> Dataset:
  return Dataset(title=title, status=DatasetStatus.published, **fields)


async def test_create_collection(client, site):
  body = await create(client, {**LEXPLORE, "site_id": site["id"]})
  assert body == {"id": body["id"], **LEXPLORE, "site_id": site["id"], "dataset_count": 0, "datasets": []}  # without the site in full


async def test_create_collection_with_only_the_required_fields(client):
  body = await create(client, {"name": "Datalakes"})
  assert body == {
    "id": body["id"],
    "name": "Datalakes",
    "description": None,
    "link": None,
    "image_url": None,
    "site_id": None,
    "geometry": None,
    "properties": {},
    "dataset_count": 0,
    "datasets": [],
  }


async def test_create_collection_ignores_id_and_unknown_fields(client):
  body = await create(client, {"name": "Datalakes", "id": 999, "unknown": 1})
  assert body["id"] != 999
  assert "unknown" not in body


@pytest.mark.parametrize(
  ("data", "field"),
  [
    ({}, "name"),
    ({"name": ""}, "name"),
    ({"name": "Datalakes", "geometry": {"type": "Point"}}, "geometry"),
  ],
)
async def test_create_invalid_collection_is_rejected(client, data, field):
  response = await client.post("/collections", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"
  assert response.json()["detail"].startswith(f"{field}: ")


async def test_create_collection_with_unknown_site_is_rejected(client):
  response = await client.post("/collections", json={"name": "Datalakes", "site_id": 999})
  assert response.status_code == 422
  assert response.json() == {"detail": "Site 999 not found", "code": "unknown_reference"}


async def test_get_collection_with_its_published_datasets(client, session, site):
  created = await create(client, {**LEXPLORE, "site_id": site["id"]})
  thermistor = published(
    "LéXPLORE thermistor chain",
    feature_type=FeatureType.time_series_profile,
    time_start=datetime(2019, 3, 7, tzinfo=UTC),
    time_end=datetime(2024, 10, 29, 23, 50, tzinfo=UTC),
  )
  link = published("Alplakes model", kind=DatasetKind.link, external_url="https://www.alplakes.eawag.ch")
  draft = Dataset(title="A draft", status=DatasetStatus.draft)
  untitled = published(None)
  elsewhere = published("Not in the collection")
  session.add(elsewhere)
  await add_datasets(session, created["id"], thermistor, link, draft, untitled)

  response = await client.get(f"/collections/{created['id']}")
  assert response.status_code == 200
  body = response.json()
  assert body["site"] == site
  assert body["dataset_count"] == 3
  assert body["datasets"] == [  # sorted by title, without titles last; drafts left out, links included
    {"id": link.id, "title": "Alplakes model", "kind": "link", "feature_type": None, "time_start": None, "time_end": None},
    {
      "id": thermistor.id,
      "title": "LéXPLORE thermistor chain",
      "kind": "data",
      "feature_type": "timeSeriesProfile",
      "time_start": "2019-03-07T00:00:00Z",
      "time_end": "2024-10-29T23:50:00Z",
    },
    {"id": untitled.id, "title": None, "kind": "data", "feature_type": None, "time_start": None, "time_end": None},
  ]


async def test_get_collection_without_expand(client, site):
  created = await create(client, {**LEXPLORE, "site_id": site["id"]})
  response = await client.get(f"/collections/{created['id']}", params={"expand": False})
  assert response.status_code == 200
  assert response.json() == created


async def test_get_collection_without_a_site(client):
  created = await create(client, {"name": "Datalakes"})
  response = await client.get(f"/collections/{created['id']}")
  assert response.json() == created | {"site": None}


async def test_get_unknown_collection(client):
  response = await client.get("/collections/999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Collection 999 not found", "code": "not_found"}


async def test_list_collections(client, session, site):
  lexplore = await create(client, {**LEXPLORE, "site_id": site["id"]})
  datalakes = await create(client, {"name": "datalakes"})
  empty = await create(client, {"name": "Zurich"})
  await add_datasets(session, lexplore["id"], published("A"), published("B"), Dataset(title="Draft", status=DatasetStatus.draft))
  await add_datasets(session, datalakes["id"], published("C"))

  response = await client.get("/collections")
  assert response.status_code == 200
  assert response.json() == [  # sorted by name, case-insensitive, without the datasets
    without_datasets(datalakes) | {"dataset_count": 1, "site": None},
    without_datasets(lexplore) | {"dataset_count": 2, "site": site},
    without_datasets(empty) | {"site": None},
  ]


async def test_list_collections_without_expand(client, site):
  created = await create(client, {**LEXPLORE, "site_id": site["id"]})
  response = await client.get("/collections", params={"expand": False})
  assert response.json() == [without_datasets(created)]


async def test_list_no_collections(client):
  response = await client.get("/collections")
  assert response.status_code == 200
  assert response.json() == []


async def test_update_collection(client, session, site):
  created = await create(client, LEXPLORE)
  await add_datasets(session, created["id"], published("A"))
  changes = {"name": "LéXPLORE platform", "site_id": site["id"], "properties": {"water_depth_m": 110}, "image_url": None}
  response = await client.patch(f"/collections/{created['id']}", json=changes)
  assert response.status_code == 200
  body = response.json()
  assert body == created | changes | {"dataset_count": 1, "datasets": body["datasets"]}  # properties are replaced as a whole, no site in full
  assert [dataset["title"] for dataset in body["datasets"]] == ["A"]
  assert (await client.get(f"/collections/{created['id']}", params={"expand": False})).json() == body


async def test_update_collection_increases_the_version_of_its_datasets(client, session):
  created = await create(client, LEXPLORE)
  draft = Dataset(title="Draft", status=DatasetStatus.draft)  # drafts too, their metadata includes the collection as well
  elsewhere = published("Elsewhere")
  session.add(elsewhere)
  await add_datasets(session, created["id"], draft)

  await client.patch(f"/collections/{created['id']}", json={"name": "LéXPLORE platform"})
  await client.patch(f"/collections/{created['id']}", json={"name": "LéXPLORE platform"})  # no change, no new version
  await session.refresh(draft)
  await session.refresh(elsewhere)
  assert draft.version == 2
  assert elsewhere.version == 1


@pytest.mark.parametrize("field", ["name", "properties"])
async def test_update_collection_field_cant_be_null(client, field):
  created = await create(client, LEXPLORE)
  response = await client.patch(f"/collections/{created['id']}", json={field: None})
  assert response.status_code == 422
  assert response.json() == {"detail": f"{field}: Can't be null", "code": "validation_error"}


@pytest.mark.parametrize("data", [{"name": ""}, {"geometry": {"type": "Point", "coordinates": [6.8]}}, {"id": 5}, {"datasets": []}])
async def test_invalid_collection_update_is_rejected(client, data):
  created = await create(client, LEXPLORE)
  response = await client.patch(f"/collections/{created['id']}", json=data)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


async def test_update_collection_with_unknown_site_is_rejected(client):
  created = await create(client, LEXPLORE)
  response = await client.patch(f"/collections/{created['id']}", json={"site_id": 999})
  assert response.status_code == 422
  assert response.json() == {"detail": "Site 999 not found", "code": "unknown_reference"}


async def test_update_unknown_collection(client):
  response = await client.patch("/collections/999", json={"name": "Datalakes"})
  assert response.status_code == 404
  assert response.json() == {"detail": "Collection 999 not found", "code": "not_found"}


async def test_delete_collection_keeps_its_datasets(client, session):
  created = await create(client, LEXPLORE)
  dataset = published("A")
  await add_datasets(session, created["id"], dataset)

  response = await client.delete(f"/collections/{created['id']}")
  assert response.status_code == 204
  assert response.content == b""
  assert (await client.get(f"/collections/{created['id']}")).status_code == 404
  session.expunge_all()  # so the checks read the database, not the session's cache
  assert await session.get(CollectionDataset, (created["id"], dataset.id)) is None
  assert await session.get(Dataset, dataset.id) is not None
  assert await session.get(Collection, created["id"]) is None


async def test_delete_unknown_collection(client):
  response = await client.delete("/collections/999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Collection 999 not found", "code": "not_found"}


async def test_add_dataset_to_collection(client, session):
  created = await create(client, LEXPLORE)
  dataset = published("A")
  session.add(dataset)
  await session.commit()

  response = await client.put(f"/collections/{created['id']}/datasets/{dataset.id}")
  assert response.status_code == 204
  assert response.content == b""
  assert [d["id"] for d in (await client.get(f"/collections/{created['id']}")).json()["datasets"]] == [dataset.id]
  await session.refresh(dataset)
  assert dataset.version == 2

  response = await client.put(f"/collections/{created['id']}/datasets/{dataset.id}")  # already in it: nothing changes
  assert response.status_code == 204
  await session.refresh(dataset)
  assert dataset.version == 2


async def test_add_dataset_to_several_collections(client, session):
  lexplore = await create(client, LEXPLORE)
  datalakes = await create(client, {"name": "Datalakes"})
  dataset = Dataset(title="Draft", status=DatasetStatus.draft)  # drafts can be added too
  session.add(dataset)
  await session.commit()

  for collection in (lexplore, datalakes):
    assert (await client.put(f"/collections/{collection['id']}/datasets/{dataset.id}")).status_code == 204
  session.expunge_all()
  for collection in (lexplore, datalakes):
    assert await session.get(CollectionDataset, (collection["id"], dataset.id)) is not None


async def test_remove_dataset_from_collection(client, session):
  created = await create(client, LEXPLORE)
  dataset = published("A")
  await add_datasets(session, created["id"], dataset)

  response = await client.delete(f"/collections/{created['id']}/datasets/{dataset.id}")
  assert response.status_code == 204
  assert response.content == b""
  assert (await client.get(f"/collections/{created['id']}")).json()["datasets"] == []
  await session.refresh(dataset)
  assert dataset.version == 2

  response = await client.delete(f"/collections/{created['id']}/datasets/{dataset.id}")  # not in it: nothing changes
  assert response.status_code == 204
  await session.refresh(dataset)
  assert dataset.version == 2
  session.expunge_all()
  assert await session.get(Dataset, dataset.id) is not None  # the dataset itself stays


@pytest.mark.parametrize("method", ["put", "delete"])
async def test_membership_of_unknown_collection_or_dataset(client, session, method):
  created = await create(client, LEXPLORE)
  dataset = published("A")
  session.add(dataset)
  await session.commit()

  response = await client.request(method, f"/collections/999/datasets/{dataset.id}")
  assert response.status_code == 404
  assert response.json() == {"detail": "Collection 999 not found", "code": "not_found"}
  response = await client.request(method, f"/collections/{created['id']}/datasets/999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Dataset 999 not found", "code": "not_found"}
