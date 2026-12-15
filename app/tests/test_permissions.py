"""
Who may call which endpoint, as in `docs/access-rules.md`. The endpoints themselves are tested elsewhere, signed in as an owner.

The role is checked before anything else, so these requests use IDs that don't exist and leave out the body where they can.
"""

import pytest

from app.enums import JobType, Role
from app.models import Dataset, Job
from app.tests import auth_headers
from app.tests.test_sync import add_dataset as add_syncable_dataset
from app.tests.test_sync import add_variable

MISSING = 999999

OWNER_ONLY = [
  ("PUT", f"/datasets/{MISSING}/status"),
  ("PUT", f"/datasets/{MISSING}/creator"),
  ("PATCH", f"/sites/{MISSING}"),
  ("DELETE", f"/sites/{MISSING}"),
  ("POST", "/collections"),
  ("PATCH", f"/collections/{MISSING}"),
  ("DELETE", f"/collections/{MISSING}"),
  ("PATCH", f"/vocabularies/persons/{MISSING}"),
  ("GET", "/jobs"),
  ("GET", f"/datasets/{MISSING}/jobs"),
  ("POST", "/jobs/clear-queue"),
  ("POST", "/admin/cleanup"),
  ("POST", "/admin/regenerate"),
  ("GET", f"/admin/regenerate/{MISSING}"),
  ("POST", f"/admin/regenerate/{MISSING}/stop"),
]

USER = [
  ("POST", "/datasets"),
  ("POST", "/sites"),
  ("POST", "/vocabularies/persons"),
  ("POST", "/sources/test"),
]

PUBLIC = [
  ("GET", "/sites"),
  ("GET", "/collections"),
  ("GET", "/vocabularies/persons"),
  ("GET", "/source-types"),
  ("GET", f"/jobs/{MISSING}"),
]


def endpoint_id(endpoint: tuple[str, str]) -> str:
  return " ".join(endpoint)


@pytest.mark.parametrize("endpoint", OWNER_ONLY + USER, ids=endpoint_id)
async def test_not_signed_in(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path)
  assert response.status_code == 401
  assert response.json()["code"] == "not_authenticated"


@pytest.mark.parametrize("endpoint", OWNER_ONLY, ids=endpoint_id)
async def test_owner_only(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path, headers=auth_headers(Role.user))
  assert response.status_code == 403
  assert response.json()["code"] == "owner_only"


@pytest.mark.parametrize("endpoint", USER, ids=endpoint_id)
async def test_user_allowed(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path, headers=auth_headers(Role.user), json={})
  assert response.status_code not in (401, 403)


@pytest.mark.parametrize("endpoint", PUBLIC, ids=endpoint_id)
async def test_public(anon_client, endpoint):
  method, path = endpoint
  response = await anon_client.request(method, path)
  assert response.status_code in (200, 404)


# Endpoints for the creator of the dataset or an owner. `{id}` is the dataset.
EDITOR = [
  ("PATCH", "/datasets/{id}"),
  ("DELETE", "/datasets/{id}"),
  ("PUT", "/datasets/{id}/variables"),
  ("POST", "/datasets/{id}/variables"),
  ("PATCH", f"/datasets/{{id}}/variables/{MISSING}"),
  ("DELETE", f"/datasets/{{id}}/variables/{MISSING}"),
  ("PUT", "/datasets/{id}/source"),
  ("DELETE", "/datasets/{id}/source"),
  ("POST", "/datasets/{id}/fetch"),
  ("POST", "/datasets/{id}/sync"),
  ("POST", "/datasets/{id}/rebuild"),
  ("POST", "/datasets/{id}/inspect"),
  ("POST", "/datasets/{id}/sync-token"),
  ("PUT", f"/collections/{MISSING}/datasets/{{id}}"),
  ("DELETE", f"/collections/{MISSING}/datasets/{{id}}"),
]

CREATOR = 7
OTHER_USER = 8


async def add_dataset(session, created_by: int | None = CREATOR) -> Dataset:
  dataset = Dataset(title="Thermistor chain", created_by=created_by)
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


