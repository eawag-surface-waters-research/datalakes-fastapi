from datetime import UTC, datetime

from fastapi import APIRouter, Response
from fastapi.responses import RedirectResponse

from app.database import SessionDep
from app.enums import ExportStatus, JobType
from app.errors import ApiError, ErrorResponse, not_found
from app.exports import export_state, select_files
from app.models import Dataset, Export, Job
from app.openapi import PUBLIC_TAG
from app.schemas import JobRead
from app.schemas.exports import ExportEstimate, ExportRead, ExportRequest
from app.worker.queue import enqueue

router = APIRouter(prefix="/exports", tags=["Exports", PUBLIC_TAG])
maintenance_router = APIRouter(prefix="/exports", tags=["Maintenance"])

EXPORT_ID_EXAMPLE = "9f2c4e7a1b3d5f60"
QUEUED_EXPORT_EXAMPLE = {
  "id": EXPORT_ID_EXAMPLE,
  "dataset_id": 123,
  "version": 14,
  "start": "2019-01-01T00:00:00Z",
  "end": "2023-12-31T23:59:59.999999Z",
  "file_ids": None,
  "status": "queued",
  "progress": None,
  "file_count": None,
  "size": None,
  "error": None,
  "job_id": 6201,
  "created_at": "2024-11-02T10:00:00Z",
  "ready_at": None,
  "expires_at": None,
  "download_url": None,
}
READY_EXPORT_EXAMPLE = {
  **QUEUED_EXPORT_EXAMPLE,
  "status": "ready",
  "progress": 1,
  "file_count": 60,
  "size": 734012416,
  "ready_at": "2024-11-02T10:01:12Z",
  "expires_at": "2024-11-02T12:01:12Z",
  "download_url": f"/exports/{EXPORT_ID_EXAMPLE}/download",
}
REQUEST_EXAMPLES = {
  "five_years": {"summary": "Five years of files", "value": {"dataset_id": 123, "start": "2019-01-01", "end": "2023-12-31"}},
  "file_list": {"summary": "Two chosen files", "value": {"dataset_id": 123, "file_ids": [88117, 88118]}},
}
BAD_REQUEST_RESPONSE = {
  400: {
    "model": ErrorResponse,
    "description": "The request makes no sense, e.g. `start` after `end`, or a listed file isn't in the dataset or failed its checks.",
    "content": {
      "application/json": {
        "examples": {
          "invalid_files": {
            "summary": "A listed file can't be exported",
            "value": {"detail": "Files not in dataset 123: 90412. Files that failed their checks: 88120", "code": "invalid_files"},
          }
        }
      }
    },
  }
}
NO_DATA_RESPONSE = {
  404: {
    "model": ErrorResponse,
    "description": "The dataset doesn't exist, has no data yet, or is a link dataset.",
    "content": {
      "application/json": {
        "examples": {
          "not_found": {"summary": "The dataset doesn't exist", "value": {"detail": "Dataset 999 not found", "code": "not_found"}},
          "no_data": {
            "summary": "The dataset has no data yet",
            "value": {"detail": "Dataset 512 has no data yet. Sync it first.", "code": "no_data"},
          },
        }
      }
    },
  }
}


def export_read(export: Export, job: Job | None) -> ExportRead:
  status, error = export_state(export, job)
  ready = status == ExportStatus.ready
  if ready:
    progress: float | None = 1
  elif status in (ExportStatus.queued, ExportStatus.running) and job is not None:
    progress = job.progress
  else:
    progress = None

  return ExportRead(
    **export.model_dump(exclude={"status", "error", "key", "presigned_url"}),
    status=status,
    error=error,
    progress=progress,
    download_url=f"/exports/{export.id}/download" if ready else None,
  )


async def get_export(session: SessionDep, export_id: str) -> tuple[Export, Job | None]:
  export = await session.get(Export, export_id)
  if export is None:
    raise not_found("Export", export_id)

  job = await session.get(Job, export.job_id) if export.job_id is not None else None
  return export, job


