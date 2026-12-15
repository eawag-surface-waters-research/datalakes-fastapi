import asyncio

from fastapi import APIRouter
from sqlmodel import col, select

from app import inspection, matching
from app.auth import EDITOR_RESPONSES, REQUIRE_EDITOR, REQUIRE_SYNC_ACCESS, SYNC_RESPONSES
from app.database import SessionDep
from app.enums import DatasetKind, JobStatus, JobType
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Dataset, File, Job, Parameter, Source, Variable
from app.routes.jobs import QUEUED_JOB_EXAMPLE
from app.schemas import InspectRequest, JobRead
from app.schemas.inspect import InspectResult
from app.storage import raw_dir
from app.worker.queue import enqueue

router = APIRouter(prefix="/datasets", tags=["Sync"])

EXCLUSIVE_JOB_TYPES = (
  JobType.fetch,
  JobType.sync,
  JobType.rebuild,
)  # only one of these runs per dataset at a time, as they all write to the dataset's archive or data
VERBS = {JobType.fetch: "fetched", JobType.sync: "synced", JobType.rebuild: "rebuilt"}  # for error messages

NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "The dataset doesn't exist."}}
CONFLICT_RESPONSE = {
  409: {
    "model": ErrorResponse,
    "description": "A fetch, sync or rebuild of the dataset is already queued or running. Try again when it has ended.",
    "content": {"application/json": {"example": {"detail": "Dataset 123 already has a job running (job 5812)", "code": "job_in_progress"}}},
  }
}


def job_accepted_response(type: JobType) -> dict:
  return {
    202: {
      "description": "The job was queued. Poll `GET /jobs/{job_id}` with its `id` to follow it.",
      "content": {"application/json": {"example": {**QUEUED_JOB_EXAMPLE, "type": type}}},
    }
  }


def link_dataset_error(dataset_id: int, verb: str) -> ApiError:
  return ApiError(422, "link_dataset", f"Dataset {dataset_id} is a link dataset and can't be {verb}")


def no_variables_error(dataset_id: int) -> ApiError:
  return ApiError(422, "no_variables", f"Dataset {dataset_id} has no variables. Fetch, inspect and create the variables, then rebuild it.")


def job_in_progress_error(dataset_id: int, active: Job) -> ApiError:
  return ApiError(409, "job_in_progress", f"Dataset {dataset_id} already has a job {active.status} (job {active.id})")


def active_jobs_query(dataset_ids: list[int]):
  """The queued and running fetch, sync and rebuild jobs of the datasets, oldest first."""
  return (
    select(Job)
    .where(col(Job.dataset_id).in_(dataset_ids), col(Job.type).in_(EXCLUSIVE_JOB_TYPES), col(Job.status).in_([JobStatus.queued, JobStatus.running]))
    .order_by(col(Job.id))
  )


async def ensure_no_active_job(session: SessionDep, dataset_id: int) -> None:
  """Raises 409 if a fetch, sync or rebuild of the dataset is queued or running."""
  if (active := (await session.exec(active_jobs_query([dataset_id]).limit(1))).first()) is not None:
    raise job_in_progress_error(dataset_id, active)


async def get_data_dataset(session: SessionDep, dataset_id: int, verb: str, lock: bool = False) -> Dataset:
  """The dataset, if it isn't a link dataset. Raises 404 for an unknown dataset, and 422 for a link dataset."""
  dataset = await session.get(Dataset, dataset_id, with_for_update=lock)

  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if dataset.kind == DatasetKind.link:
    raise link_dataset_error(dataset_id, verb)
  return dataset


async def get_dataset_with_source(session: SessionDep, dataset_id: int, verb: str, lock: bool = False) -> Dataset:
  """
  The dataset, if it has a source. Raises 404 for an unknown dataset, and 422 for a link dataset or a dataset without a source.
  """
  dataset = await get_data_dataset(session, dataset_id, verb, lock)
  if (await session.exec(select(Source.id).where(Source.dataset_id == dataset_id))).first() is None:
    raise ApiError(422, "no_source", f"Dataset {dataset_id} has no source")

  return dataset


