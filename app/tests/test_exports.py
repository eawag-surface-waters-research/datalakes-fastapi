from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from app.enums import DatasetKind, ExportStatus, FileStatus, JobStatus, JobType
from app.exports import export_id
from app.models import Dataset, Export, File, Job
from app.schemas.exports import MAX_EXPORT_FILES

T0 = datetime(2024, 1, 1, tzinfo=UTC)
PRESIGNED = "http://s3.test/exports/abc.zip?X-Amz-Signature=x"


async def add_dataset(session, **values) -> Dataset:
  values = {"title": "Thermistor chain", "time_start": T0, "time_end": T0 + timedelta(days=90), "version": 3, **values}
  dataset = Dataset(**values)
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return dataset


async def add_file(session, dataset_id, path, month: int, status=FileStatus.ok, size=1000) -> File:
  """A file covering the month `month` days after T0 (one month = 30 days)."""
  start = T0 + timedelta(days=30 * month)
  file = File(
    dataset_id=dataset_id,
    path=path,
    size=size,
    modified_at=T0,
    status=status,
    time_start=start if status == FileStatus.ok else None,
    time_end=start + timedelta(days=30) - timedelta(minutes=10) if status == FileStatus.ok else None,
  )
  session.add(file)
  await session.commit()
  await session.refresh(file)
  return file


@pytest.fixture
async def dataset(session) -> Dataset:
  return await add_dataset(session)


@pytest.fixture
async def files(session, dataset) -> list[File]:
  """Three processed files, one per month, and one of each other status."""
  ok = [await add_file(session, dataset.id, f"L2/L2_2024{m + 1:02d}.nc", m, size=100 * (m + 1)) for m in range(3)]
  await add_file(session, dataset.id, "L2/new.nc", 0, status=FileStatus.new)
  await add_file(session, dataset.id, "L2/failed.nc", 0, status=FileStatus.failed)
  await add_file(session, dataset.id, "README.md", 0, status=FileStatus.ignored)
  return ok


async def add_export(session, dataset, status: ExportStatus, **values) -> Export:
  """
  An export of the dataset's whole period, as the worker would leave it in `status`.
  Until it's ready, the export stays `queued` and its job has the state: queued, running, or failed with the error.
  """
  job_status = {ExportStatus.running: JobStatus.running, ExportStatus.failed: JobStatus.failed}.get(status, JobStatus.queued)
  job = Job(type=JobType.export, dataset_id=dataset.id, status=job_status, progress=values.pop("progress", None), error=values.pop("error", None))
  session.add(job)
  await session.flush()
  export = Export(
    id=export_id(dataset.id, dataset.version, dataset.time_start, dataset.time_end, None),
    dataset_id=dataset.id,
    version=dataset.version,
    start=dataset.time_start,
    end=dataset.time_end,
    status=status if status in (ExportStatus.ready, ExportStatus.expired) else ExportStatus.queued,
    job_id=job.id,
    **values,
  )
  session.add(export)
  await session.commit()
  await session.refresh(export)
  return export


def ready(expires_in=timedelta(hours=1)) -> dict:
  now = datetime.now(UTC)
  return {"file_count": 3, "size": 620, "key": "exports/x.zip", "presigned_url": PRESIGNED, "ready_at": now, "expires_at": now + expires_in}


async def jobs(session) -> list[Job]:
  return list((await session.exec(select(Job).order_by(Job.id))).all())  # type: ignore[arg-type]


# --- estimate ---


async def test_estimate_counts_processed_files_overlapping_the_period(client, dataset, files):
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id, "start": "2024-02-15", "end": "2024-03-01"})
  assert response.status_code == 200
  assert response.json() == {"files": 2, "size": 200 + 300, "existing": None}


async def test_estimate_of_the_whole_dataset(client, dataset, files):
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id})
  assert response.json() == {"files": 3, "size": 600, "existing": None}


async def test_estimate_names_a_ready_identical_export(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.ready, **ready())
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id})
  assert response.json()["existing"] == export.id


@pytest.mark.parametrize("status", [ExportStatus.queued, ExportStatus.failed])
async def test_estimate_ignores_unready_exports(client, session, dataset, files, status):
  await add_export(session, dataset, status)
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id})
  assert response.json()["existing"] is None


async def test_estimate_ignores_expired_exports(client, session, dataset, files):
  await add_export(session, dataset, ExportStatus.ready, **ready(expires_in=-timedelta(minutes=1)))
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id})
  assert response.json()["existing"] is None