@router.post(
  "/estimate",
  summary="Estimate the size of an export",
  openapi_extra={"requestBody": {"content": {"application/json": {"examples": REQUEST_EXAMPLES}}}},
  responses={
    200: {"description": "The estimate.", "content": {"application/json": {"example": {"files": 60, "size": 734003200, "existing": None}}}},
    **BAD_REQUEST_RESPONSE,
    **NO_DATA_RESPONSE,
  },
)
async def estimate_export(request: ExportRequest, session: SessionDep) -> ExportEstimate:
  """
  Tells how many files an export would hold and how large they are, without creating it.
  The size is the sum of the files' sizes.
  `existing` tells whether an identical export is already ready.

  **Access:** public.
  """
  selection = await select_files(session, request)
  existing = await session.get(Export, selection.export_id)
  return ExportEstimate(
    files=len(selection.files),
    size=sum(file.size for file in selection.files),
    existing=existing.id if existing is not None and export_state(existing, None)[0] == ExportStatus.ready else None,
  )


@router.post(
  "",
  summary="Create an export",
  response_model=ExportRead,
  status_code=202,
  openapi_extra={"requestBody": {"content": {"application/json": {"examples": REQUEST_EXAMPLES}}}},
  responses={
    200: {"description": "An identical export is ready.", "content": {"application/json": {"example": READY_EXPORT_EXAMPLE}}},
    202: {
      "description": "The export is being prepared. Poll `GET /exports/{export_id}` with its `id`.",
      "content": {"application/json": {"example": QUEUED_EXPORT_EXAMPLE}},
    },
    **BAD_REQUEST_RESPONSE,
    **NO_DATA_RESPONSE,
  },
)
async def create_export(request: ExportRequest, session: SessionDep, response: Response):
  """
  Zips some of the dataset's original NetCDF files in the background. The files are chosen in one of two ways:
  - a period: the files whose time range overlaps `start`–`end`;
  - a list: the files in `file_ids`. Every listed file must belong to the dataset and have passed its checks, otherwise the request fails with 400.

  Files that failed the dataset's checks aren't included. For a subset of variables or depths, use the data endpoint.

  The export's ID is a hash of the dataset, its `version`, and the period or the file IDs.
  An identical request therefore returns the same export: 200 if it's ready, 202 if it's still being prepared.

  Poll `GET /exports/{export_id}` until `status` is `ready`, then download it. Exports are deleted 2 hours after they're ready.

  **Access:** public.
  """
  selection = await select_files(session, request)
  export = await session.get(Export, selection.export_id)
  job = await session.get(Job, export.job_id) if export is not None and export.job_id is not None else None

  if export is not None:
    status, _ = export_state(export, job)
    if status in (ExportStatus.queued, ExportStatus.running, ExportStatus.ready):
      if status == ExportStatus.ready:
        response.status_code = 200
      return export_read(export, job)

  # new, or failed or expired: (re)create it as queued with a new job
  if export is None:
    export = Export(id=selection.export_id, dataset_id=selection.dataset.id, version=selection.dataset.version)  # type: ignore[arg-type]
    session.add(export)
  export.start, export.end, export.file_ids = selection.start, selection.end, selection.file_ids
  export.status = ExportStatus.queued
  export.file_count = export.size = export.key = export.presigned_url = export.error = None
  export.ready_at = export.expires_at = None
  export.created_at = datetime.now(UTC)

  job = Job(type=JobType.export, dataset_id=selection.dataset.id, params={"export_id": export.id})
  session.add(job)

  await session.flush()
  export.job_id = job.id
  await session.commit()
  await session.refresh(export)
  await session.refresh(job)

  return export_read(export, job)


@router.get(
  "/{export_id}",
  response_model=ExportRead,
  summary="Get an export's status",
  responses={
    200: {
      "description": "The export.",
      "content": {
        "application/json": {
          "examples": {
            "queued": {"summary": "An export being prepared", "value": QUEUED_EXPORT_EXAMPLE},
            "ready": {"summary": "A ready export", "value": READY_EXPORT_EXAMPLE},
          }
        }
      },
    },
    404: {"model": ErrorResponse, "description": "The export doesn't exist."},
  },
)
async def read_export(export_id: str, session: SessionDep):
  """
  Returns an export's status and its `download_url` once it's ready.
  An export goes from `queued` to `running` to `ready`, or to `failed`.
  2 hours after it's ready it becomes `expired` and its zip is deleted
    Creating it again prepares it again.

  **Access:** public.
  """
  return export_read(*await get_export(session, export_id))


