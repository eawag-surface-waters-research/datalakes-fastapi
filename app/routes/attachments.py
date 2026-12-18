from fastapi import APIRouter
from sqlmodel import and_, col, select

from app.auth import REQUIRE_SYNC_ACCESS, SYNC_RESPONSES
from app.database import SessionDep
from app.enums import JobStatus, JobType
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Attachment, Dataset, Job, RepositoryFile
from app.routes.jobs import QUEUED_JOB_EXAMPLE
from app.routes.sync import job_in_progress_error
from app.schemas import JobRead, RepositoryFileRead
from app.worker.queue import enqueue

router = APIRouter(prefix="/datasets", tags=["Attachments"])

REPOSITORY_JOB_TYPES = (JobType.repository_list, JobType.attachment_pull)  # only one of these runs per dataset at a time

NOT_FOUND_RESPONSE = {404: {"model": ErrorResponse, "description": "The resource doesn't exist."}}
REPOSITORY_JOB_CONFLICT_RESPONSE = {
  409: {
    "model": ErrorResponse,
    "description": "A `repository_list` or `attachment_pull` job of the dataset is already queued or running. Try again when it has ended.",
    "content": {"application/json": {"example": {"detail": "Dataset 123 already has a job queued (job 5820)", "code": "job_in_progress"}}},
  }
}
NO_REPOSITORY_RESPONSE = {
  422: {
    "model": ErrorResponse,
    "description": "The dataset has no `repository_url`.",
    "content": {"application/json": {"example": {"detail": "Dataset 512 has no repository_url.", "code": "no_repository"}}},
  }
}


def job_queued_response(type: JobType) -> dict:
  return {202: {"description": "The job was queued.", "content": {"application/json": {"example": {**QUEUED_JOB_EXAMPLE, "type": type}}}}}


async def queue_repository_job(session: SessionDep, dataset_id: int, type: JobType) -> Job:
  """
  Queues a `repository_list` or `attachment_pull` job for a dataset.
  Raises 404 for an unknown dataset, 422 for a dataset without `repository_url`, and 409 if another such job is queued or running.
  """
  # Locking the dataset row makes concurrent requests for the same dataset wait here, so only one of them queues a job.
  # The lock is released by the commit in `enqueue`, or by the rollback when an error is raised.
  dataset = await session.get(Dataset, dataset_id, with_for_update=True)
  if dataset is None:
    raise not_found("Dataset", dataset_id)
  if not dataset.repository_url:
    raise ApiError(422, "no_repository", f"Dataset {dataset_id} has no repository_url.")

  active_query = (
    select(Job)
    .where(Job.dataset_id == dataset_id, col(Job.type).in_(REPOSITORY_JOB_TYPES), col(Job.status).in_([JobStatus.queued, JobStatus.running]))
    .order_by(col(Job.id))
    .limit(1)
  )

  if (active := (await session.exec(active_query)).first()) is not None:
    raise job_in_progress_error(dataset_id, active)

  return await enqueue(session, type, dataset_id=dataset_id)


@router.post(
  "/{dataset_id}/repository/list",
  response_model=JobRead,
  status_code=202,
  summary="List the files of a dataset's git repository",
  dependencies=REQUIRE_SYNC_ACCESS,
  responses={
    **SYNC_RESPONSES,
    **job_queued_response(JobType.repository_list),
    **NOT_FOUND_RESPONSE,
    **REPOSITORY_JOB_CONFLICT_RESPONSE,
    **NO_REPOSITORY_RESPONSE,
  },
)
async def list_repository(dataset_id: int, session: SessionDep):
  """
  Queues a `repository_list` job and returns it. The worker reads the default branch of the public git repository in the dataset's
  repository and replaces the dataset's repository listing with the files the branch has now. No file content is downloaded.
  If the branch's latest commit is the one listed last time, the listing is kept as it is.

  The repository URL must be the `https` address of a public repository. It is read anonymously, so a private repository
  fails the job. Submodules and symbolic links aren't listed.

  Only one `repository_list` or `attachment_pull` job per dataset runs at a time. If one is already queued or running, this returns 409
  with the job's ID.

  - **Drafts** are listed as usual.
  - **Link datasets** can have a repository and attachments too.

  **Access:** user (own datasets) or owner, or the dataset's sync token.
  """
  return await queue_repository_job(session, dataset_id, JobType.repository_list)


REPOSITORY_FILES_EXAMPLE = [
  {
    "path": "README.md",
    "blob_sha": "8f94139338f9404f26296befa88755fc2598c289",
    "commit_sha": "b6f1c3e0a2d94f7e8c5b1a3d9e0f2c4b6a8d0e1f",
    "attached": True,
  },
  {
    "path": "notes/events.csv",
    "blob_sha": "3b18e512dba79e4c8300dd08aeb37f8e728b8dad",
    "commit_sha": "b6f1c3e0a2d94f7e8c5b1a3d9e0f2c4b6a8d0e1f",
    "attached": True,
  },
  {
    "path": "scripts/process.py",
    "blob_sha": "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
    "commit_sha": "b6f1c3e0a2d94f7e8c5b1a3d9e0f2c4b6a8d0e1f",
    "attached": False,
  },
]


@router.get(
  "/{dataset_id}/repository/files",
  response_model=list[RepositoryFileRead],
  summary="List the files in a dataset's git repository",
  responses={
    200: {"description": "The repository's files.", "content": {"application/json": {"example": REPOSITORY_FILES_EXAMPLE}}},
    **NOT_FOUND_RESPONSE,
  },
)
async def list_repository_files(dataset_id: int, session: SessionDep):
  """
  Lists the files of the dataset's git repository, as the last `repository_list` job found them, sorted by path. These are the files
  that can be attached.

  The list is empty before the repository is first listed, and after `repository_url` changes until it's listed again.

  - **Drafts:** listed like any other.
  - **Link datasets:** listed like any other.

  **Access:** public.
  """
  if await session.get(Dataset, dataset_id) is None:
    raise not_found("Dataset", dataset_id)

  query = (
    select(RepositoryFile.path, RepositoryFile.blob_sha, RepositoryFile.commit_sha, col(Attachment.id).is_not(None))
    .outerjoin(Attachment, and_(col(Attachment.dataset_id) == RepositoryFile.dataset_id, col(Attachment.path) == RepositoryFile.path))
    .where(RepositoryFile.dataset_id == dataset_id)
    .order_by(col(RepositoryFile.path))
  )
  return [
    RepositoryFileRead(path=path, blob_sha=blob_sha, commit_sha=commit_sha, attached=attached)
    for path, blob_sha, commit_sha, attached in (await session.exec(query)).all()
  ]
