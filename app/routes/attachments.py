import mimetypes
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Body
from fastapi.responses import FileResponse
from sqlmodel import and_, col, select

from app.auth import EDITOR_RESPONSES, REQUIRE_EDITOR, REQUIRE_SYNC_ACCESS, SYNC_RESPONSES
from app.database import SessionDep
from app.enums import AttachmentStatus, JobStatus, JobType
from app.errors import ApiError, ErrorResponse, not_found
from app.models import Attachment, Dataset, Job, RepositoryFile
from app.routes.jobs import QUEUED_JOB_EXAMPLE
from app.routes.sync import job_in_progress_error
from app.schemas import AttachmentCreate, AttachmentRead, JobRead, RepositoryFileRead
from app.storage import attachments_dir, is_safe_relative_path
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

  await ensure_no_active_repository_job(session, dataset_id)
  return await enqueue(session, type, dataset_id=dataset_id)


async def ensure_no_active_repository_job(session: SessionDep, dataset_id: int) -> None:
  """Raises 409 if a `repository_list` or `attachment_pull` job of the dataset is queued or running."""
  active_query = (
    select(Job)
    .where(Job.dataset_id == dataset_id, col(Job.type).in_(REPOSITORY_JOB_TYPES), col(Job.status).in_([JobStatus.queued, JobStatus.running]))
    .order_by(col(Job.id))
    .limit(1)
  )

  if (active := (await session.exec(active_query)).first()) is not None:
    raise job_in_progress_error(dataset_id, active)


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


PENDING_ATTACHMENT_EXAMPLE = {
  "id": 42,
  "dataset_id": 123,
  "path": "notes/events.csv",
  "status": "pending",
  "blob_sha": None,
  "size": None,
  "pulled_at": None,
  "created_at": "2024-10-30T10:25:03Z",
}
ATTACHMENTS_EXAMPLE = [
  {
    "id": 41,
    "dataset_id": 123,
    "path": "README.md",
    "status": "ok",
    "blob_sha": "8f94139338f9404f26296befa88755fc2598c289",
    "size": 2048,
    "pulled_at": "2024-10-30T10:21:12Z",
    "created_at": "2024-10-12T08:02:40Z",
  },
  PENDING_ATTACHMENT_EXAMPLE,
]


@router.get(
  "/{dataset_id}/attachments",
  response_model=list[AttachmentRead],
  summary="List a dataset's attachments",
  responses={200: {"description": "The attachments.", "content": {"application/json": {"example": ATTACHMENTS_EXAMPLE}}}, **NOT_FOUND_RESPONSE},
)
async def list_attachments(dataset_id: int, session: SessionDep):
  """
  Lists the files attached to the dataset from its git repository, sorted by path, with whether their content has been copied yet.

  Attachments are documents that go with the dataset, such as a README or the processing scripts.

  - **Drafts:** listed like any other.
  - **Link datasets:** listed like any other.

  **Access:** public.
  """
  if await session.get(Dataset, dataset_id) is None:
    raise not_found("Dataset", dataset_id)
  query = select(Attachment).where(Attachment.dataset_id == dataset_id).order_by(col(Attachment.path))
  return list((await session.exec(query)).all())


@router.post(
  "/{dataset_id}/attachments",
  response_model=AttachmentRead,
  status_code=201,
  summary="Attach a file of the dataset's git repository",
  dependencies=REQUIRE_EDITOR,
  responses={
    **EDITOR_RESPONSES,
    201: {"description": "The file was attached.", "content": {"application/json": {"example": PENDING_ATTACHMENT_EXAMPLE}}},
    **NOT_FOUND_RESPONSE,
    409: {
      "model": ErrorResponse,
      "description": "The file is already attached to the dataset.",
      "content": {
        "application/json": {"example": {"detail": "notes/events.csv is already attached to dataset 123 (attachment 42)", "code": "already_attached"}}
      },
    },
    422: {
      "model": ErrorResponse,
      "description": "The path isn't in the repository listing, or the request is invalid.",
      "content": {
        "application/json": {
          "examples": {
            "not_in_repository": {
              "summary": "The path isn't in the repository listing",
              "value": {
                "detail": "notes/event.csv is not in the repository of dataset 123. List the repository to see its current files.",
                "code": "not_in_repository",
              },
            },
            "wrong_type": {
              "summary": "A field has the wrong type",
              "value": {"detail": "path: Input should be a valid string", "code": "validation_error"},
            },
          }
        }
      },
    },
  },
)
async def add_attachment(dataset_id: int, data: Annotated[AttachmentCreate, Body(examples=[{"path": "notes/events.csv"}])], session: SessionDep):
  """
  Attaches a file of the dataset's git repository to the dataset. The path must be in the repository listing.

  The new attachment is `pending` and its content is copied by the next `attachment_pull` job.
  Attaching a file doesn't change the dataset's `version`.

  - **Drafts:** files can be attached as usual.
  - **Link datasets** can have attachments too.

  **Access:** user (own datasets) or owner.
  """
  # Locked, so two requests for the same file can't both pass the check below, and the listing can't be replaced meanwhile
  if await session.get(Dataset, dataset_id, with_for_update=True) is None:
    raise not_found("Dataset", dataset_id)

  listed = select(RepositoryFile.id).where(RepositoryFile.dataset_id == dataset_id, RepositoryFile.path == data.path)
  if (await session.exec(listed)).first() is None:
    raise ApiError(
      422, "not_in_repository", f"{data.path} is not in the repository of dataset {dataset_id}. List the repository to see its current files."
    )

  existing = (await session.exec(select(Attachment).where(Attachment.dataset_id == dataset_id, Attachment.path == data.path))).first()
  if existing is not None:
    raise ApiError(409, "already_attached", f"{data.path} is already attached to dataset {dataset_id} (attachment {existing.id})")

  attachment = Attachment(dataset_id=dataset_id, path=data.path)
  session.add(attachment)
  await session.commit()
  await session.refresh(attachment)
  return attachment


