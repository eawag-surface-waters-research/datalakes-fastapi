"""The export job: zips a dataset's original files and uploads the zip to the export bucket"""

import asyncio
import tempfile
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.enums import ExportStatus, JobType
from app.export_bucket import ExportBucketError, presign, upload
from app.export_settings import ExportSettingsError, export_bucket, export_ttl
from app.exports import export_files
from app.models import Dataset, Export, File
from app.storage import export_tmp_dir, raw_dir
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler

BATCH_FILES = 100  # files added to the zip per thread call, at most
BATCH_BYTES = 256 * 1024**2  # bytes added to the zip per thread call, at most (256 MB)
ZIP_PROGRESS = 0.7  # part of the job's progress for writing the zip (the rest is for uploading it)


class ExportParams(BaseModel):
  model_config = ConfigDict(extra="forbid")

  export_id: str = Field(min_length=1, description="The export to prepare.")


class ExportResult(BaseModel):
  export_id: str
  file_count: int = Field(description="Files in the zip")
  size: int = Field(description="Size of the zip in bytes")
  key: str = Field(description="Object key of the zip in the export bucket")


def batches(files: list[File]) -> Iterator[list[File]]:
  """The files in groups of at most `BATCH_FILES` files or `BATCH_BYTES` bytes so progress is reported regularly."""
  batch: list[File] = []
  size = 0

  for file in files:
    if batch and (len(batch) >= BATCH_FILES or size + file.size > BATCH_BYTES):
      yield batch
      batch, size = [], 0
    batch.append(file)
    size += file.size

  if batch:
    yield batch


def add_to_zip(zip_path: Path, archive: Path, paths: list[str]) -> None:
  """
  Adds files of the archive to the uncompressed zip.
  Opens and closes the zip each time, so a cancelled job never leaves a thread writing to a zip.
  """
  mode = "a" if zip_path.exists() else "w"
  with zipfile.ZipFile(zip_path, mode, compression=zipfile.ZIP_STORED, allowZip64=True) as zip_file:
    for path in paths:
      zip_file.write(archive / path, arcname=path)


class ExportHandler(Handler[ExportParams]):
  """
  Zips the files of an export.
  Uploads the zip to the export bucket, creates a link to it that's valid for `EXPORT_TTL`, and marks the export ready.
  The zip is written to a temporary folder that's deleted at the end.
  """

  type = JobType.export
  params_model = ExportParams

  async def run(self, context: JobContext, params: ExportParams) -> ExportResult:
    try:
      bucket = export_bucket()
      ttl = export_ttl()
    except ExportSettingsError as error:
      raise JobError(str(error)) from None

    async with context.session() as session:
      export = await session.get(Export, params.export_id)
      if export is None:
        raise JobError(f"Export {params.export_id} doesn't exist")
      if export.job_id != context.job_id:
        raise JobError(f"Export {export.id} is prepared by job {export.job_id}, not by this one")
      dataset = await session.get(Dataset, export.dataset_id)
      if dataset is None or dataset.version != export.version:
        raise JobError(f"Dataset {export.dataset_id} changed while the export was queued")

      files = await export_files(session, export)

    if not files or (export.file_ids is not None and len(files) != len(export.file_ids)):
      raise JobError(f"The files of dataset {export.dataset_id} changed while the export was queued")
    archive = raw_dir(export.dataset_id)
    if missing := [file.path for file in files if not (archive / file.path).is_file()]:
      raise JobError(f"Files missing from the archive of dataset {export.dataset_id}: {', '.join(missing)}. Sync the dataset first.")

    total = sum(file.size for file in files)

    export_tmp_dir().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=export_tmp_dir()) as folder:
      zip_path = Path(folder) / f"{export.id}.zip"

      await context.log(f"Zipping {len(files)} files ({total / 1e6:.1f} MB)")
      with context.progress_range(0, ZIP_PROGRESS):
        done = 0
        for batch in batches(files):
          await asyncio.to_thread(add_to_zip, zip_path, archive, [file.path for file in batch])
          done += sum(file.size for file in batch)
          await context.progress(done / total if total else 1)

      size = zip_path.stat().st_size
      key = bucket.key(export.id)
      await context.log(f"Uploading the zip ({size / 1e6:.1f} MB) to {key}")

      try:
        await upload(bucket, zip_path, key)
        ready_at = datetime.now(UTC)
        link = await presign(bucket, key, ttl)
      except ExportBucketError as error:
        raise JobError(str(error)) from None

    async with context.session() as session:
      export = await session.get(Export, params.export_id)
      if export is None:
        raise JobError(f"Export {params.export_id} was deleted while it was prepared")

      export.status = ExportStatus.ready
      export.file_count = len(files)
      export.size = size
      export.key = key
      export.presigned_url = link
      export.error = None
      export.ready_at = ready_at
      export.expires_at = ready_at + ttl
      await session.commit()

    await context.log(f"Ready until {export.expires_at.isoformat()}")
    return ExportResult(export_id=export.id, file_count=len(files), size=size, key=key)
