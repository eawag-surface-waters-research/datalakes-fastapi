"""
Pulling a dataset's attachments from its git repository (the `attachment_pull` job, against local repositories), and downloading them.
"""

import os
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.enums import AttachmentStatus, JobStatus, JobType
from app.models import Attachment, Dataset, Job
from app.storage import attachments_dir, attachments_tmp_dir
from app.tests.test_attachments import URL, add
from app.tests.test_git import Repo
from app.worker import enqueue
from app.worker.handlers import attachment_pull
from app.worker.handlers.attachment_pull import attachment_max_size


@pytest.fixture
def filesystem(monkeypatch, tmp_path) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  monkeypatch.setenv("SOURCE_ALLOW_PRIVATE_ENDPOINTS", "true")  # for the `file://` addresses of the test repositories
  return tmp_path / "filesystem"


@pytest.fixture
def repo(filesystem, tmp_path) -> Repo:
  repo = Repo(tmp_path / "repo")
  repo.commit({"README.md": "hello\n", "notes/events.csv": "time,event\n", "scripts/process.py": "print()\n"})
  return repo


async def add_dataset(engine: AsyncEngine, repository_url: str | None, *paths: str) -> int:
  """A dataset with the files at `paths` attached."""
  async with AsyncSession(engine, expire_on_commit=False) as session:
    dataset = Dataset(title="Meteostation", repository_url=repository_url)
    session.add(dataset)
    await session.commit()
    assert dataset.id is not None
    session.add_all([Attachment(dataset_id=dataset.id, path=path) for path in paths])
    await session.commit()
    return dataset.id


async def pull(engine: AsyncEngine, make_worker, dataset_id: int) -> Job:
  async with AsyncSession(engine, expire_on_commit=False) as session:
    job = await enqueue(session, JobType.attachment_pull, dataset_id=dataset_id)
  await make_worker().run_once()
  async with AsyncSession(engine) as session:
    job = await session.get(Job, job.id)
  assert job is not None
  return job


async def attachments(engine: AsyncEngine, dataset_id: int) -> dict[str, Attachment]:
  async with AsyncSession(engine) as session:
    rows = (await session.exec(select(Attachment).where(Attachment.dataset_id == dataset_id).order_by(col(Attachment.path)))).all()
  return {row.path: row for row in rows}


async def remove_attachment(engine: AsyncEngine, dataset_id: int, path: str) -> None:
  async with AsyncSession(engine) as session:
    row = (await session.exec(select(Attachment).where(Attachment.dataset_id == dataset_id, Attachment.path == path))).one()
    await session.delete(row)
    await session.commit()


def copies(dataset_id: int) -> dict[str, str]:
  folder = attachments_dir(dataset_id)
  return {path.relative_to(folder).as_posix(): path.read_text() for path in sorted(folder.rglob("*")) if path.is_file()}


def result(commit: str, pulled: int = 0, unchanged: int = 0, missing: int = 0, deleted: int = 0) -> dict:
  return {"commit": commit, "pulled": pulled, "unchanged": unchanged, "missing": missing, "deleted": deleted}


# the job


async def test_first_pull_copies_the_attachments(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  job = await pull(worker_engine, make_worker, dataset_id)

  assert job.status == JobStatus.succeeded, job.error
  assert job.result == result(repo.head(), pulled=2)
  assert copies(dataset_id) == {"README.md": "hello\n", "notes/events.csv": "time,event\n"}  # not the unattached scripts/process.py
  rows = await attachments(worker_engine, dataset_id)
  assert {path: (row.status, row.blob_sha, row.size) for path, row in rows.items()} == {
    "README.md": (AttachmentStatus.ok, repo.blob("README.md"), 6),
    "notes/events.csv": (AttachmentStatus.ok, repo.blob("notes/events.csv"), 11),
  }
  assert all(row.pulled_at is not None for row in rows.values())
  assert not attachments_tmp_dir(dataset_id).exists()


async def test_pull_without_changes_copies_nothing(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  await pull(worker_engine, make_worker, dataset_id)
  readme = attachments_dir(dataset_id) / "README.md"
  os.utime(readme, (0, 0))  # marks the copy, to see whether it's written again
  before = await attachments(worker_engine, dataset_id)

  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), unchanged=2)
  assert readme.stat().st_mtime == 0
  assert {path: row.pulled_at for path, row in (await attachments(worker_engine, dataset_id)).items()} == {
    path: row.pulled_at for path, row in before.items()
  }


async def test_pull_copies_a_changed_file(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  await pull(worker_engine, make_worker, dataset_id)
  repo.commit({"README.md": "changed\n"})

  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), pulled=1, unchanged=1)
  assert copies(dataset_id)["README.md"] == "changed\n"
  readme = (await attachments(worker_engine, dataset_id))["README.md"]
  assert (readme.blob_sha, readme.size) == (repo.blob("README.md"), 8)


