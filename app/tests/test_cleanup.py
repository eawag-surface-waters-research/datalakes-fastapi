"""The cleanup job's deletion of old jobs. Its deletion of expired exports is tested in test_export_job.py."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.enums import JobStatus, JobType
from app.models import Job, RegenerateRun

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def no_bucket(monkeypatch) -> None:
  """Without an export bucket, the export step fails, so these tests don't need S3. The jobs are deleted anyway."""
  for name in ["EXPORT_S3_BUCKET", "EXPORT_S3_ACCESS_KEY_ID", "EXPORT_S3_SECRET_ACCESS_KEY"]:
    monkeypatch.delenv(name, raising=False)
  monkeypatch.delenv("JOB_RETENTION_DAYS", raising=False)


async def add(engine: AsyncEngine, *rows) -> list:
  async with AsyncSession(engine, expire_on_commit=False) as session:
    session.add_all(rows)
    await session.commit()
  return list(rows)


def ended(days_ago: float, status: JobStatus = JobStatus.succeeded, **values) -> Job:
  """A job that ended `days_ago` days ago."""
  finished_at = NOW - timedelta(days=days_ago)
  return Job(type=JobType.test, status=status, created_at=finished_at - timedelta(minutes=5), finished_at=finished_at, **values)


async def run_cleanup(engine: AsyncEngine, make_worker) -> Job:
  # older than every other job, so the worker takes it before the old queued jobs that a test keeps
  (job,) = await add(engine, Job(type=JobType.cleanup, created_at=NOW - timedelta(days=365)))
  await make_worker().run_once()
  async with AsyncSession(engine) as session:
    job = await session.get(Job, job.id)
  assert job is not None
  return job


async def remaining_jobs(engine: AsyncEngine) -> set[int]:
  async with AsyncSession(engine) as session:
    return set((await session.exec(select(Job.id).where(Job.type != JobType.cleanup))).all())


async def test_deletes_the_jobs_that_ended_more_than_7_days_ago(worker_engine, make_worker):
  old = await add(worker_engine, ended(8), ended(8, JobStatus.failed), ended(30, JobStatus.cancelled))
  # cancelled before it started, so without `finished_at`: its `created_at` counts
  never_started = await add(worker_engine, Job(type=JobType.test, status=JobStatus.cancelled, created_at=NOW - timedelta(days=8)))
  recent = await add(worker_engine, ended(6), ended(6, JobStatus.failed))
  # still waiting or running, however old
  active = await add(
    worker_engine,
    Job(type=JobType.test, status=JobStatus.queued, created_at=NOW - timedelta(days=30)),
    Job(type=JobType.test, status=JobStatus.running, created_at=NOW - timedelta(days=30), started_at=NOW - timedelta(days=30)),
  )

  job = await run_cleanup(worker_engine, make_worker)

  assert job.result is not None
  assert (job.result["jobs_deleted"], job.result["runs_deleted"]) == (len(old) + len(never_started), 0)
  assert await remaining_jobs(worker_engine) == {job.id for job in [*recent, *active]}
  assert "Deleted 4 jobs and 0 regenerate runs older than 7 days" in job.log


async def test_the_retention_is_configurable(worker_engine, make_worker, monkeypatch):
  monkeypatch.setenv("JOB_RETENTION_DAYS", "30")
  kept = await add(worker_engine, ended(8), ended(29))
  await add(worker_engine, ended(31))

  job = await run_cleanup(worker_engine, make_worker)

  assert job.result is not None and job.result["jobs_deleted"] == 1
  assert await remaining_jobs(worker_engine) == {job.id for job in kept}


@pytest.mark.parametrize("value", ["seven", "0", "-1", "1.5"])
async def test_an_invalid_retention_deletes_no_job(worker_engine, make_worker, monkeypatch, value):
  monkeypatch.setenv("JOB_RETENTION_DAYS", value)
  kept = await add(worker_engine, ended(30))

  job = await run_cleanup(worker_engine, make_worker)

  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("JOB_RETENTION_DAYS must be")
  assert "The export bucket isn't configured" in job.error  # the other step still ran
  assert await remaining_jobs(worker_engine) == {job.id for job in kept}


async def test_old_jobs_are_deleted_even_if_the_export_step_fails(worker_engine, make_worker):
  await add(worker_engine, ended(8))

  job = await run_cleanup(worker_engine, make_worker)

  assert job.status == JobStatus.failed
  assert job.error is not None and job.error.startswith("The export bucket isn't configured")
  assert job.result == {"jobs_deleted": 1, "runs_deleted": 0, "exports_expired": 0, "export_orphans_deleted": 0}
  assert await remaining_jobs(worker_engine) == set()


async def test_deletes_the_old_regenerate_runs_without_jobs(worker_engine, make_worker):
  old_run, run_with_recent_job, recent_run = await add(
    worker_engine,
    RegenerateRun(dataset_ids=[1], created_at=NOW - timedelta(days=9)),
    RegenerateRun(dataset_ids=[2], created_at=NOW - timedelta(days=9)),
    RegenerateRun(dataset_ids=[3], created_at=NOW - timedelta(days=1)),  # every dataset was skipped, so it never had jobs
  )
  await add(
    worker_engine,
    ended(8, run_id=old_run.id),
    ended(8, run_id=run_with_recent_job.id),
    ended(6, run_id=run_with_recent_job.id),  # keeps its run
  )

  job = await run_cleanup(worker_engine, make_worker)

  assert job.result is not None
  assert (job.result["jobs_deleted"], job.result["runs_deleted"]) == (2, 1)
  async with AsyncSession(worker_engine) as session:
    runs = set((await session.exec(select(RegenerateRun.id).order_by(col(RegenerateRun.id)))).all())
  assert runs == {run_with_recent_job.id, recent_run.id}
