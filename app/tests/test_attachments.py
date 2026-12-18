"""
A dataset's attachments: adding, listing and removing them.
"""

from sqlmodel import select

from app.enums import AttachmentStatus
from app.models import Attachment, Dataset, RepositoryFile

URL = "https://github.com/LeXPLORE-Platform/Meteostation"
COMMIT = "e" * 40


async def add(session, *rows):
  session.add_all(rows)
  await session.commit()
  for row in rows:
    await session.refresh(row)
  return rows[0]


async def add_listed_dataset(session, *paths: str) -> Dataset:
  """A dataset whose repository has been listed with the files at `paths`."""
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  if paths:
    await add(session, *(RepositoryFile(dataset_id=dataset.id, path=path, blob_sha="a" * 40, commit_sha=COMMIT) for path in paths))
  return dataset


# adding


async def test_attach_a_file(client, session):
  dataset = await add_listed_dataset(session, "README.md", "notes/events.csv")
  response = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "notes/events.csv"})

  assert response.status_code == 201
  body = response.json()
  assert body == {
    "id": body["id"],
    "dataset_id": dataset.id,
    "path": "notes/events.csv",
    "status": "pending",
    "blob_sha": None,
    "size": None,
    "pulled_at": None,
    "created_at": body["created_at"],
  }
  version = (await session.get(Dataset, dataset.id, populate_existing=True)).version
  assert version == dataset.version  # attachments aren't data


async def test_attach_a_file_that_isnt_listed(client, session):
  dataset = await add_listed_dataset(session, "notes/events.csv")
  response = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "notes/event.csv"})

  assert response.status_code == 422
  assert response.json() == {
    "detail": f"notes/event.csv is not in the repository of dataset {dataset.id}. List the repository to see its current files.",
    "code": "not_in_repository",
  }


async def test_attach_a_file_of_another_datasets_repository(client, session):
  dataset = await add_listed_dataset(session)
  await add_listed_dataset(session, "README.md")
  response = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "README.md"})
  assert response.status_code == 422


async def test_attach_a_file_twice(client, session):
  dataset = await add_listed_dataset(session, "README.md")
  first = (await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "README.md"})).json()
  response = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "README.md"})

  assert response.status_code == 409
  assert response.json() == {
    "detail": f"README.md is already attached to dataset {dataset.id} (attachment {first['id']})",
    "code": "already_attached",
  }


async def test_attach_the_same_file_to_two_datasets(client, session):
  first = await add_listed_dataset(session, "README.md")
  second = await add_listed_dataset(session, "README.md")
  assert (await client.post(f"/datasets/{first.id}/attachments", json={"path": "README.md"})).status_code == 201
  assert (await client.post(f"/datasets/{second.id}/attachments", json={"path": "README.md"})).status_code == 201


async def test_attach_to_a_missing_dataset(client):
  response = await client.post("/datasets/999999/attachments", json={"path": "README.md"})
  assert response.status_code == 404


async def test_attach_rejects_other_fields(client, session):
  dataset = await add_listed_dataset(session, "README.md")
  response = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "README.md", "status": "ok"})
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


# listing


async def test_list_attachments(anon_client, session):
  dataset = await add_listed_dataset(session)
  other = await add_listed_dataset(session)
  await add(
    session,
    Attachment(dataset_id=dataset.id, path="scripts/process.py"),
    Attachment(dataset_id=dataset.id, path="notes/events.csv", status=AttachmentStatus.ok, blob_sha="b" * 40, size=12),
    Attachment(dataset_id=other.id, path="README.md"),
  )

  response = await anon_client.get(f"/datasets/{dataset.id}/attachments")
  assert response.status_code == 200
  assert [(item["path"], item["status"], item["size"]) for item in response.json()] == [
    ("notes/events.csv", "ok", 12),
    ("scripts/process.py", "pending", None),
  ]


async def test_list_attachments_of_a_missing_dataset(anon_client):
  response = await anon_client.get("/datasets/999999/attachments")
  assert response.status_code == 404


# removing


async def test_remove_an_attachment(client, session):
  dataset = await add_listed_dataset(session, "README.md")
  attachment = await add(session, Attachment(dataset_id=dataset.id, path="README.md"))

  response = await client.delete(f"/datasets/{dataset.id}/attachments/{attachment.id}")
  assert response.status_code == 204
  assert (await session.exec(select(Attachment).where(Attachment.dataset_id == dataset.id))).all() == []

  again = await client.post(f"/datasets/{dataset.id}/attachments", json={"path": "README.md"})
  assert again.status_code == 201  # it's still in the repository


async def test_remove_an_attachment_of_another_dataset(client, session):
  dataset = await add_listed_dataset(session)
  other = await add_listed_dataset(session)
  attachment = await add(session, Attachment(dataset_id=other.id, path="README.md"))

  response = await client.delete(f"/datasets/{dataset.id}/attachments/{attachment.id}")
  assert response.status_code == 404
  assert response.json() == {"detail": f"Attachment {attachment.id} not found", "code": "not_found"}
  assert await session.get(Attachment, attachment.id) is not None


async def test_remove_a_missing_attachment(client, session):
  dataset = await add_listed_dataset(session)
  response = await client.delete(f"/datasets/{dataset.id}/attachments/999999")
  assert response.status_code == 404
