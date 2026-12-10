from datetime import UTC, datetime

import pytest
from sqlmodel import col, select

from app.enums import DatasetKind, JobStatus, JobType
from app.models import Job
from app.tests.test_sync import add_dataset, add_job, add_variable

NO_VARIABLES = "has no variables. Fetch, inspect and create the variables, then rebuild it."


async def rebuildable(session) -> int:
  dataset = await add_dataset(session, with_source=False)
  await add_variable(session, dataset.id)
  return dataset.id


async def run_jobs(session, run_id: int) -> list[Job]:
  return list((await session.exec(select(Job).where(Job.run_id == run_id).order_by(col(Job.dataset_id)))).all())


async def set_status(session, job: Job, status: JobStatus, error: str | None = None, finished_at: datetime | None = None) -> None:
  job.status, job.error = status, error
  job.finished_at = finished_at or (datetime.now(UTC) if status not in (JobStatus.queued, JobStatus.running) else None)
  session.add(job)
  await session.commit()


async def test_regenerate_all(client, session):
  a, b = await rebuildable(session), await rebuildable(session)
  without_variables = (await add_dataset(session)).id
  busy = await rebuildable(session)
  active = await add_job(session, busy, type=JobType.sync, status=JobStatus.running)
  await add_dataset(session, kind=DatasetKind.link, with_source=False)

  response = await client.post("/admin/regenerate", json={"all": True})
  assert response.status_code == 202
  run = response.json()
  assert run == {
    "id": run["id"],
    "status": "running",
    "all": True,
    "dataset_ids": None,
    "total": 2,
    "done": 0,
    "failed": 0,
    "cancelled": 0,
    "remaining": 2,
    "failures": [],
    "skipped": [  # the link dataset isn't listed
      {"dataset_id": without_variables, "code": "no_variables", "detail": f"Dataset {without_variables} {NO_VARIABLES}"},
      {"dataset_id": busy, "code": "job_in_progress", "detail": f"Dataset {busy} already has a job running (job {active.id})"},
    ],
    "created_at": run["created_at"],
    "finished_at": None,
  }
  jobs = await run_jobs(session, run["id"])
  assert [(job.dataset_id, job.type, job.status) for job in jobs] == [(a, JobType.rebuild, JobStatus.queued), (b, JobType.rebuild, JobStatus.queued)]


async def test_regenerate_a_list(client, session):
  a, b = await rebuildable(session), await rebuildable(session)
  link = (await add_dataset(session, kind=DatasetKind.link, with_source=False)).id
  await rebuildable(session)  # not asked for

  response = await client.post("/admin/regenerate", json={"dataset_ids": [b, 999_999, a, link, b]})
  assert response.status_code == 202
  run = response.json()
  assert (run["all"], run["dataset_ids"], run["total"]) == (False, [b, 999_999, a, link], 2)
  assert run["skipped"] == [
    {"dataset_id": 999_999, "code": "not_found", "detail": "Dataset 999999 not found"},
    {"dataset_id": link, "code": "link_dataset", "detail": f"Dataset {link} is a link dataset and can't be rebuilt"},
  ]
  assert sorted(job.dataset_id for job in await run_jobs(session, run["id"])) == sorted([a, b])


async def test_regenerate_with_every_dataset_skipped_is_finished(client, session):
  response = await client.post("/admin/regenerate", json={"dataset_ids": [999_999]})
  assert response.status_code == 202
  run = response.json()
  assert (run["status"], run["total"], run["finished_at"]) == ("finished", 0, run["created_at"])


@pytest.mark.parametrize(
  "body",
  [{}, {"all": False}, {"all": True, "dataset_ids": [1]}, {"dataset_ids": []}, {"dataset_ids": None}],
)
async def test_regenerate_needs_all_or_a_list(client, body):
  response = await client.post("/admin/regenerate", json=body)
  assert response.status_code == 422
  assert response.json()["code"] == "validation_error"