async def ensure_has_variables(session: SessionDep, dataset_id: int) -> None:
  """Raises 422 if the dataset has no variables"""
  if (await session.exec(select(Variable.id).where(Variable.dataset_id == dataset_id).limit(1))).first() is None:
    raise no_variables_error(dataset_id)


async def queue_dataset_job(session: SessionDep, dataset_id: int, type: JobType, *, needs_variables: bool = False, needs_source: bool = True) -> Job:
  """
  Queues a job of an exclusive type for a dataset.
  Raises 404 for an unknown dataset, 422 for a link dataset, a dataset without a source (if `needs_source`) or without variables
  (if `needs_variables`), and 409 if another exclusive job is queued or running.
  """
  # Locking the dataset row makes concurrent requests for the same dataset wait here, so only one of them queues a job.
  # The lock is released by the commit in `enqueue`, or by the rollback when an error is raised.
  if needs_source:
    await get_dataset_with_source(session, dataset_id, VERBS[type], lock=True)
  else:
    await get_data_dataset(session, dataset_id, VERBS[type], lock=True)
  if needs_variables:
    await ensure_has_variables(session, dataset_id)
  await ensure_no_active_job(session, dataset_id)
  return await enqueue(session, type, dataset_id=dataset_id)


@router.post(
  "/{dataset_id}/fetch",
  response_model=JobRead,
  status_code=202,
  summary="Fetch a dataset's files from its source",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    **job_accepted_response(JobType.fetch),
    **NOT_FOUND_RESPONSE,
    **CONFLICT_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The dataset has no source, e.g. it's a link dataset.",
      "content": {
        "application/json": {
          "examples": {
            "no_source": {"summary": "The dataset has no source", "value": {"detail": "Dataset 512 has no source", "code": "no_source"}},
            "link_dataset": {
              "summary": "The dataset is a link dataset",
              "value": {"detail": "Dataset 2 is a link dataset and can't be fetched", "code": "link_dataset"},
            },
          }
        }
      },
    },
  },
)
async def fetch_dataset(dataset_id: int, session: SessionDep):
  """
  Queues a `fetch` job and returns it. The worker then:

  1. Lists the source and compares it with the file index. A file is **new** if the index doesn't have it, **changed** if its size
     or modified time differs or it's missing from the archive, and **removed** if it's no longer in the source.
     Only the files directly in the source's folder count: if subfolders have appeared since the source was set, the files in them
     are skipped and the log has a warning naming the subfolders. The job doesn't fail because of them.
  2. Copies new and changed files into the dataset's archive, replacing the old copy of a changed file. Removed files are deleted from
     the archive and from the index. New and changed files are marked `new` in the index.

  If the listing fails, or is empty for a dataset that had files, the job fails and removes nothing.

  Only one job per dataset runs at a time. If a fetch, sync or rebuild is already queued or running, this returns 409 with the job's ID.

  - **Drafts** are fetched as usual.
  - **Link datasets** have no source (422).

  **Access:** user (own datasets) or owner.
  """
  return await queue_dataset_job(session, dataset_id, JobType.fetch)


