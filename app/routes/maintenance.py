import secrets
from datetime import UTC, datetime

from fastapi import APIRouter
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select

from app.auth import EDITOR_RESPONSES, OWNER_RESPONSES, REQUIRE_EDITOR, REQUIRE_OWNER, SYNC_TOKEN_PREFIX, hash_sync_token
from app.database import SessionDep
from app.enums import DatasetKind, JobStatus, JobType, RegenerateRunStatus
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Dataset, Job, RegenerateRun, SyncToken, Variable
from app.routes.sync import VERBS, active_jobs_query, get_data_dataset, job_in_progress_error, link_dataset_error, no_variables_error
from app.schemas import JobRead
from app.schemas.jobs import RegenerateFailure, RegenerateRequest, RegenerateRunRead, SkippedDataset
from app.schemas.maintenance import DatasetVersion, SyncTokenCreated
from app.worker.queue import JOB_LOCK_CLASS, append_log, enqueue

router = APIRouter(prefix="/admin/regenerate", tags=["Maintenance"], dependencies=REQUIRE_OWNER, responses=OWNER_RESPONSES)
datasets_router = APIRouter(prefix="/datasets", tags=["Maintenance"])
admin_router = APIRouter(prefix="/admin", tags=["Maintenance"], dependencies=REQUIRE_OWNER, responses=OWNER_RESPONSES)

REGENERATE_LOCK = JOB_LOCK_CLASS + 1  # key of the pg advisory lock that lets only one request at a time start a run. Can be any integer.

ACTIVE = (JobStatus.queued, JobStatus.running)

RUNNING_EXAMPLE = {
  "id": 7,
  "status": "running",
  "all": True,
  "dataset_ids": None,
  "total": 410,
  "done": 0,
  "failed": 0,
  "cancelled": 0,
  "remaining": 410,
  "failures": [],
  "skipped": [
    {"dataset_id": 288, "code": "no_variables", "detail": "Dataset 288 has no variables. Fetch, inspect and create the variables, then rebuild it."},
    {"dataset_id": 301, "code": "job_in_progress", "detail": "Dataset 301 already has a job running (job 6102)"},
  ],
  "created_at": "2024-11-02T20:00:00Z",
  "finished_at": None,
}
FINISHED_EXAMPLE = {
  **RUNNING_EXAMPLE,
  "status": "finished",
  "done": 408,
  "failed": 2,
  "remaining": 0,
  "failures": [
    {
      "dataset_id": 412,
      "job_id": 6120,
      "error": "Nothing was built: 2 of 41 files failed the checks\n"
      "- 2 of 41 files: no variable 'temp' (source of 'temperature') (e.g. L2_202406.nc)",
    },
    {
      "dataset_id": 455,
      "job_id": 6177,
      "error": "Nothing was built: 1 of 12 files failed the checks\n- 1 of 12 files: no time variable with CF units (L2_CTD_2022.nc)",
    },
  ],
  "finished_at": "2024-11-03T01:42:10Z",
}
NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "The run doesn't exist."}}


async def read_run(session: SessionDep, run: RegenerateRun) -> RegenerateRunRead:
  """The run with its status, counts and failures, from its jobs."""
  assert run.id is not None and run.created_at is not None
  jobs = (await session.exec(select(Job).where(Job.run_id == run.id).order_by(col(Job.dataset_id)))).all()

  counts = {status: 0 for status in JobStatus}
  for job in jobs:
    counts[job.status] += 1
  remaining = counts[JobStatus.queued] + counts[JobStatus.running]

  if remaining:
    # the run is still going, so its `finished_at` is `null`
    status, finished_at = RegenerateRunStatus.running, None
  else:
    # the run has ended, so its `finished_at` is the time the last job ended, or the time the run started if every dataset was skipped
    status = RegenerateRunStatus.stopped if counts[JobStatus.cancelled] else RegenerateRunStatus.finished
    finished_at = max((job.finished_at for job in jobs if job.finished_at is not None), default=run.created_at)

  failures = [
    RegenerateFailure(dataset_id=job.dataset_id, job_id=job.id, error=job.error or "")
    for job in jobs
    if job.status == JobStatus.failed and job.dataset_id is not None and job.id is not None
  ]

  return RegenerateRunRead(
    id=run.id,
    status=status,
    all=run.dataset_ids is None,
    dataset_ids=run.dataset_ids,
    total=len(jobs),
    done=counts[JobStatus.succeeded],
    failed=counts[JobStatus.failed],
    cancelled=counts[JobStatus.cancelled],
    remaining=remaining,
    failures=failures,
    skipped=[SkippedDataset.model_validate(skipped) for skipped in run.skipped],
    created_at=run.created_at,
    finished_at=finished_at,
  )


async def get_run(session: SessionDep, run_id: int) -> RegenerateRun:
  run = await session.get(RegenerateRun, run_id)
  if run is None:
    raise not_found("Regenerate run", run_id)
  return run


