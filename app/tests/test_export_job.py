"""The export job, against the test S3 server (docker-compose.test.yml), whose `exports` bucket is private."""

import asyncio
import io
import os
import uuid
import zipfile
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api import app
from app.database import get_session
from app.enums import FileStatus
from app.export_bucket import run
from app.export_settings import export_bucket
from app.models import Dataset, File, Job

T0 = datetime(2024, 1, 1, tzinfo=UTC)
SECRET = "test-admin-secret"


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path))
  return tmp_path


@pytest.fixture
async def worker_client(worker_engine) -> AsyncGenerator[AsyncClient]:
  """An API client on the same committed schema as the worker."""

  async def session():
    async with AsyncSession(worker_engine) as session:
      yield session

  app.dependency_overrides[get_session] = session
  async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
    yield client
  app.dependency_overrides.clear()


@pytest.fixture
async def bucket(s3_endpoint, monkeypatch) -> AsyncGenerator[str]:
  """The test server's export bucket, with a prefix of its own for this test, emptied at the end. Returns the prefix."""
  prefix = f"test/{uuid.uuid4().hex[:12]}"
  for name, value in {
    "EXPORT_S3_ENDPOINT": s3_endpoint,
    "EXPORT_S3_BUCKET": "exports",
    "EXPORT_S3_PREFIX": prefix,
    "EXPORT_S3_ACCESS_KEY_ID": "test-admin",
    "EXPORT_S3_SECRET_ACCESS_KEY": SECRET,
  }.items():
    monkeypatch.setenv(name, value)
  config = export_bucket()  # now, as a test may change the settings
  yield prefix
  await run(config, "empty the test prefix", "purge", f"exports:{config.bucket}/{prefix}")


async def objects(prefix: str) -> list[str]:
  config = export_bucket()
  listing = await run(config, "list the test prefix", "lsf", "--recursive", f"exports:{config.bucket}/{prefix}")
  return listing.splitlines()


@pytest.fixture
async def dataset(worker_engine, filesystem) -> tuple[Dataset, dict[str, File]]:
  """A dataset with three processed monthly files in its archive, one in a subfolder, and a failed file. Files by path."""
  async with AsyncSession(worker_engine, expire_on_commit=False) as session:
    dataset = Dataset(title="Thermistor chain", time_start=T0, time_end=T0 + timedelta(days=90), version=3)
    session.add(dataset)
    await session.commit()

    files = {}
    for month, path in enumerate(["L2_202401.nc", "L2_202402.nc", "2024/L2_202403.nc"]):
      start = T0 + timedelta(days=30 * month)
      files[path] = File(
        dataset_id=dataset.id, path=path, size=0, modified_at=T0, status=FileStatus.ok, time_start=start, time_end=start + timedelta(days=29)
      )
    files["failed.nc"] = File(dataset_id=dataset.id, path="failed.nc", size=0, modified_at=T0, status=FileStatus.failed)

    archive = filesystem / "raw" / str(dataset.id)
    for path, file in files.items():
      content = os.urandom(1000 + len(path)) + path.encode()
      (archive / path).parent.mkdir(parents=True, exist_ok=True)
      (archive / path).write_bytes(content)
      file.size = len(content)
      session.add(file)
    await session.commit()
  return dataset, files


async def run_export(worker_client, make_worker, **request) -> tuple[dict, Job]:
  """Creates an export through the API, runs its job, and returns the export as the API shows it, and the job."""
  response = await worker_client.post("/exports", json=request)
  assert response.status_code == 202, response.json()
  await make_worker().run_once()
  export = (await worker_client.get(f"/exports/{response.json()['id']}")).json()
  job = (await worker_client.get(f"/jobs/{export['job_id']}")).json()
  return export, job


async def download(worker_client, export: dict) -> zipfile.ZipFile:
  """Follows the download route's redirect anonymously, like a browser would."""
  response = await worker_client.get(export["download_url"])
  assert response.status_code == 307
  async with httpx.AsyncClient() as anonymous:
    zip_response = await anonymous.get(response.headers["location"])
  assert zip_response.status_code == 200
  return zipfile.ZipFile(io.BytesIO(zip_response.content))


def assert_zip_holds(zip_file: zipfile.ZipFile, archive: Path, paths: list[str]) -> None:
  assert sorted(zip_file.namelist()) == sorted(paths)
  for info in zip_file.infolist():
    assert info.compress_type == zipfile.ZIP_STORED
    assert zip_file.read(info) == (archive / info.filename).read_bytes()


def temporary_files(filesystem: Path) -> list[Path]:
  return [path for path in (filesystem / "tmp" / "exports").rglob("*")] if (filesystem / "tmp" / "exports").exists() else []


async def test_export_of_a_period(worker_client, make_worker, bucket, dataset, filesystem):
  ds, _ = dataset
  export, job = await run_export(worker_client, make_worker, dataset_id=ds.id, start="2024-01-15", end="2024-02-15")

  assert job["status"] == "succeeded", job["error"]
  assert (export["status"], export["file_count"], export["error"]) == ("ready", 2, None)
  assert job["result"]["key"] == f"{bucket}/{export['id']}.zip"
  assert await objects(bucket) == [f"{export['id']}.zip"]
  expires_at = datetime.fromisoformat(export["expires_at"])
  assert expires_at - datetime.fromisoformat(export["ready_at"]) == timedelta(hours=2)

  zip_file = await download(worker_client, export)
  assert export["size"] == len(zip_file.fp.getvalue())  # type: ignore[union-attr]
  assert_zip_holds(zip_file, filesystem / "raw" / str(ds.id), ["L2_202401.nc", "L2_202402.nc"])
  assert temporary_files(filesystem) == []


