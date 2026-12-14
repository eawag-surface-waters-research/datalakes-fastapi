"""
The cleanup job: deletes what's no longer needed, for a scheduler to queue regularly.
- Jobs that ended more than `JOB_RETENTION_DAYS` ago, and the regenerate runs that no longer have any job.
- Expired exports in the export bucket .

Each step runs even if one before it failed. The job then fails with the errors of the steps that failed.
"""

import os
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import exists, func
from sqlmodel import col, delete, select

from app.enums import ExportStatus, JobStatus, JobType
from app.export_bucket import ExportBucketError, list_objects
from app.export_bucket import delete as delete_objects
from app.export_settings import ExportSettingsError, export_bucket, export_ttl
from app.models import Export, Job, RegenerateRun
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams

DEFAULT_JOB_RETENTION = timedelta(days=7)
FINISHED = (JobStatus.succeeded, JobStatus.failed, JobStatus.cancelled)


def job_retention() -> timedelta:
  """How long a job is kept after it ended: `JOB_RETENTION_DAYS` in days, 7 by default."""
  value = os.getenv("JOB_RETENTION_DAYS", "").strip()
  if not value:
    return DEFAULT_JOB_RETENTION

  try:
    days = int(value)
  except ValueError:
    raise JobError(f"JOB_RETENTION_DAYS must be a whole number of days, not {value!r}") from None
  if days <= 0:
    raise JobError(f"JOB_RETENTION_DAYS must be positive, not {days}")

  return timedelta(days=days)


class CleanupResult(BaseModel):
  jobs_deleted: int = Field(default=0, description="Jobs that ended more than `JOB_RETENTION_DAYS` ago, deleted")
  runs_deleted: int = Field(default=0, description="Regenerate runs older than `JOB_RETENTION_DAYS` without any job left, deleted")
  exports_expired: int = Field(default=0, description="Exports past their `expires_at`, whose zip was deleted and that were marked `expired`")
  export_orphans_deleted: int = Field(default=0, description="Zips older than `EXPORT_TTL` that no ready export pointed to, deleted")


class CleanupHandler(Handler[NoParams]):
  """Deletes old jobs and expired exports. See the module's docstring."""

  type = JobType.cleanup
  params_model = NoParams

  async def run(self, context: JobContext, params: NoParams) -> CleanupResult:
    result = CleanupResult()
    errors = []
    for step in (delete_old_jobs, delete_expired_exports):
      try:
        await step(context, result)
      except JobError as error:
        errors.append(str(error))

    if errors:
      raise JobError("\n".join(errors), result=result)
    return result


async def delete_old_jobs(context: JobContext, result: CleanupResult) -> None:
  """
  Deletes the jobs that ended more than `JOB_RETENTION_DAYS` ago, and the regenerate runs older than that without any job left,
  as a run's status and counts come from its jobs. A job cancelled before it started may have no `finished_at`: its `created_at` counts.
  """
  retention = job_retention()
  cutoff = datetime.now(UTC) - retention

  async with context.session() as session:
    old_jobs = delete(Job).where(col(Job.status).in_(FINISHED), func.coalesce(Job.finished_at, Job.created_at) < cutoff)
    result.jobs_deleted = (await session.exec(old_jobs)).rowcount  # type: ignore[attr-defined]

    empty_runs = delete(RegenerateRun).where(col(RegenerateRun.created_at) < cutoff, ~exists().where(col(Job.run_id) == RegenerateRun.id))
    result.runs_deleted = (await session.exec(empty_runs)).rowcount  # type: ignore[attr-defined]
    await session.commit()

  await context.log(f"Deleted {result.jobs_deleted} jobs and {result.runs_deleted} regenerate runs older than {retention.days} days")


async def delete_expired_exports(context: JobContext, result: CleanupResult) -> None:
  """
  Deletes the zips of the exports past their `expires_at` from the bucket, and marks the exports `expired`.
  Then deletes the zips older than `EXPORT_TTL` that no ready export points to, and those of exports whose dataset was deleted.
  Younger zips are kept, as a running export job may have just uploaded them.
  """
  try:
    bucket = export_bucket()
    ttl = export_ttl()
  except ExportSettingsError as error:
    raise JobError(str(error)) from None

  try:
    objects = await list_objects(bucket)  # listed first, so a zip uploaded during the cleanup isn't seen as an orphan
    now = datetime.now(UTC)

    async with context.session() as session:
      ready = list((await session.exec(select(Export).where(Export.status == ExportStatus.ready))).all())
      expired = [export for export in ready if export.expires_at is not None and export.expires_at <= now]
      expired_keys = {export.key for export in expired if export.key is not None}  # before they're cleared below

      await delete_objects(bucket, sorted(expired_keys & objects.keys()))
      for export in expired:
        export.status = ExportStatus.expired
        export.key = export.presigned_url = None
      await session.commit()

    result.exports_expired = len(expired)
    if expired:
      await context.log(f"Deleted {len(expired)} expired exports")

    async with context.session() as session:
      # read again: an export may have become ready since the listing
      in_use = set((await session.exec(select(Export.key).where(Export.status == ExportStatus.ready, col(Export.key).is_not(None)))).all())
    orphans = sorted(key for key, uploaded_at in objects.items() if key not in in_use and key not in expired_keys and uploaded_at <= now - ttl)

    if orphans:
      await delete_objects(bucket, orphans)
      await context.log(f"Deleted {len(orphans)} zips without an export: {', '.join(orphans)}")

    result.export_orphans_deleted = len(orphans)
  except ExportBucketError as error:
    raise JobError(str(error)) from None