async def test_only_one_run_at_a_time(client, session):
  a, b = await rebuildable(session), await rebuildable(session)
  first = (await client.post("/admin/regenerate", json={"dataset_ids": [a, b]})).json()
  jobs = await run_jobs(session, first["id"])
  await set_status(session, jobs[0], JobStatus.succeeded)

  response = await client.post("/admin/regenerate", json={"all": True})
  assert response.status_code == 409
  assert response.json() == {"detail": f"Regenerate run {first['id']} is still running (1 of 2 done)", "code": "run_in_progress"}

  # once its jobs have ended, a new run can start
  await set_status(session, jobs[1], JobStatus.failed, error="boom")
  assert (await client.post("/admin/regenerate", json={"all": True})).status_code == 202


async def test_a_runs_jobs_block_other_jobs_of_its_datasets(client, session):
  a = await rebuildable(session)
  run = (await client.post("/admin/regenerate", json={"dataset_ids": [a]})).json()
  response = await client.post(f"/datasets/{a}/rebuild")
  assert response.status_code == 409
  job = (await run_jobs(session, run["id"]))[0]
  assert response.json()["detail"] == f"Dataset {a} already has a job queued (job {job.id})"


async def test_progress_comes_from_the_jobs(client, session):
  ids = [await rebuildable(session) for _ in range(4)]
  run = (await client.post("/admin/regenerate", json={"dataset_ids": ids})).json()
  jobs = await run_jobs(session, run["id"])
  await set_status(session, jobs[0], JobStatus.succeeded, finished_at=datetime(2024, 11, 3, 1, 0, tzinfo=UTC))
  await set_status(session, jobs[1], JobStatus.failed, error="Nothing was built", finished_at=datetime(2024, 11, 3, 2, 0, tzinfo=UTC))
  await set_status(session, jobs[2], JobStatus.running)

  response = await client.get(f"/admin/regenerate/{run['id']}")
  assert response.status_code == 200
  body = response.json()
  assert (body["status"], body["total"], body["done"], body["failed"], body["cancelled"], body["remaining"]) == ("running", 4, 1, 1, 0, 2)
  assert body["failures"] == [{"dataset_id": ids[1], "job_id": jobs[1].id, "error": "Nothing was built"}]
  assert body["finished_at"] is None

  await set_status(session, jobs[2], JobStatus.succeeded, finished_at=datetime(2024, 11, 3, 1, 30, tzinfo=UTC))
  await set_status(session, jobs[3], JobStatus.succeeded, finished_at=datetime(2024, 11, 3, 1, 15, tzinfo=UTC))
  body = (await client.get(f"/admin/regenerate/{run['id']}")).json()
  assert (body["status"], body["done"], body["remaining"]) == ("finished", 3, 0)
  assert body["finished_at"] == "2024-11-03T02:00:00Z"  # the last job to end


async def test_get_unknown_run(client):
  response = await client.get("/admin/regenerate/999999")
  assert response.status_code == 404
  assert response.json() == {"detail": "Regenerate run 999999 not found", "code": "not_found"}


async def test_stop_cancels_the_queued_jobs(client, session):
  ids = [await rebuildable(session) for _ in range(3)]
  run = (await client.post("/admin/regenerate", json={"dataset_ids": ids})).json()
  jobs = await run_jobs(session, run["id"])
  await set_status(session, jobs[0], JobStatus.succeeded)
  await set_status(session, jobs[1], JobStatus.running)
  other = await add_job(session, await rebuildable(session), type=JobType.sync)  # not part of the run

  response = await client.post(f"/admin/regenerate/{run['id']}/stop")
  assert response.status_code == 200
  body = response.json()
  assert (body["status"], body["done"], body["cancelled"], body["remaining"]) == ("running", 1, 1, 1)  # the running job goes on

  await session.refresh(jobs[2])
  assert jobs[2].status == JobStatus.cancelled
  assert jobs[2].log.endswith(f"Was cancelled when regenerate run {run['id']} was stopped")
  await session.refresh(other)
  assert other.status == JobStatus.queued

  await set_status(session, jobs[1], JobStatus.succeeded)
  body = (await client.get(f"/admin/regenerate/{run['id']}")).json()
  assert (body["status"], body["done"], body["cancelled"]) == ("stopped", 2, 1)

  # stopping it again changes nothing
  assert (await client.post(f"/admin/regenerate/{run['id']}/stop")).json() == body


async def test_stop_unknown_run(client):
  response = await client.post("/admin/regenerate/999999/stop")
  assert response.status_code == 404