@router.post(
  "/{dataset_id}/sync",
  response_model=JobRead,
  status_code=202,
  summary="Update a dataset from its source",
  dependencies=REQUIRE_SYNC_ACCESS,
  responses={
    **SYNC_RESPONSES,
    **job_accepted_response(JobType.sync),
    **NOT_FOUND_RESPONSE,
    **CONFLICT_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The dataset has no source (e.g. it's a link dataset) or no variables.",
      "content": {
        "application/json": {
          "examples": {
            "no_source": {"summary": "The dataset has no source", "value": {"detail": "Dataset 512 has no source", "code": "no_source"}},
            "no_variables": {
              "summary": "The dataset has no variables yet",
              "value": {
                "detail": "Dataset 512 has no variables. Fetch, inspect and create the variables, then rebuild it.",
                "code": "no_variables",
              },
            },
            "link_dataset": {
              "summary": "The dataset is a link dataset",
              "value": {"detail": "Dataset 2 is a link dataset and can't be synced", "code": "link_dataset"},
            },
          }
        }
      },
    },
  },
)
async def sync_dataset(dataset_id: int, session: SessionDep):
  """
  Queues a `sync` job and returns it. It is a fetch (`POST /datasets/{dataset_id}/fetch`) followed by processing. The worker:

  1. Lists the source and compares it with the file index. A file is **new** if the index doesn't have it, **changed** if its size
     or modified time differs or it's missing from the archive, and **removed** if it's no longer in the source.
     Only the files directly in the source's folder count: if subfolders have appeared since the source was set, the files in them
     are skipped and the log has a warning naming the subfolders. The job doesn't fail because of them.
  2. Copies new and changed files into the dataset's archive, replacing the old copy of a changed file. Removed files are deleted from
     the archive and from the index. New and changed files are marked `new` in the index.
  3. Processes the files marked `new` into the dataset's data, kept in an Icechunk repository. Only the time range that new, changed
     and removed files touch is written again: in place if the files still have the same time steps there, otherwise everything from
     its start on. A changed file replaces the data of its old version, and a removed file's data is taken out. A `timeSeriesProfile`
     has one depth axis with every depth its files have had: a file with new depths writes all the data again.
     The dataset's time and depth extents are recomputed, so they can shrink. Its `version` goes up if any data changed.

  **The dataset needs variables first** (422 `no_variables`). To set up a new dataset, use `fetch`, `inspect`, create the variables
  and `rebuild` instead.

  **External callers**, such as a processing pipeline, call this endpoint after uploading new data to the source.
  Some datasets update every 20 minutes, so a sync with nothing new is cheap.

  Only one job per dataset runs at a time. If a fetch, sync or rebuild is already queued or running, this returns 409 with the job's ID.
  A queued sync will pick up the new files anyway.

  - **Drafts** sync as usual.
  - **Link datasets** have no source (422).

  **Access:** user (own datasets) or owner, or the dataset's sync token.
  """
  return await queue_dataset_job(session, dataset_id, JobType.sync, needs_variables=True)


@router.post(
  "/{dataset_id}/rebuild",
  response_model=JobRead,
  status_code=202,
  summary="Rebuild a dataset's data from its archived files",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    **job_accepted_response(JobType.rebuild),
    **NOT_FOUND_RESPONSE,
    **CONFLICT_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The dataset is a link dataset or has no variables, so there is nothing to rebuild.",
      "content": {
        "application/json": {
          "examples": {
            "link_dataset": {
              "summary": "The dataset is a link dataset",
              "value": {"detail": "Dataset 2 is a link dataset and can't be rebuilt", "code": "link_dataset"},
            },
            "no_variables": {
              "summary": "The dataset has no variables yet",
              "value": {
                "detail": "Dataset 512 has no variables. Fetch, inspect and create the variables, then rebuild it.",
                "code": "no_variables",
              },
            },
          }
        }
      },
    },
  },
)
async def rebuild_dataset(dataset_id: int, session: SessionDep):
  """
  Queues a `rebuild` job that throws away the dataset's Zarr stores and builds it again from scratch, from all the files in the
  archive. A normal sync only processes new and changed files. To fetch the files again first, call `POST /datasets/{dataset_id}/fetch`.

  The new stores are written next to the current ones. Requests keep being answered from the current data until the new data is
  complete, and then one switch replaces it and increases the dataset's `version`. If the rebuild fails, the current data stays as it was.

  Every rebuild is strict. Every archived file is checked against the dataset's variables, as described under `sync`, including
  the files already built, failed or ignored, before anything is written. One failing file, or one file that isn't NetCDF, fails the
  whole rebuild, and the current data stays as it was.

  - **Drafts** are rebuilt as usual.
  - **Link datasets** have no data to rebuild (422).
  - A dataset without variables can't be rebuilt (422 `no_variables`).

  To rebuild many datasets, use `POST /admin/regenerate`.

  **Access:** user (own datasets) or owner.
  """
  return await queue_dataset_job(session, dataset_id, JobType.rebuild, needs_variables=True, needs_source=False)


INSPECTED_FILE_EXAMPLE = "L2_ThermistorChain_202406.nc"
INSPECT_TIMEOUT = 10.0  # seconds reading a file may take