async def test_pull_copies_a_file_whose_copy_is_gone(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md")
  await pull(worker_engine, make_worker, dataset_id)
  (attachments_dir(dataset_id) / "README.md").unlink()

  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), pulled=1)
  assert copies(dataset_id) == {"README.md": "hello\n"}


async def test_a_removed_file_is_missing_and_keeps_its_copy(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  await pull(worker_engine, make_worker, dataset_id)
  repo.commit({"notes/events.csv": None})

  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), unchanged=1, missing=1)
  assert (await attachments(worker_engine, dataset_id))["notes/events.csv"].status == AttachmentStatus.missing
  assert copies(dataset_id)["notes/events.csv"] == "time,event\n"

  repo.commit({"notes/events.csv": "time,event\n"})  # back, as it was
  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), unchanged=2)
  assert (await attachments(worker_engine, dataset_id))["notes/events.csv"].status == AttachmentStatus.ok


async def test_a_file_that_was_never_in_the_repository_is_missing(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "gone.txt")
  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), missing=1)
  assert (await attachments(worker_engine, dataset_id))["gone.txt"].status == AttachmentStatus.missing
  assert copies(dataset_id) == {}


async def test_pull_deletes_the_copies_of_removed_attachments(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  await pull(worker_engine, make_worker, dataset_id)
  await remove_attachment(worker_engine, dataset_id, "notes/events.csv")

  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.result == result(repo.head(), unchanged=1, deleted=1)
  assert copies(dataset_id) == {"README.md": "hello\n"}
  assert not (attachments_dir(dataset_id) / "notes").exists()  # empty folders are removed too


async def test_a_file_over_the_limit_fails_the_job_but_not_the_others(worker_engine, make_worker, repo, monkeypatch):
  monkeypatch.setenv("ATTACHMENT_MAX_SIZE", "8")
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  job = await pull(worker_engine, make_worker, dataset_id)

  assert job.status == JobStatus.failed
  assert job.error == "1 attachment is larger than the limit of 8 bytes and wasn't pulled: notes/events.csv"
  assert job.result == result(repo.head(), pulled=1)
  assert copies(dataset_id) == {"README.md": "hello\n"}
  assert (await attachments(worker_engine, dataset_id))["notes/events.csv"].status == AttachmentStatus.pending


async def test_pull_without_repository_url_fails(worker_engine, make_worker, filesystem):
  dataset_id = await add_dataset(worker_engine, None, "README.md")
  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no repository_url"


async def test_pull_of_a_missing_repository_fails(worker_engine, make_worker, filesystem, tmp_path):
  dataset_id = await add_dataset(worker_engine, (tmp_path / "missing").as_uri(), "README.md")
  job = await pull(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == "The repository doesn't exist or isn't public. Repositories are read anonymously, so it must be public."


async def test_pull_is_dropped_if_the_url_changes_meanwhile(worker_engine, make_worker, repo, monkeypatch):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md")
  write_blob = attachment_pull.git.write_blob

  async def write_while_the_url_changes(*args, **kwargs):
    size = await write_blob(*args, **kwargs)
    async with AsyncSession(worker_engine) as session:
      dataset = await session.get(Dataset, dataset_id)
      assert dataset is not None
      dataset.repository_url = "https://github.com/LeXPLORE-Platform/other"
      session.add(dataset)
      await session.commit()
    return size

  monkeypatch.setattr(attachment_pull.git, "write_blob", write_while_the_url_changes)
  job = await pull(worker_engine, make_worker, dataset_id)

  assert job.status == JobStatus.failed
  assert job.error == "repository_url changed while the attachments were pulled. Pull them again"
  assert copies(dataset_id) == {}
  assert (await attachments(worker_engine, dataset_id))["README.md"].status == AttachmentStatus.pending
  assert not attachments_tmp_dir(dataset_id).exists()


async def test_an_attachment_removed_during_the_pull_isnt_copied(worker_engine, make_worker, repo, monkeypatch):
  dataset_id = await add_dataset(worker_engine, repo.url, "README.md", "notes/events.csv")
  write_blob = attachment_pull.git.write_blob

  async def write_while_removing(dataset_id, blob_sha, destination, **kwargs):
    size = await write_blob(dataset_id, blob_sha, destination, **kwargs)
    if destination.name == "events.csv":
      await remove_attachment(worker_engine, dataset_id, "notes/events.csv")
    return size

  monkeypatch.setattr(attachment_pull.git, "write_blob", write_while_removing)
  job = await pull(worker_engine, make_worker, dataset_id)

  assert job.result == result(repo.head(), pulled=1)
  assert copies(dataset_id) == {"README.md": "hello\n"}


@pytest.mark.parametrize(("value", "expected"), [(None, 20_000_000), ("", 20_000_000), ("1000", 1000)])
def test_attachment_max_size(monkeypatch, value, expected):
  if value is None:
    monkeypatch.delenv("ATTACHMENT_MAX_SIZE", raising=False)
  else:
    monkeypatch.setenv("ATTACHMENT_MAX_SIZE", value)
  assert attachment_max_size() == expected


@pytest.mark.parametrize("value", ["20MB", "0", "-5"])
def test_attachment_max_size_rejects(monkeypatch, value):
  monkeypatch.setenv("ATTACHMENT_MAX_SIZE", value)
  with pytest.raises(RuntimeError):
    attachment_max_size()


# the endpoints


async def test_pull_queues_a_job(client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  response = await client.post(f"/datasets/{dataset.id}/attachments/pull")
  assert response.status_code == 202
  assert (response.json()["type"], response.json()["status"]) == ("attachment_pull", "queued")


async def test_pull_without_repository_url(client, session):
  dataset = await add(session, Dataset(title="Meteostation"))
  response = await client.post(f"/datasets/{dataset.id}/attachments/pull")
  assert response.status_code == 422
  assert response.json()["code"] == "no_repository"


async def test_pull_while_a_listing_runs(client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  await add(session, Job(type=JobType.repository_list, status=JobStatus.running, dataset_id=dataset.id))
  response = await client.post(f"/datasets/{dataset.id}/attachments/pull")
  assert response.status_code == 409
  assert response.json()["code"] == "job_in_progress"


async def test_pull_with_the_sync_token(client, anon_client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  token = (await client.post(f"/datasets/{dataset.id}/sync-token")).json()["token"]
  response = await anon_client.post(f"/datasets/{dataset.id}/attachments/pull", headers={"Authorization": f"Bearer {token}"})
  assert response.status_code == 202


@pytest.fixture
def download_folder(monkeypatch, tmp_path) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path))
  return tmp_path


async def pulled_attachment(session, path: str, content: bytes, status: AttachmentStatus = AttachmentStatus.ok) -> Attachment:
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  attachment = await add(session, Attachment(dataset_id=dataset.id, path=path, status=status, blob_sha="a" * 40, size=len(content)))
  copy = attachments_dir(dataset.id) / path
  copy.parent.mkdir(parents=True)
  copy.write_bytes(content)
  return attachment


async def test_download(anon_client, session, download_folder):
  attachment = await pulled_attachment(session, "notes/events.csv", b"time,event\n")
  response = await anon_client.get(f"/datasets/{attachment.dataset_id}/attachments/{attachment.id}/download")

  assert response.status_code == 200
  assert response.content == b"time,event\n"
  assert response.headers["content-type"].startswith("text/csv")
  assert response.headers["content-disposition"] == 'attachment; filename="events.csv"'
  assert response.headers["x-content-type-options"] == "nosniff"


async def test_download_html_is_saved_not_shown(anon_client, session, download_folder):
  attachment = await pulled_attachment(session, "docs/index.html", b"<script>alert(1)</script>")
  response = await anon_client.get(f"/datasets/{attachment.dataset_id}/attachments/{attachment.id}/download")
  assert response.headers["content-disposition"] == 'attachment; filename="index.html"'
  assert response.headers["x-content-type-options"] == "nosniff"


async def test_download_of_an_unknown_type(anon_client, session, download_folder):
  attachment = await pulled_attachment(session, "data.unknownext", b"\x00\x01")
  response = await anon_client.get(f"/datasets/{attachment.dataset_id}/attachments/{attachment.id}/download")
  assert response.headers["content-type"] == "application/octet-stream"


async def test_download_of_a_missing_attachment_returns_its_last_copy(anon_client, session, download_folder):
  attachment = await pulled_attachment(session, "README.md", b"hello\n", status=AttachmentStatus.missing)
  response = await anon_client.get(f"/datasets/{attachment.dataset_id}/attachments/{attachment.id}/download")
  assert (response.status_code, response.content) == (200, b"hello\n")


async def test_download_before_the_first_pull(anon_client, session, download_folder):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  attachment = await add(session, Attachment(dataset_id=dataset.id, path="README.md"))
  response = await anon_client.get(f"/datasets/{dataset.id}/attachments/{attachment.id}/download")
  assert response.status_code == 404
  assert response.json() == {"detail": f"Attachment {attachment.id} hasn't been pulled yet.", "code": "attachment_pending"}


async def test_download_of_another_datasets_attachment(anon_client, session, download_folder):
  attachment = await pulled_attachment(session, "README.md", b"hello\n")
  other = await add(session, Dataset(title="Other"))
  response = await anon_client.get(f"/datasets/{other.id}/attachments/{attachment.id}/download")
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"