async def test_estimate_of_listed_files(client, dataset, files):
  response = await client.post("/exports/estimate", json={"dataset_id": dataset.id, "file_ids": [files[2].id, files[0].id, files[0].id]})
  assert response.json() == {"files": 2, "size": 400, "existing": None}


# --- create ---


async def test_create_queues_an_export_job(client, session, dataset, files):
  response = await client.post("/exports", json={"dataset_id": dataset.id, "start": "2024-02-15"})
  assert response.status_code == 202
  body = response.json()
  [job] = await jobs(session)
  assert (job.type, job.dataset_id, job.params) == (JobType.export, dataset.id, {"export_id": body["id"]})
  assert body["id"] == export_id(dataset.id, 3, datetime(2024, 2, 15, tzinfo=UTC), dataset.time_end, None)
  assert body["status"] == "queued"
  assert body["job_id"] == job.id
  assert body["version"] == 3
  assert body["start"] == "2024-02-15T00:00:00Z"
  assert body["end"] == dataset.time_end.isoformat().replace("+00:00", "Z")
  assert body["file_ids"] is None
  assert body["download_url"] is None
  assert "url" not in body


async def test_identical_request_returns_the_same_export(client, session, dataset, files):
  first = await client.post("/exports", json={"dataset_id": dataset.id})
  explicit = {"dataset_id": dataset.id, "start": dataset.time_start.isoformat(), "end": dataset.time_end.isoformat()}
  second = await client.post("/exports", json=explicit)
  assert second.status_code == 202
  assert second.json()["id"] == first.json()["id"]
  assert len(await jobs(session)) == 1


async def test_a_ready_export_is_returned_with_200(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.ready, **ready())
  response = await client.post("/exports", json={"dataset_id": dataset.id})
  assert response.status_code == 200
  body = response.json()
  assert (body["id"], body["status"], body["progress"]) == (export.id, "ready", 1)
  assert body["download_url"] == f"/exports/{export.id}/download"
  assert "presigned_url" not in body and "key" not in body
  assert len(await jobs(session)) == 1  # only the one add_export created


@pytest.mark.parametrize(
  "status, values",
  [(ExportStatus.failed, {"error": "Dataset changed"}), (ExportStatus.expired, {}), (ExportStatus.ready, ready(expires_in=-timedelta(seconds=1)))],
)
async def test_failed_or_expired_export_is_prepared_again(client, session, dataset, files, status, values):
  export = await add_export(session, dataset, status, **values)
  response = await client.post("/exports", json={"dataset_id": dataset.id})
  assert response.status_code == 202
  body = response.json()
  new_job = (await jobs(session))[-1]
  assert (body["id"], body["status"], body["job_id"], body["error"]) == (export.id, "queued", new_job.id, None)
  assert (body["file_count"], body["size"], body["ready_at"], body["expires_at"]) == (None, None, None, None)
  await session.refresh(export)
  assert (export.key, export.presigned_url) == (None, None)


async def test_new_version_creates_a_new_export(client, session, dataset, files):
  first = (await client.post("/exports", json={"dataset_id": dataset.id})).json()
  dataset.version += 1
  await session.commit()
  second = (await client.post("/exports", json={"dataset_id": dataset.id})).json()
  assert second["id"] != first["id"]
  assert second["version"] == 4


async def test_create_from_listed_files(client, session, dataset, files):
  response = await client.post("/exports", json={"dataset_id": dataset.id, "file_ids": [files[2].id, files[0].id]})
  assert response.status_code == 202
  body = response.json()
  assert (body["start"], body["end"], body["file_ids"]) == (None, None, [files[0].id, files[2].id])
  same = await client.post("/exports", json={"dataset_id": dataset.id, "file_ids": [files[0].id, files[2].id]})
  assert same.json()["id"] == body["id"]
  duplicated = await client.post("/exports", json={"dataset_id": dataset.id, "file_ids": [files[2].id, files[0].id, files[2].id]})
  assert (duplicated.json()["id"], duplicated.json()["file_ids"]) == (body["id"], [files[0].id, files[2].id])
  assert len(await jobs(session)) == 1


async def test_listed_files_and_period_are_different_exports(client, dataset, files):
  by_files = (await client.post("/exports", json={"dataset_id": dataset.id, "file_ids": [f.id for f in files]})).json()
  by_period = (await client.post("/exports", json={"dataset_id": dataset.id})).json()
  assert by_files["id"] != by_period["id"]