@router.post(
  "/{dataset_id}/inspect",
  summary="Suggest variables from a sample file",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    **NOT_FOUND_RESPONSE,
    **CONFLICT_RESPONSE,
    422: {
      "model": ErrorResponse,
      "description": "The dataset has no source or no files, the file isn't in its archive, or it can't be read.",
      "content": {
        "application/json": {
          "examples": {
            "no_source": {"summary": "The dataset has no source", "value": {"detail": "Dataset 512 has no source", "code": "no_source"}},
            "link_dataset": {
              "summary": "The dataset is a link dataset",
              "value": {"detail": "Dataset 2 is a link dataset and can't be inspected", "code": "link_dataset"},
            },
            "no_files": {
              "summary": "No file was given and the dataset has no files",
              "value": {"detail": "Dataset 512 has no files. Fetch the dataset first.", "code": "no_files"},
            },
            "file_not_in_archive": {
              "summary": "The file isn't in the archive",
              "value": {
                "detail": f"File '{INSPECTED_FILE_EXAMPLE}' is not in the archive of dataset 512. Fetch the dataset first.",
                "code": "file_not_in_archive",
              },
            },
            "unreadable_file": {
              "summary": "The file can't be read",
              "value": {"detail": "File 'README.md' is not a NetCDF file (.nc). Only NetCDF is supported.", "code": "unreadable_file"},
            },
          }
        }
      },
    },
    504: {
      "model": ErrorResponse,
      "description": f"Reading the file took longer than {INSPECT_TIMEOUT:g} s.",
      "content": {
        "application/json": {
          "example": {"detail": f"Reading '{INSPECTED_FILE_EXAMPLE}' took longer than {INSPECT_TIMEOUT:g} s", "code": "inspect_timeout"}
        }
      },
    },
  },
)
async def inspect_file(dataset_id: int, session: SessionDep, request: InspectRequest | None = None) -> InspectResult:
  """
  Reads one file from the dataset's archive and suggests the dataset's variables and feature type, in the response.
  Only the file's metadata and a sample of its values are read. Fetch the dataset first, so that the file is in the archive,
  and pick it from `GET /datasets/{dataset_id}/files`. Without a `file` (or without a body), the first file of that list is inspected,
  and 422 `no_files` is returned if there is none.

  The suggestions are not saved. Review them, then create the variables. `warnings` lists what to check first,
  e.g. time without CF units, placeholders for missing values or units spelled differently.

  While a fetch, sync or rebuild of the dataset is queued or running, this returns 409 with the job's ID, as the job may change the archive.

  - **Drafts:** inspect works as usual, and is meant for setting up a new dataset.
  - **Link datasets** have no source (422).

  **Access:** user (own datasets) or owner.
  """
  await get_dataset_with_source(session, dataset_id, "inspected")
  await ensure_no_active_job(session, dataset_id)

  files = select(File.path).where(File.dataset_id == dataset_id)
  if request is None or request.file is None:
    # the first file is used as fakkback if none is supplied
    file = (await session.exec(files.order_by(col(File.path)).limit(1))).first()
    if file is None:
      raise ApiError(422, "no_files", f"Dataset {dataset_id} has no files. Fetch the dataset first.")
    indexed = True
  else:
    # check if the file is in the index before trying to read it
    file = request.file
    indexed = (await session.exec(files.where(File.path == file))).first() is not None

  path = raw_dir(dataset_id) / file
  if not indexed or not path.is_file():
    raise ApiError(422, "file_not_in_archive", f"File {file!r} is not in the archive of dataset {dataset_id}. Fetch the dataset first.")

  # run in a separate thread to avoid blocking the event loop
  try:
    async with asyncio.timeout(INSPECT_TIMEOUT):
      result = await asyncio.to_thread(inspection.inspect_file, path)
  except TimeoutError:
    raise ApiError(504, "inspect_timeout", f"Reading {file!r} took longer than {INSPECT_TIMEOUT:g} s") from None

  parameters = (await session.exec(select(Parameter))).all()
  history = await matching.parameter_history(session, dataset_id, [v.source_name for v in result.variables])
  matching.guess_parameters(result, parameters, history)
  return result
