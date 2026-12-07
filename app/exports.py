import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.enums import DatasetKind, ExportStatus, FileStatus
from app.errors import ApiError, not_found
from app.models import Dataset, Export, File
from app.params import parse_time_range
from app.schemas.exports import ExportRequest

ID_LENGTH = 16  # hex characters of the export ID


@dataclass
class Selection:
  """The files an export request selects, with the period or file IDs it's identified by."""

  dataset: Dataset
  start: datetime | None
  end: datetime | None
  file_ids: list[int] | None
  files: list[File]

  @property
  def export_id(self) -> str:
    return export_id(self.dataset.id, self.dataset.version, self.start, self.end, self.file_ids)  # type: ignore[arg-type]


def export_id(dataset_id: int, version: int, start: datetime | None, end: datetime | None, file_ids: list[int] | None) -> str:
  """A hash of the dataset, its version, and the period or the sorted file IDs. Identical requests get the same ID."""
  if file_ids is not None:
    key: dict = {"dataset_id": dataset_id, "version": version, "file_ids": sorted(file_ids)}
  else:
    key = {"dataset_id": dataset_id, "version": version, "start": _utc(start), "end": _utc(end)}
  return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:ID_LENGTH]


def _utc(value: datetime | None) -> str | None:
  return value.astimezone(UTC).isoformat() if value else None


async def select_files(session: AsyncSession, request: ExportRequest) -> Selection:
  """
  The files an export request selects.
  Raises 404 for an unknown dataset, a link dataset or no data, and 400 for an invalid period or file IDs.
  """
  start, end = parse_time_range(request.start, request.end)
  dataset = await session.get(Dataset, request.dataset_id)
  if dataset is None:
    raise not_found("Dataset", request.dataset_id)
  if dataset.kind == DatasetKind.link:
    raise ApiError(404, "link_dataset", f"Dataset {dataset.id} is a link dataset. Its data is at {dataset.external_url}")

  if request.file_ids is not None:
    files = await _listed_files(session, dataset.id, request.file_ids)  # type: ignore[arg-type]
    return Selection(dataset, None, None, request.file_ids, files)

  if dataset.time_start is None or dataset.time_end is None:
    raise ApiError(404, "no_data", f"Dataset {dataset.id} has no data yet. Sync it first.")

  start = start or dataset.time_start
  end = end or dataset.time_end

  query = (
    select(File)
    .where(File.dataset_id == dataset.id, File.status == FileStatus.ok, col(File.time_end) >= start, col(File.time_start) <= end)
    .order_by(col(File.path))
  )
  files = list((await session.exec(query)).all())

  if not files:
    raise ApiError(404, "no_data", f"Dataset {dataset.id} has no files between {_utc(start)} and {_utc(end)}")

  return Selection(dataset, start, end, None, files)


async def _listed_files(session: AsyncSession, dataset_id: int, file_ids: list[int]) -> list[File]:
  """The listed files. Raises 400 `invalid_files` naming those that aren't in the dataset or can't be exported."""
  query = select(File).where(File.dataset_id == dataset_id, col(File.id).in_(file_ids)).order_by(col(File.path))
  files = list((await session.exec(query)).all())
  found = {file.id for file in files}

  problems = []
  if missing := sorted(set(file_ids) - found):  # type: ignore[type-var]
    problems.append(f"Files not in dataset {dataset_id}: {_ids(missing)}")
  if unprocessed := sorted(file.id for file in files if file.status == FileStatus.new):  # type: ignore[type-var]
    problems.append(f"Files not processed yet: {_ids(unprocessed)}")
  if failed := sorted(file.id for file in files if file.status in (FileStatus.failed, FileStatus.ignored)):  # type: ignore[type-var]
    problems.append(f"Files that failed their checks: {_ids(failed)}")

  if problems:
    raise ApiError(400, "invalid_files", ". ".join(problems))
  return files


def _ids(ids: list[int]) -> str:
  return ", ".join(str(i) for i in ids)


def current_status(export: Export, now: datetime | None = None) -> ExportStatus:
  """The export's status, `expired` once a ready export is past `expires_at`."""
  now = now or datetime.now(UTC)
  if export.status == ExportStatus.ready and export.expires_at is not None and export.expires_at <= now:
    return ExportStatus.expired
  return export.status