# --- request errors ---


@pytest.mark.parametrize("route", ["/exports", "/exports/estimate"])
@pytest.mark.parametrize(
  "body, message",
  [
    ({"file_ids": [1], "start": "2024-01-01"}, "file_ids can't be combined with start or end"),
    ({"file_ids": [1], "end": "2024-01-01"}, "file_ids can't be combined with start or end"),
    ({"file_ids": []}, "file_ids: List should have at least 1 item"),
    ({"file_ids": list(range(MAX_EXPORT_FILES + 1))}, f"file_ids: List should have at most {MAX_EXPORT_FILES} items"),
    ({"start": "yesterday"}, "start: Input should be a date"),
  ],
)
async def test_invalid_requests(client, dataset, route, body, message):
  response = await client.post(route, json={"dataset_id": dataset.id, **body})
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"
  assert message in response.json()["detail"]


async def test_start_after_end(client, dataset, files):
  response = await client.post("/exports", json={"dataset_id": dataset.id, "start": "2024-03-01", "end": "2024-02-01"})
  assert response.status_code == 400
  assert response.json()["code"] == "invalid_time_range"


@pytest.mark.parametrize("route", ["/exports", "/exports/estimate"])
async def test_listed_files_must_be_processed_files_of_the_dataset(client, session, dataset, files, route):
  other = await add_dataset(session)
  foreign = await add_file(session, other.id, "other.nc", 0)
  by_path = {f.path: f.id for f in (await session.exec(select(File).where(File.dataset_id == dataset.id))).all()}
  file_ids = [files[0].id, foreign.id, 999999, by_path["L2/new.nc"], by_path["L2/failed.nc"], by_path["README.md"]]
  response = await client.post(route, json={"dataset_id": dataset.id, "file_ids": file_ids})
  assert response.status_code == 400
  assert response.json() == {
    "code": "invalid_files",
    "detail": f"Files not in dataset {dataset.id}: {', '.join(str(i) for i in sorted([foreign.id, 999999]))}. "
    f"Files not processed yet: {by_path['L2/new.nc']}. "
    f"Files that failed their checks: {', '.join(str(i) for i in sorted([by_path['L2/failed.nc'], by_path['README.md']]))}",
  }
  assert await jobs(session) == []


@pytest.mark.parametrize("route", ["/exports", "/exports/estimate"])
async def test_unknown_dataset(client, route):
  response = await client.post(route, json={"dataset_id": 999})
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"


@pytest.mark.parametrize("route", ["/exports", "/exports/estimate"])
async def test_link_dataset(client, session, route):
  link = await add_dataset(session, kind=DatasetKind.link, external_url="https://example.org", time_start=None, time_end=None)
  response = await client.post(route, json={"dataset_id": link.id})
  assert response.status_code == 404
  assert response.json()["code"] == "link_dataset"


async def test_dataset_without_data(client, session):
  dataset = await add_dataset(session, time_start=None, time_end=None)
  response = await client.post("/exports", json={"dataset_id": dataset.id})
  assert response.status_code == 404
  assert response.json() == {"code": "no_data", "detail": f"Dataset {dataset.id} has no data yet. Sync it first."}


async def test_period_without_files(client, session, dataset, files):
  response = await client.post("/exports", json={"dataset_id": dataset.id, "start": "2023-01-01", "end": "2023-12-31"})
  assert response.status_code == 404
  assert response.json()["code"] == "no_data"
  assert await jobs(session) == []


# --- status ---


async def test_status_of_a_running_export_has_its_jobs_progress(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.running, progress=0.4)
  response = await client.get(f"/exports/{export.id}")
  assert response.status_code == 200
  assert (response.json()["status"], response.json()["progress"]) == ("running", 0.4)


async def test_status_of_a_ready_export(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.ready, **ready())
  body = (await client.get(f"/exports/{export.id}")).json()
  assert (body["status"], body["file_count"], body["size"]) == ("ready", 3, 620)
  assert body["download_url"] == f"/exports/{export.id}/download"


async def test_a_ready_export_past_its_expiry_is_shown_as_expired(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.ready, **ready(expires_in=-timedelta(seconds=1)))
  body = (await client.get(f"/exports/{export.id}")).json()
  assert (body["status"], body["progress"], body["download_url"]) == ("expired", None, None)


