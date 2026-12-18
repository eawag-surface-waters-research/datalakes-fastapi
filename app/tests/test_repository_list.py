"""
Listing a dataset's git repository: the `repository_list` job against local repositories, and its endpoints.
"""

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.enums import JobStatus, JobType
from app.models import Attachment, Dataset, Job, RepositoryFile
from app.tests.test_git import Repo
from app.worker import enqueue
from app.worker.handlers import repository_list

# the job


@pytest.fixture
def filesystem(monkeypatch, tmp_path) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  monkeypatch.setenv("SOURCE_ALLOW_PRIVATE_ENDPOINTS", "true")  # for the `file://` addresses of the test repositories
  return tmp_path / "filesystem"


@pytest.fixture
def repo(filesystem, tmp_path) -> Repo:
  repo = Repo(tmp_path / "repo")
  repo.commit({"README.md": "hello\n", "notes/events.csv": "time,event\n"})
  return repo


async def add_dataset(engine: AsyncEngine, repository_url: str | None) -> int:
  async with AsyncSession(engine, expire_on_commit=False) as session:
    dataset = Dataset(title="Meteostation", repository_url=repository_url)
    session.add(dataset)
    await session.commit()
    assert dataset.id is not None
    return dataset.id


async def set_repository_url(engine: AsyncEngine, dataset_id: int, url: str) -> None:
  async with AsyncSession(engine) as session:
    dataset = await session.get(Dataset, dataset_id)
    assert dataset is not None
    dataset.repository_url = url
    session.add(dataset)
    await session.commit()


async def run_listing(engine: AsyncEngine, make_worker, dataset_id: int) -> Job:
  async with AsyncSession(engine, expire_on_commit=False) as session:
    job = await enqueue(session, JobType.repository_list, dataset_id=dataset_id)
  await make_worker().run_once()
  async with AsyncSession(engine) as session:
    job = await session.get(Job, job.id)
  assert job is not None
  return job


async def commits(engine: AsyncEngine, dataset_id: int) -> set[str]:
  async with AsyncSession(engine) as session:
    return set((await session.exec(select(RepositoryFile.commit_sha).where(RepositoryFile.dataset_id == dataset_id))).all())


async def row_ids(engine: AsyncEngine, dataset_id: int) -> list[int]:
  async with AsyncSession(engine) as session:
    query = select(RepositoryFile.id).where(RepositoryFile.dataset_id == dataset_id).order_by(col(RepositoryFile.id))
    return [id for id in (await session.exec(query)).all() if id is not None]


async def listing(engine: AsyncEngine, dataset_id: int) -> dict[str, str]:
  async with AsyncSession(engine) as session:
    files = (await session.exec(select(RepositoryFile).where(RepositoryFile.dataset_id == dataset_id))).all()
  return {file.path: file.blob_sha for file in files}


async def test_listing_stores_the_files(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url)
  job = await run_listing(worker_engine, make_worker, dataset_id)

  assert job.status == JobStatus.succeeded, job.error
  assert job.result == {"commit": repo.head(), "files": 2, "unchanged": False}
  assert await listing(worker_engine, dataset_id) == {"README.md": repo.blob("README.md"), "notes/events.csv": repo.blob("notes/events.csv")}
  assert await commits(worker_engine, dataset_id) == {repo.head()}
  assert f"Listed 2 files at commit {repo.head()}" in job.log


async def test_listing_again_replaces_the_files(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url)
  await run_listing(worker_engine, make_worker, dataset_id)
  repo.commit({"README.md": "changed\n", "notes/events.csv": None, "scripts/process.py": "print()\n"})

  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.result == {"commit": repo.head(), "files": 2, "unchanged": False}
  assert await listing(worker_engine, dataset_id) == {"README.md": repo.blob("README.md"), "scripts/process.py": repo.blob("scripts/process.py")}
  assert await commits(worker_engine, dataset_id) == {repo.head()}