@router.post(
  "",
  response_model=RegenerateRunRead,
  status_code=202,
  summary="Rebuild many datasets",
  responses={
    202: {
      "description": "The run started. Poll `GET /admin/regenerate/{run_id}` with its `id` to follow it.",
      "content": {"application/json": {"example": RUNNING_EXAMPLE}},
    },
    409: {
      "model": ErrorResponse,
      "description": "A run is already going.",
      "content": {"application/json": {"example": {"detail": "Regenerate run 6 is still running (230 of 410 done)", "code": "run_in_progress"}}},
    },
  },
)
async def start_regenerate(request: RegenerateRequest, session: SessionDep):
  """
  Starts a run that rebuilds the data of many datasets from their archived files.
  Each dataset gets a `rebuild` job in the normal queue. Each rebuild is strict, as described under `POST /datasets/{dataset_id}/rebuild`.

  - Set `all` to `true` to rebuild every dataset except link datasets, or list the datasets in `dataset_ids`. Exactly one of the two.
  - A dataset that can't be rebuilt is skipped and listed in the run's `skipped` with the reason: it doesn't exist, is a link dataset,
    has no variables, or a fetch, sync or rebuild of it is already queued or running. The others are rebuilt all the same.
    With `all`, link datasets are left out without being listed.

  Only one run at a time. To stop a run, use `POST /admin/regenerate/{run_id}/stop`.

  **Access:** owner.
  """
  # One request at a time checks for a running run and starts one. The lock is released at the commit or rollback
  await session.exec(select(func.pg_advisory_xact_lock(REGENERATE_LOCK)))

  active_run_query = select(Job.run_id).where(col(Job.run_id).is_not(None), col(Job.status).in_(ACTIVE)).order_by(col(Job.run_id)).limit(1)
  if (active_run_id := (await session.exec(active_run_query)).first()) is not None:
    run = await read_run(session, await get_run(session, active_run_id))
    ended = run.total - run.remaining
    raise ApiError(409, "run_in_progress", f"Regenerate run {run.id} is still running ({ended} of {run.total} done)")

  # Locking the datasets makes a concurrent fetch, sync or rebuild request for one of them wait until the run's jobs are queued
  datasets_query = select(Dataset).order_by(col(Dataset.id)).with_for_update()
  if request.all:
    datasets_query = datasets_query.where(Dataset.kind == DatasetKind.data)
  else:
    assert request.dataset_ids is not None
    datasets_query = datasets_query.where(col(Dataset.id).in_(request.dataset_ids))
  datasets = {dataset.id: dataset for dataset in (await session.exec(datasets_query)).all()}

  ids = list(datasets)
  active_jobs: dict[int, Job] = {}
  for job in (await session.exec(active_jobs_query(ids))).all():
    if job.dataset_id is not None:
      active_jobs.setdefault(job.dataset_id, job)  # the oldest one, as a single rebuild names

  with_variables = set((await session.exec(select(Variable.dataset_id).where(col(Variable.dataset_id).in_(ids)).distinct())).all())

  skipped: list[SkippedDataset] = []
  to_rebuild: list[int] = []
  for dataset_id in request.dataset_ids or ids:
    assert dataset_id is not None

    dataset = datasets.get(dataset_id)
    if dataset is None:
      error = not_found("Dataset", dataset_id)
    elif dataset.kind == DatasetKind.link:
      error = link_dataset_error(dataset_id, VERBS[JobType.rebuild])
    elif dataset_id not in with_variables:
      error = no_variables_error(dataset_id)
    elif dataset_id in active_jobs:
      error = job_in_progress_error(dataset_id, active_jobs[dataset_id])
    else:
      to_rebuild.append(dataset_id)
      continue
    skipped.append(SkippedDataset(dataset_id=dataset_id, code=error.code, detail=error.detail))  # type: ignore[arg-type]

  run = RegenerateRun(dataset_ids=request.dataset_ids, skipped=[entry.model_dump() for entry in skipped])
  session.add(run)
  await session.flush()
  session.add_all(Job(type=JobType.rebuild, dataset_id=dataset_id, run_id=run.id) for dataset_id in to_rebuild)
  await session.commit()
  await session.refresh(run)

  return await read_run(session, run)


@router.get(
  "/{run_id}",
  response_model=RegenerateRunRead,
  summary="Get a regenerate run's progress",
  responses={200: {"content": {"application/json": {"example": FINISHED_EXAMPLE}}}, **NOT_FOUND_RESPONSE},
)
async def get_regenerate_run(run_id: int, session: SessionDep):
  """
  Returns how many datasets a run has rebuilt, how many failed, were cancelled or remain, with the error of each failure and the
  datasets that were skipped.

  **Access:** owner.
  """
  return await read_run(session, await get_run(session, run_id))


