"""The export cleanup job: deletes expired exports from the export bucket (decision 16)."""

from datetime import UTC, datetime

from pydantic import BaseModel, Field
from sqlmodel import col, select

from app.enums import ExportStatus, JobType
from app.export_bucket import ExportBucketError, delete, list_objects
from app.export_settings import ExportSettingsError, export_bucket, export_ttl
from app.models import Export
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams


class ExportCleanupResult(BaseModel):
  expired: int = Field(description="Exports past their `expires_at`, whose zip was deleted and that were marked `expired`")
  orphans_deleted: int = Field(description="Zips older than `EXPORT_TTL` that no ready export pointed to, deleted")


class ExportCleanupHandler(Handler[NoParams]):
  """
  Deletes the zips of the exports past their `expires_at` from the bucket, and marks the exports `expired`.
  Then deletes the zips older than `EXPORT_TTL` that no ready export points to, and those of exports whose dataset was deleted.
  Younger zips are kept, as a running export job may have just uploaded them.
  """

  type = JobType.export_cleanup
  params_model = NoParams

  async def run(self, context: JobContext, params: NoParams) -> ExportCleanupResult:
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

        await delete(bucket, sorted(expired_keys & objects.keys()))
        for export in expired:
          export.status = ExportStatus.expired
          export.key = export.presigned_url = None
        await session.commit()
      if expired:
        await context.log(f"Deleted {len(expired)} expired exports")

      async with context.session() as session:
        # read again: an export may have become ready since the listing
        in_use = set((await session.exec(select(Export.key).where(Export.status == ExportStatus.ready, col(Export.key).is_not(None)))).all())
      orphans = sorted(key for key, uploaded_at in objects.items() if key not in in_use and key not in expired_keys and uploaded_at <= now - ttl)

      if orphans:
        await delete(bucket, orphans)
        await context.log(f"Deleted {len(orphans)} zips without an export: {', '.join(orphans)}")
    except ExportBucketError as error:
      raise JobError(str(error)) from None

    return ExportCleanupResult(expired=len(expired), orphans_deleted=len(orphans))