@pytest.mark.parametrize("endpoint", EDITOR, ids=endpoint_id)
async def test_dataset_editor_not_signed_in(anon_client, session, endpoint):
  method, path = endpoint
  dataset = await add_dataset(session)
  response = await anon_client.request(method, path.format(id=dataset.id))
  assert response.status_code == 401


@pytest.mark.parametrize("endpoint", EDITOR, ids=endpoint_id)
async def test_dataset_editor_someone_else(anon_client, session, endpoint):
  method, path = endpoint
  dataset = await add_dataset(session)
  response = await anon_client.request(method, path.format(id=dataset.id), headers=auth_headers(Role.user, user_id=OTHER_USER))
  assert response.status_code == 403
  assert response.json()["code"] == "not_dataset_creator"


@pytest.mark.parametrize("endpoint", EDITOR, ids=endpoint_id)
@pytest.mark.parametrize(("role", "user_id"), [(Role.user, CREATOR), (Role.owner, OTHER_USER)], ids=["creator", "owner"])
async def test_dataset_editor_allowed(anon_client, session, endpoint, role, user_id):
  method, path = endpoint
  dataset = await add_dataset(session)
  response = await anon_client.request(method, path.format(id=dataset.id), headers=auth_headers(role, user_id=user_id), json={})
  assert response.status_code not in (401, 403)


async def test_dataset_without_creator_is_for_owners_only(anon_client, session):
  dataset = await add_dataset(session, created_by=None)  # e.g. migrated from the old system
  response = await anon_client.patch(f"/datasets/{dataset.id}", headers=auth_headers(Role.user, user_id=CREATOR), json={"title": "New"})
  assert response.status_code == 403
  response = await anon_client.patch(f"/datasets/{dataset.id}", headers=auth_headers(Role.owner), json={"title": "New"})
  assert response.status_code == 200


async def test_dataset_editor_on_a_missing_dataset(anon_client):
  response = await anon_client.patch(f"/datasets/{MISSING}", headers=auth_headers(Role.user), json={"title": "New"})
  assert response.status_code == 404


async def test_creating_a_dataset_makes_the_user_its_creator(anon_client, session):
  headers = auth_headers(Role.user, user_id=CREATOR)
  response = await anon_client.post("/datasets", headers=headers, json={"title": "Thermistor chain"})
  assert response.status_code == 201
  assert response.json()["created_by"] == CREATOR

  dataset_id = response.json()["id"]
  assert (await anon_client.patch(f"/datasets/{dataset_id}", headers=headers, json={"title": "New"})).status_code == 200
  other = auth_headers(Role.user, user_id=OTHER_USER)
  assert (await anon_client.patch(f"/datasets/{dataset_id}", headers=other, json={"title": "New"})).status_code == 403


async def add_job(session, dataset_id: int | None) -> Job:
  job = Job(type=JobType.fetch if dataset_id else JobType.cleanup, dataset_id=dataset_id)
  session.add(job)
  await session.commit()
  await session.refresh(job)
  return job


async def test_cancel_a_job_of_own_dataset(anon_client, session):
  job = await add_job(session, (await add_dataset(session)).id)
  response = await anon_client.post(f"/jobs/{job.id}/cancel", headers=auth_headers(Role.user, user_id=CREATOR))
  assert response.status_code == 200
  assert response.json()["status"] == "cancelled"


async def test_cancel_a_job_of_someone_elses_dataset(anon_client, session):
  job = await add_job(session, (await add_dataset(session)).id)
  response = await anon_client.post(f"/jobs/{job.id}/cancel", headers=auth_headers(Role.user, user_id=OTHER_USER))
  assert response.status_code == 403
  assert response.json()["code"] == "not_dataset_creator"


async def test_cancel_a_job_without_dataset(anon_client, session):
  job = await add_job(session, None)
  response = await anon_client.post(f"/jobs/{job.id}/cancel", headers=auth_headers(Role.user, user_id=CREATOR))
  assert response.status_code == 403
  assert response.json()["code"] == "owner_only"
  assert (await anon_client.post(f"/jobs/{job.id}/cancel", headers=auth_headers(Role.owner))).status_code == 200


async def test_cancel_a_job_not_signed_in(anon_client, session):
  job = await add_job(session, None)
  assert (await anon_client.post(f"/jobs/{job.id}/cancel")).status_code == 401