async def test_listing_the_same_commit_keeps_the_files(worker_engine, make_worker, repo):
  dataset_id = await add_dataset(worker_engine, repo.url)
  await run_listing(worker_engine, make_worker, dataset_id)
  before = await row_ids(worker_engine, dataset_id)

  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.succeeded, job.error
  assert job.result == {"commit": repo.head(), "files": 2, "unchanged": True}
  assert f"Commit {repo.head()} was listed already, so its 2 files are kept as they are" in job.log
  assert await row_ids(worker_engine, dataset_id) == before  # not deleted and inserted again


async def test_listing_another_repository(worker_engine, make_worker, repo, tmp_path):
  dataset_id = await add_dataset(worker_engine, repo.url)
  await run_listing(worker_engine, make_worker, dataset_id)
  other = Repo(tmp_path / "other")
  other.commit({"other.txt": "other\n"})
  await set_repository_url(worker_engine, dataset_id, other.url)

  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.result == {"commit": other.head(), "files": 1, "unchanged": False}
  assert await listing(worker_engine, dataset_id) == {"other.txt": other.blob("other.txt")}


async def test_failed_listing_keeps_the_last_one(worker_engine, make_worker, repo, tmp_path):
  dataset_id = await add_dataset(worker_engine, repo.url)
  await run_listing(worker_engine, make_worker, dataset_id)
  before = await listing(worker_engine, dataset_id)
  await set_repository_url(worker_engine, dataset_id, (tmp_path / "missing").as_uri())

  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == "The repository doesn't exist or isn't public. Repositories are read anonymously, so it must be public."
  assert await listing(worker_engine, dataset_id) == before


async def test_listing_a_page_in_a_repository_fails(worker_engine, make_worker, filesystem, monkeypatch):
  monkeypatch.setenv("SOURCE_ALLOW_PRIVATE_ENDPOINTS", "false")
  dataset_id = await add_dataset(worker_engine, "https://github.com/LeXPLORE-Platform/Meteostation/tree/master")

  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == (
    "repository_url must be the address of the repository, not of a branch, folder or file in it. "
    "Did you mean https://github.com/LeXPLORE-Platform/Meteostation?"
  )


async def test_listing_without_repository_url_fails(worker_engine, make_worker, filesystem):
  dataset_id = await add_dataset(worker_engine, None)
  job = await run_listing(worker_engine, make_worker, dataset_id)
  assert job.status == JobStatus.failed
  assert job.error == f"Dataset {dataset_id} has no repository_url"


async def test_listing_is_dropped_if_the_url_changes_meanwhile(worker_engine, make_worker, repo, monkeypatch):
  dataset_id = await add_dataset(worker_engine, repo.url)
  fetch = repository_list.git.fetch

  async def fetch_while_the_url_changes(dataset_id, url):
    commit = await fetch(dataset_id, url)
    await set_repository_url(worker_engine, dataset_id, "https://github.com/LeXPLORE-Platform/other")
    return commit

  monkeypatch.setattr(repository_list.git, "fetch", fetch_while_the_url_changes)
  job = await run_listing(worker_engine, make_worker, dataset_id)

  assert job.status == JobStatus.failed
  assert job.error == "repository_url changed while the repository was listed. List it again"
  assert await listing(worker_engine, dataset_id) == {}


# the endpoints

URL = "https://github.com/LeXPLORE-Platform/Meteostation"
COMMIT = "e" * 40


async def add(session, *rows):
  session.add_all(rows)
  await session.commit()
  for row in rows:
    await session.refresh(row)
  return rows[0]