async def test_export_of_listed_files_keeps_their_folders(worker_client, make_worker, bucket, dataset, filesystem):
  ds, files = dataset
  file_ids = [files["2024/L2_202403.nc"].id, files["L2_202401.nc"].id]
  export, job = await run_export(worker_client, make_worker, dataset_id=ds.id, file_ids=file_ids)

  assert job["status"] == "succeeded", job["error"]
  zip_file = await download(worker_client, export)
  assert_zip_holds(zip_file, filesystem / "raw" / str(ds.id), ["2024/L2_202403.nc", "L2_202401.nc"])


async def test_the_bucket_is_private(worker_client, make_worker, bucket, dataset, s3_endpoint):
  ds, _ = dataset
  export, _ = await run_export(worker_client, make_worker, dataset_id=ds.id)
  async with httpx.AsyncClient() as anonymous:
    response = await anonymous.get(f"{s3_endpoint}/exports/{bucket}/{export['id']}.zip")
  assert response.status_code == 403


async def test_a_dataset_that_changed_fails_the_export(worker_engine, worker_client, make_worker, bucket, dataset, filesystem):
  ds, _ = dataset
  response = await worker_client.post("/exports", json={"dataset_id": ds.id})
  async with AsyncSession(worker_engine) as session:
    stored = await session.get(Dataset, ds.id)
    stored.version += 1  # type: ignore[union-attr]
    await session.commit()
  await make_worker().run_once()

  export = (await worker_client.get(f"/exports/{response.json()['id']}")).json()
  assert (export["status"], export["error"]) == ("failed", f"Dataset {ds.id} changed while the export was queued")
  download_response = await worker_client.get(f"/exports/{export['id']}/download")
  assert download_response.status_code == 404
  assert download_response.json()["code"] == "export_failed"
  assert await objects(bucket) == []
  assert temporary_files(filesystem) == []


async def test_a_file_missing_from_the_archive_fails_the_export(worker_client, make_worker, bucket, dataset, filesystem):
  ds, _ = dataset
  (filesystem / "raw" / str(ds.id) / "L2_202402.nc").unlink()
  export, job = await run_export(worker_client, make_worker, dataset_id=ds.id)
  assert job["status"] == "failed"
  assert export["error"] == f"Files missing from the archive of dataset {ds.id}: L2_202402.nc. Sync the dataset first."
  assert await objects(bucket) == []


async def test_without_a_configured_bucket_the_export_fails(worker_client, make_worker, dataset, monkeypatch):
  for name in ["EXPORT_S3_BUCKET", "EXPORT_S3_ACCESS_KEY_ID", "EXPORT_S3_SECRET_ACCESS_KEY"]:
    monkeypatch.delenv(name, raising=False)
  ds, _ = dataset
  export, _ = await run_export(worker_client, make_worker, dataset_id=ds.id)
  assert export["status"] == "failed"
  assert export["error"] == "The export bucket isn't configured: set EXPORT_S3_BUCKET, EXPORT_S3_ACCESS_KEY_ID, EXPORT_S3_SECRET_ACCESS_KEY"


async def test_a_failed_upload_doesnt_show_the_secret(worker_client, make_worker, bucket, dataset, filesystem, monkeypatch):
  monkeypatch.setenv("EXPORT_S3_SECRET_ACCESS_KEY", "wrong-secret")
  ds, _ = dataset
  export, job = await run_export(worker_client, make_worker, dataset_id=ds.id)
  assert job["status"] == "failed"
  assert export["error"].startswith("Couldn't upload the export: ")
  assert "wrong-secret" not in export["error"] + job["log"]
  assert temporary_files(filesystem) == []


async def test_credentials_are_never_on_the_command_line(worker_client, make_worker, bucket, dataset, monkeypatch):
  commands: list[tuple[str, ...]] = []
  create = asyncio.create_subprocess_exec

  async def recording(*args, **kwargs):
    commands.append(args)
    return await create(*args, **kwargs)

  monkeypatch.setattr("app.export_bucket.asyncio.create_subprocess_exec", recording)
  ds, _ = dataset
  _, job = await run_export(worker_client, make_worker, dataset_id=ds.id)
  assert job["status"] == "succeeded", job["error"]
  assert [args[1] for args in commands] == ["copyto", "link"]
  assert not any(SECRET in arg or "test-admin" in arg for args in commands for arg in args)
  assert SECRET not in job["log"]


async def test_a_cancelled_export_deletes_its_zip(worker_engine, worker_client, make_worker, bucket, dataset, filesystem, monkeypatch):
  async def slow_upload(*args):
    await asyncio.sleep(30)

  monkeypatch.setattr("app.worker.handlers.export.upload", slow_upload)
  ds, _ = dataset
  response = await worker_client.post("/exports", json={"dataset_id": ds.id})
  await make_worker(job_timeout=0.5).run_once()

  export = (await worker_client.get(f"/exports/{response.json()['id']}")).json()
  assert export["status"] == "failed"
  assert export["error"].startswith("Cancelled after running longer than the job timeout")
  assert temporary_files(filesystem) == []
  assert await objects(bucket) == []