@router.get(
  "/{export_id}/download",
  summary="Download an export",
  response_class=RedirectResponse,
  status_code=307,
  responses={
    307: {
      "description": "Redirect to the zip file, named `{export_id}.zip`.",
      "headers": {
        "Location": {
          "description": "Temporary link to the zip file, valid until the export's `expires_at`.",
          "schema": {"type": "string", "format": "uri"},
        }
      },
    },
    404: {
      "model": ErrorResponse,
      "description": "The export doesn't exist, has expired, or failed.",
      "content": {
        "application/json": {
          "examples": {
            "not_found": {"summary": "The export doesn't exist", "value": {"detail": f"Export {EXPORT_ID_EXAMPLE} not found", "code": "not_found"}},
            "expired": {
              "summary": "The export expired",
              "value": {"detail": f"Export {EXPORT_ID_EXAMPLE} has expired. Create it again with POST /exports.", "code": "export_expired"},
            },
            "failed": {
              "summary": "The export failed",
              "value": {
                "detail": f"Export {EXPORT_ID_EXAMPLE} failed: dataset 123 changed while the export was queued. Create it again with POST /exports.",
                "code": "export_failed",
              },
            },
          }
        }
      },
    },
    409: {
      "model": ErrorResponse,
      "description": "The export isn't ready yet.",
      "content": {"application/json": {"example": {"detail": f"Export {EXPORT_ID_EXAMPLE} is still running (40 %)", "code": "export_not_ready"}}},
    },
  },
)
async def download_export(export_id: str, session: SessionDep):
  """
  Redirects to the export's zip file in S3 through a temporary link that works until the export expires.
  The S3 store serves the file.

  **Access:** public.
  """
  export, job = await get_export(session, export_id)
  status, error = export_state(export, job)

  if status == ExportStatus.expired:
    raise ApiError(404, "export_expired", f"Export {export_id} has expired. Create it again with POST /exports.")
  if status == ExportStatus.failed:
    reason = f": {error.rstrip('.')}" if error else ""
    raise ApiError(404, "export_failed", f"Export {export_id} failed{reason}. Create it again with POST /exports.")
  if status in (ExportStatus.queued, ExportStatus.running):
    progress = f" ({job.progress * 100:.0f} %)" if job is not None and job.progress is not None else ""
    raise ApiError(409, "export_not_ready", f"Export {export_id} is still {status}{progress}")
  link = export.presigned_url
  if link is None:
    raise RuntimeError(f"Export {export_id} is ready but has no presigned URL")

  dataset = await session.get(Dataset, export.dataset_id, with_for_update=True)
  if dataset is not None:
    dataset.downloads += 1
    await session.commit()

  return RedirectResponse(link, status_code=307)


CLEANUP_JOB_EXAMPLE = {
  "id": 6230,
  "dataset_id": None,
  "type": "export_cleanup",
  "status": "queued",
  "progress": None,
  "error": None,
  "log": "",
  "result": None,
  "created_at": "2024-11-02T12:00:00Z",
  "started_at": None,
  "finished_at": None,
}


@maintenance_router.post(
  "/cleanup",
  response_model=JobRead,
  status_code=202,
  summary="Delete expired exports",
  responses={202: {"description": "The cleanup job.", "content": {"application/json": {"example": CLEANUP_JOB_EXAMPLE}}}},
)
async def clean_up_exports(session: SessionDep):
  """
  Queues an `export_cleanup` job which deletes the zip files of exports that are past their `expires_at` from the bucket and marks the exports `expired`.
  It also deletes zip files older than 2 hours that no ready export points to, e.g. left by a failed job.

  **Access:** owner.
  """
  return await enqueue(session, JobType.export_cleanup)