@router.post(
  "/{run_id}/stop",
  response_model=RegenerateRunRead,
  summary="Stop a regenerate run",
  responses={
    200: {
      "description": "The run. Its `status` stays `running` until its running jobs have ended.",
      "content": {"application/json": {"example": {**RUNNING_EXAMPLE, "done": 230, "cancelled": 178, "remaining": 2}}},
    },
    **NOT_FOUND_RESPONSE,
  },
)
async def stop_regenerate_run(run_id: int, session: SessionDep):
  """
  Cancels the run's queued jobs. The running ones are left to finish: cancel them one by one with `POST /jobs/{job_id}/cancel`.
  Once they have ended, the run is `stopped`. To resume it, start a run with the datasets that remain.

  Stopping a run that has ended changes nothing.

  **Access:** owner.
  """
  run = await get_run(session, run_id)

  queued_query = select(Job).where(Job.run_id == run_id, Job.status == JobStatus.queued).order_by(col(Job.id)).with_for_update(skip_locked=True)
  finished_at = datetime.now(UTC)
  for job in (await session.exec(queued_query)).all():
    job.status = JobStatus.cancelled
    job.finished_at = finished_at
    job.log = append_log(job.log, f"Was cancelled when regenerate run {run_id} was stopped")
    session.add(job)

  await session.commit()
  await session.refresh(run)

  return await read_run(session, run)


CLEANUP_JOB_EXAMPLE = {
  "id": 6230,
  "dataset_id": None,
  "type": "cleanup",
  "status": "queued",
  "progress": None,
  "error": None,
  "log": "",
  "result": None,
  "created_at": "2024-11-02T12:00:00Z",
  "started_at": None,
  "finished_at": None,
}


@admin_router.post(
  "/cleanup",
  response_model=JobRead,
  status_code=202,
  summary="Delete old jobs and expired exports",
  responses={202: {"description": "The cleanup job.", "content": {"application/json": {"example": CLEANUP_JOB_EXAMPLE}}}},
)
async def clean_up(session: SessionDep):
  """
  Queues a `cleanup` job, which deletes what's no longer needed.

  - Jobs that ended more than 7 days ago, and the regenerate runs older than that whose jobs are all deleted.
  - The zip files of exports that are past their `expires_at` from the bucket. The exports are marked `expired`. Also zip files
    older than 2 hours that no ready export points to, e.g. left by a failed job.

  If one of them fails, the others still run, and the job fails with the errors.

  **Access:** owner.
  """
  return await enqueue(session, JobType.cleanup)


@datasets_router.post(
  "/{dataset_id}/bump-version",
  response_model=DatasetVersion,
  summary="Increase a dataset's version by hand",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    200: {"description": "The dataset's new version.", "content": {"application/json": {"example": {"dataset_id": 123, "version": 15}}}},
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist."},
  },
)
async def bump_version(dataset_id: int, session: SessionDep):
  """
  Increases the dataset's `version` by one to invalidate its cache.

  **Access:** user (own datasets) or owner.
  """
  # Locked, so concurrent requests each increase the version
  dataset = await session.get(Dataset, dataset_id, with_for_update=True)
  if dataset is None:
    raise not_found("Dataset", dataset_id)

  dataset.version += 1
  session.add(dataset)
  await session.commit()
  await session.refresh(dataset)
  return DatasetVersion(dataset_id=dataset_id, version=dataset.version)


@datasets_router.post(
  "/{dataset_id}/sync-token",
  response_model=SyncTokenCreated,
  status_code=201,
  summary="Create or rotate a dataset's sync token",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    201: {
      "description": "The new token.",
      "content": {
        "application/json": {"example": {"dataset_id": 123, "token": "dl_sync_123_q8Jf2LmX0vR7tYc4WnB9sKe1", "created_at": "2024-11-02T10:00:00Z"}}
      },
    },
    404: {"model": ErrorResponse, "description": "The dataset doesn't exist."},
    422: {
      "model": ErrorResponse,
      "description": "The dataset is a link dataset and can't be synced.",
      "content": {"application/json": {"example": {"detail": "Dataset 2 is a link dataset and can't be synced", "code": "link_dataset"}}},
    },
  },
)
async def create_sync_token(dataset_id: int, session: SessionDep):
  """
  Creates a token that lets an external caller, such as a processing pipeline, trigger syncs of this one dataset
  (`POST /datasets/{dataset_id}/sync`) and nothing else. Creating a new token replaces the old one, which stops working at once.

  The token is shown only in this response and is stored hashed.

  **Access:** user (own datasets) or owner.
  """
  await get_data_dataset(session, dataset_id, VERBS[JobType.sync])

  token = f"{SYNC_TOKEN_PREFIX}{dataset_id}_{secrets.token_urlsafe(32)}"
  values = {"token_hash": hash_sync_token(token), "created_at": func.now()}
  upsert = insert(SyncToken).values(dataset_id=dataset_id, **values).on_conflict_do_update(index_elements=["dataset_id"], set_=values)
  created_at = (await session.exec(upsert.returning(SyncToken.created_at))).one()[0]  # type: ignore[call-overload]
  await session.commit()

  return SyncTokenCreated(dataset_id=dataset_id, token=token, created_at=created_at)