@pytest.mark.parametrize(
  "job_status, job_error, error",
  [
    (JobStatus.failed, "Dataset 1 changed while the export was queued", "Dataset 1 changed while the export was queued"),
    (JobStatus.cancelled, None, "The export was cancelled"),
    (
      JobStatus.cancelled,
      "Cancelled after running longer than the job timeout of 600 s",
      "Cancelled after running longer than the job timeout of 600 s",
    ),
  ],
)
async def test_an_export_fails_with_its_job(client, session, dataset, files, job_status, job_error, error):
  export = await add_export(session, dataset, ExportStatus.queued)
  job = await session.get(Job, export.job_id)
  job.status, job.error = job_status, job_error
  await session.commit()
  body = (await client.get(f"/exports/{export.id}")).json()
  assert (body["status"], body["error"], body["download_url"]) == ("failed", error, None)


async def test_an_export_whose_job_was_requeued_is_queued(client, session, dataset, files):
  """The worker stopped while running the job, and queued it again."""
  export = await add_export(session, dataset, ExportStatus.running, progress=0.4)
  job = await session.get(Job, export.job_id)
  job.status, job.progress = JobStatus.queued, None
  await session.commit()
  assert (await client.get(f"/exports/{export.id}")).json()["status"] == "queued"


async def test_an_export_whose_job_was_deleted_failed(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.queued)
  await session.delete(await session.get(Job, export.job_id))
  await session.commit()
  await session.refresh(export)
  body = (await client.get(f"/exports/{export.id}")).json()
  assert (body["status"], body["error"]) == ("failed", "The export's job was deleted")


async def test_an_export_whose_job_was_cancelled_is_prepared_again(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.queued)
  job = await session.get(Job, export.job_id)
  job.status = JobStatus.cancelled
  await session.commit()
  response = await client.post("/exports", json={"dataset_id": dataset.id})
  assert response.status_code == 202
  assert (response.json()["status"], response.json()["error"]) == ("queued", None)
  assert response.json()["job_id"] != job.id


async def test_status_of_an_unknown_export(client):
  response = await client.get("/exports/0123456789abcdef")
  assert response.status_code == 404
  assert response.json() == {"code": "not_found", "detail": "Export 0123456789abcdef not found"}


# --- download ---


async def test_download_redirects_and_counts(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.ready, **ready())
  for _ in range(2):
    response = await client.get(f"/exports/{export.id}/download")
    assert response.status_code == 307
    assert response.headers["location"] == PRESIGNED
  await session.refresh(dataset)
  assert dataset.downloads == 2


async def test_download_of_a_running_export(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.running, progress=0.4)
  response = await client.get(f"/exports/{export.id}/download")
  assert response.status_code == 409
  assert response.json() == {"code": "export_not_ready", "detail": f"Export {export.id} is still running (40 %)"}


async def test_download_of_a_queued_export(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.queued)
  response = await client.get(f"/exports/{export.id}/download")
  assert response.status_code == 409
  assert response.json()["detail"] == f"Export {export.id} is still queued"


@pytest.mark.parametrize("status, values", [(ExportStatus.expired, {}), (ExportStatus.ready, ready(expires_in=-timedelta(seconds=1)))])
async def test_download_of_an_expired_export(client, session, dataset, files, status, values):
  export = await add_export(session, dataset, status, **values)
  response = await client.get(f"/exports/{export.id}/download")
  assert response.status_code == 404
  assert response.json() == {"code": "export_expired", "detail": f"Export {export.id} has expired. Create it again with POST /exports."}
  await session.refresh(dataset)
  assert dataset.downloads == 0


async def test_download_of_a_failed_export(client, session, dataset, files):
  export = await add_export(session, dataset, ExportStatus.failed, error="Dataset 1 changed while the export was queued.")
  response = await client.get(f"/exports/{export.id}/download")
  assert response.status_code == 404
  assert response.json() == {
    "code": "export_failed",
    "detail": f"Export {export.id} failed: Dataset 1 changed while the export was queued. Create it again with POST /exports.",
  }


async def test_download_of_an_unknown_export(client):
  response = await client.get("/exports/0123456789abcdef/download")
  assert response.status_code == 404
  assert response.json()["code"] == "not_found"


# --- docs ---


async def test_export_routes_are_in_the_public_spec(client):
  paths = (await client.get("/openapi.json")).json()["paths"]
  assert {"/exports", "/exports/estimate", "/exports/{export_id}", "/exports/{export_id}/download"} <= set(paths)
