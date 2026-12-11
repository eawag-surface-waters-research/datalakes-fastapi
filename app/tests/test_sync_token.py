from app.enums import DatasetKind
from app.models import SyncToken
from app.routes.maintenance import hash_sync_token
from app.tests.test_sync import add_dataset


async def test_create_sync_token(client, session):
  dataset = await add_dataset(session)
  response = await client.post(f"/datasets/{dataset.id}/sync-token")
  assert response.status_code == 201
  body = response.json()
  assert body["dataset_id"] == dataset.id
  assert body["token"].startswith(f"dl_sync_{dataset.id}_")
  assert body["created_at"]

  stored = await session.get(SyncToken, dataset.id)
  assert stored is not None
  assert stored.token_hash == hash_sync_token(body["token"])
  assert body["token"] not in stored.token_hash


async def test_new_sync_token_replaces_the_old_one(client, session):
  dataset = await add_dataset(session)
  first = (await client.post(f"/datasets/{dataset.id}/sync-token")).json()
  second = (await client.post(f"/datasets/{dataset.id}/sync-token")).json()
  assert first["token"] != second["token"]

  stored = await session.get(SyncToken, dataset.id, populate_existing=True)
  assert stored is not None
  assert stored.token_hash == hash_sync_token(second["token"])
  assert second["created_at"] >= first["created_at"]


async def test_sync_token_for_unknown_dataset(client):
  response = await client.post("/datasets/999999/sync-token")
  assert response.status_code == 404


async def test_sync_token_for_link_dataset(client, session):
  dataset = await add_dataset(session, kind=DatasetKind.link, with_source=False)
  response = await client.post(f"/datasets/{dataset.id}/sync-token")
  assert response.status_code == 422
  assert response.json()["code"] == "link_dataset"