async def test_list_repository_queues_a_job(client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  response = await client.post(f"/datasets/{dataset.id}/repository/list")

  assert response.status_code == 202
  body = response.json()
  assert (body["type"], body["status"], body["dataset_id"]) == ("repository_list", "queued", dataset.id)


async def test_list_repository_of_a_missing_dataset(client):
  response = await client.post("/datasets/999999/repository/list")
  assert response.status_code == 404


async def test_list_repository_without_repository_url(client, session):
  dataset = await add(session, Dataset(title="Meteostation"))
  response = await client.post(f"/datasets/{dataset.id}/repository/list")

  assert response.status_code == 422
  assert response.json() == {
    "detail": f"Dataset {dataset.id} has no repository_url.",
    "code": "no_repository",
  }


@pytest.mark.parametrize(("type", "status"), [(JobType.repository_list, JobStatus.queued), (JobType.attachment_pull, JobStatus.running)])
async def test_list_repository_while_a_repository_job_is_active(client, session, type, status):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  job = await add(session, Job(type=type, status=status, dataset_id=dataset.id))

  response = await client.post(f"/datasets/{dataset.id}/repository/list")
  assert response.status_code == 409
  assert response.json() == {"detail": f"Dataset {dataset.id} already has a job {status} (job {job.id})", "code": "job_in_progress"}


async def test_list_repository_during_a_sync(client, session):
  """Syncs don't touch the repository, so they don't block it."""
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  await add(session, Job(type=JobType.sync, status=JobStatus.running, dataset_id=dataset.id))

  response = await client.post(f"/datasets/{dataset.id}/repository/list")
  assert response.status_code == 202


async def test_list_repository_with_the_sync_token(client, anon_client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  token = (await client.post(f"/datasets/{dataset.id}/sync-token")).json()["token"]

  response = await anon_client.post(f"/datasets/{dataset.id}/repository/list", headers={"Authorization": f"Bearer {token}"})
  assert response.status_code == 202


async def test_repository_files(anon_client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  other = await add(session, Dataset(title="Other", repository_url=URL))
  await add(
    session,
    RepositoryFile(dataset_id=dataset.id, path="scripts/process.py", blob_sha="c" * 40, commit_sha=COMMIT),
    RepositoryFile(dataset_id=dataset.id, path="README.md", blob_sha="a" * 40, commit_sha=COMMIT),
    RepositoryFile(dataset_id=dataset.id, path="notes/events.csv", blob_sha="b" * 40, commit_sha=COMMIT),
    RepositoryFile(dataset_id=other.id, path="other.txt", blob_sha="d" * 40, commit_sha=COMMIT),
    Attachment(dataset_id=dataset.id, path="notes/events.csv"),
    Attachment(dataset_id=other.id, path="README.md"),  # another dataset's attachment
  )

  response = await anon_client.get(f"/datasets/{dataset.id}/repository/files")
  assert response.status_code == 200
  assert response.json() == [
    {"path": "notes/events.csv", "blob_sha": "b" * 40, "commit_sha": COMMIT, "attached": True},
    {
      "path": "README.md",
      "blob_sha": "a" * 40,
      "commit_sha": COMMIT,
      "attached": False,
    },  # sorted like `GET /datasets/{dataset_id}/files`, with the database's collation
    {"path": "scripts/process.py", "blob_sha": "c" * 40, "commit_sha": COMMIT, "attached": False},
  ]


async def test_repository_files_before_a_listing(anon_client, session):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  response = await anon_client.get(f"/datasets/{dataset.id}/repository/files")
  assert (response.status_code, response.json()) == (200, [])


async def test_repository_files_of_a_missing_dataset(anon_client):
  response = await anon_client.get("/datasets/999999/repository/files")
  assert response.status_code == 404


# changing `repository_url`


async def paths(session, dataset_id: int) -> list[str]:
  query = select(RepositoryFile.path).where(RepositoryFile.dataset_id == dataset_id).order_by(col(RepositoryFile.path))
  return list((await session.exec(query)).all())


@pytest.mark.parametrize(
  ("change", "kept"),
  [
    ({"repository_url": "https://github.com/LeXPLORE-Platform/other"}, False),
    ({"repository_url": None}, False),
    ({"repository_url": URL}, True),
    ({"title": "New title"}, True),
  ],
  ids=["new url", "cleared", "same url", "other field"],
)
async def test_changing_repository_url_empties_the_listing(client, session, change, kept):
  dataset = await add(session, Dataset(title="Meteostation", repository_url=URL))
  await add(session, RepositoryFile(dataset_id=dataset.id, path="README.md", blob_sha="a" * 40, commit_sha=COMMIT))

  response = await client.patch(f"/datasets/{dataset.id}", json=change)
  assert response.status_code == 200
  assert await paths(session, dataset.id) == (["README.md"] if kept else [])