@router.delete(
  "/{dataset_id}/attachments/{attachment_id}",
  status_code=204,
  summary="Remove an attachment",
  dependencies=REQUIRE_EDITOR,
  responses={**EDITOR_RESPONSES, 204: {"description": "The attachment was removed."}, **NOT_FOUND_RESPONSE},
)
async def delete_attachment(dataset_id: int, attachment_id: int, session: SessionDep):
  """
  Removes a file from the dataset's attachments. It stays in the git repository and can be attached again.

  **Access:** user (own datasets) or owner.
  """
  attachment = await session.get(Attachment, attachment_id)
  if attachment is None or attachment.dataset_id != dataset_id:
    raise not_found("Attachment", attachment_id)
  await session.delete(attachment)
  await session.commit()


@router.post(
  "/{dataset_id}/attachments/pull",
  response_model=JobRead,
  status_code=202,
  summary="Update a dataset's attachments from its git repository",
  dependencies=REQUIRE_SYNC_ACCESS,
  responses={
    **SYNC_RESPONSES,
    **job_queued_response(JobType.attachment_pull),
    **NOT_FOUND_RESPONSE,
    **REPOSITORY_JOB_CONFLICT_RESPONSE,
    **NO_REPOSITORY_RESPONSE,
  },
)
async def pull_attachments(dataset_id: int, session: SessionDep):
  """
  Queues an `attachment_pull` job and returns it. The worker reads the default branch of the dataset's git repository, then for each
  attachment:

  - **New** (`pending`) or **changed** in the repository (its `blob_sha` differs): copies the content and marks it `ok`.
  - **Unchanged**: leaves it as it is, without downloading it.
  - **Removed** from the repository: marks it `missing` and keeps the last copy, so it can still be downloaded. It's `ok` again if the
    file comes back.

  Only the attached files are downloaded. The copies of removed attachments are deleted. A file larger than
  2 MB fails the job, but the other attachments are still pulled.

  Only one `repository_list` or `attachment_pull` job per dataset runs at a time. If one is already queued or running, this returns 409
  with the job's ID.

  **Access:** user (own datasets) or owner, or the dataset's sync token.
  """
  return await queue_repository_job(session, dataset_id, JobType.attachment_pull)


@router.get(
  "/{dataset_id}/attachments/{attachment_id}/download",
  response_class=FileResponse,
  summary="Download an attachment",
  responses={
    200: {
      "description": "The file's content. The content type is guessed from the file name, e.g. `text/csv` for `events.csv`, and is "
      "`application/octet-stream` if unknown.",
      "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
      "headers": {
        "Content-Disposition": {
          "description": "Makes browsers save the file under its name, rather than show it.",
          "schema": {"type": "string"},
          "example": 'attachment; filename="events.csv"',
        }
      },
    },
    404: {
      "model": ErrorResponse,
      "description": "The dataset or attachment doesn't exist, or the attachment hasn't been pulled yet.",
      "content": {
        "application/json": {
          "examples": {
            "not_found": {"summary": "The attachment doesn't exist", "value": {"detail": "Attachment 99 not found", "code": "not_found"}},
            "pending": {
              "summary": "The attachment hasn't been pulled yet",
              "value": {"detail": "Attachment 42 hasn't been pulled yet.", "code": "attachment_pending"},
            },
          }
        }
      },
    },
  },
)
async def download_attachment(dataset_id: int, attachment_id: int, session: SessionDep):
  """
  Returns the attachment's content as it was at the last `attachment_pull` job, as a download named after the file. A `missing`
  attachment returns the last copy pulled before it was removed from the repository.

  **Access:** public.
  """
  attachment = await session.get(Attachment, attachment_id)
  if attachment is None or attachment.dataset_id != dataset_id:
    raise not_found("Attachment", attachment_id)

  path = attachments_dir(dataset_id) / attachment.path
  if attachment.status == AttachmentStatus.pending or not is_safe_relative_path(attachment.path) or not path.is_file():
    raise ApiError(404, "attachment_pending", f"Attachment {attachment_id} hasn't been pulled yet.")

  name = PurePosixPath(attachment.path).name
  media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
  # `attachment` so browsers save the file rather than render it (it may be HTML), and `nosniff` so they don't guess another type
  return FileResponse(
    path, media_type=media_type, filename=name, content_disposition_type="attachment", headers={"X-Content-Type-Options": "nosniff"}
  )