async def test_listing_drafts_needs_a_sign_in(anon_client):
  response = await anon_client.get("/datasets", params={"status": "draft"})
  assert response.status_code == 401
  assert response.json()["code"] == "not_authenticated"
  assert (await anon_client.get("/datasets")).status_code == 200  # published datasets are public


async def test_users_list_their_own_drafts(anon_client, session):
  own = await add_dataset(session, created_by=CREATOR)
  other = await add_dataset(session, created_by=OTHER_USER)
  migrated = await add_dataset(session, created_by=None)

  def ids(response):
    return {dataset["id"] for dataset in response.json()}

  as_user = await anon_client.get("/datasets", params={"status": "draft"}, headers=auth_headers(Role.user, user_id=CREATOR))
  assert ids(as_user) == {own.id}
  as_owner = await anon_client.get("/datasets", params={"status": "draft"}, headers=auth_headers(Role.owner))
  assert ids(as_owner) == {own.id, other.id, migrated.id}


async def test_new_creator_can_modify_the_dataset(anon_client, session):
  dataset = await add_dataset(session, created_by=CREATOR)
  response = await anon_client.put(f"/datasets/{dataset.id}/creator", headers=auth_headers(Role.owner), json={"created_by": OTHER_USER})
  assert response.status_code == 200

  new = await anon_client.patch(f"/datasets/{dataset.id}", headers=auth_headers(Role.user, user_id=OTHER_USER), json={"title": "New"})
  assert new.status_code == 200
  old = await anon_client.patch(f"/datasets/{dataset.id}", headers=auth_headers(Role.user, user_id=CREATOR), json={"title": "Old"})
  assert old.status_code == 403


async def sync_token(client, session) -> tuple[int, str]:
  """A dataset that can be synced, and its sync token, created by an owner."""
  dataset = await add_syncable_dataset(session)
  await add_variable(session, dataset.id)
  response = await client.post(f"/datasets/{dataset.id}/sync-token")
  assert response.status_code == 201
  return dataset.id, response.json()["token"]


def bearer(token: str) -> dict[str, str]:
  return {"Authorization": f"Bearer {token}"}


async def test_sync_with_the_sync_token(client, anon_client, session):
  dataset_id, token = await sync_token(client, session)
  response = await anon_client.post(f"/datasets/{dataset_id}/sync", headers=bearer(token))
  assert response.status_code == 202
  assert response.json()["type"] == "sync"


async def test_sync_token_of_another_dataset(client, anon_client, session):
  _, token = await sync_token(client, session)
  other_id, _ = await sync_token(client, session)
  response = await anon_client.post(f"/datasets/{other_id}/sync", headers=bearer(token))
  assert response.status_code == 403
  assert response.json()["code"] == "invalid_sync_token"


async def test_replaced_sync_token_stops_working(client, anon_client, session):
  dataset_id, old = await sync_token(client, session)
  assert (await client.post(f"/datasets/{dataset_id}/sync-token")).status_code == 201
  response = await anon_client.post(f"/datasets/{dataset_id}/sync", headers=bearer(old))
  assert response.status_code == 403
  assert response.json()["code"] == "invalid_sync_token"


async def test_made_up_sync_token(anon_client, session):
  dataset = await add_syncable_dataset(session)  # has no sync token at all
  response = await anon_client.post(f"/datasets/{dataset.id}/sync", headers=bearer(f"dl_sync_{dataset.id}_guess"))
  assert response.status_code == 403


@pytest.mark.parametrize(
  "endpoint",
  [("POST", "/datasets/{id}/fetch"), ("PATCH", "/datasets/{id}"), ("POST", "/datasets/{id}/sync-token"), ("GET", "/auth/me")],
  ids=endpoint_id,
)
async def test_sync_token_works_only_for_syncing(client, anon_client, session, endpoint):
  dataset_id, token = await sync_token(client, session)
  method, path = endpoint
  response = await anon_client.request(method, path.format(id=dataset_id), headers=bearer(token), json={})
  assert response.status_code == 401
  assert response.json()["code"] == "invalid_token"
