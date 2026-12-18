import os
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field
from sqlmodel import select

from app import git
from app.enums import AttachmentStatus, JobType
from app.git import GitError
from app.models import Attachment, Dataset
from app.storage import attachments_dir, attachments_tmp_dir, is_safe_relative_path
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams

DEFAULT_MAX_SIZE = 2_000_000  # bytes


def attachment_max_size() -> int:
  """The largest attachment that is pulled: `ATTACHMENT_MAX_SIZE` in bytes, 2 MB by default."""
  value = os.getenv("ATTACHMENT_MAX_SIZE", "").strip()
  if not value:
    return DEFAULT_MAX_SIZE

  try:
    size = int(value)
  except ValueError:
    raise RuntimeError(f"ATTACHMENT_MAX_SIZE must be a whole number of bytes, not {value!r}") from None
  if size <= 0:
    raise RuntimeError(f"ATTACHMENT_MAX_SIZE must be positive, not {size}")
  return size


class AttachmentPullResult(BaseModel):
  """The result of an `attachment_pull` job."""

  commit: str = Field(description="The commit of the default branch that was read.")
  pulled: int = Field(description="Attachments whose content was copied, as they were new or had changed.")
  unchanged: int = Field(description="Attachments that hadn't changed.")
  missing: int = Field(description="Attachments no longer in the repository.")
  deleted: int = Field(description="Copies of removed attachments that were deleted.")


@dataclass
class Pulled:
  """An attachment whose new content was downloaded to `staged`."""

  blob_sha: str
  size: int
  staged: Path


class AttachmentPullHandler(Handler[NoParams]):
  """
  Copies the new and changed attachments of a dataset from the default branch of its git repository, marks the ones no longer in it
  `missing`, and deletes the copies of removed attachments. Only the attached files are downloaded.

  The files are downloaded to `attachments_tmp_dir` first. They're moved into `attachments_dir` in the transaction that updates the
  attachments, also if an attachment is removed or `repository_url` changes during the pull.
  """

  type = JobType.attachment_pull
  params_model = NoParams

  async def run(self, context: JobContext, params: NoParams) -> AttachmentPullResult:
    dataset_id = context.dataset_id
    if dataset_id is None:
      raise JobError("An attachment_pull job needs a dataset")

    async with context.session() as session:
      dataset = await session.get(Dataset, dataset_id)
      attachments = list((await session.exec(select(Attachment).where(Attachment.dataset_id == dataset_id))).all())
    if dataset is None:
      raise JobError(f"Dataset {dataset_id} doesn't exist")
    if not dataset.repository_url:
      raise JobError(f"Dataset {dataset_id} has no repository_url")
    url = dataset.repository_url
    max_size = attachment_max_size()

    await context.log(f"Reading {url}")
    try:
      commit = await git.fetch(dataset_id, url)
      in_repository = {file.path: file.blob_sha for file in await git.list_files(dataset_id)}
    except GitError as error:
      raise JobError(error.detail) from None

    # download the new and changed attachments
    staging = attachments_tmp_dir(dataset_id)
    shutil.rmtree(staging, ignore_errors=True)
    pulled: dict[int, Pulled] = {}
    too_large: list[str] = []
    try:
      for attachment in attachments:
        assert attachment.id is not None
        blob_sha = in_repository.get(attachment.path)
        if blob_sha is None or not is_safe_relative_path(attachment.path):
          continue  # missing

        attachment_copy_path = attachments_dir(dataset_id) / attachment.path
        if attachment.blob_sha == blob_sha and attachment_copy_path.is_file():
          continue  # unchanged

        try:
          size = await git.write_blob(dataset_id, blob_sha, staging / attachment.path, max_size=max_size)
        except GitError as error:
          if error.code != "file_too_large":
            raise JobError(error.detail) from None
          too_large.append(attachment.path)
          await context.log(f"Skipped {attachment.path}: {error.detail}")
          continue

        pulled[attachment.id] = Pulled(blob_sha=blob_sha, size=size, staged=staging / attachment.path)
        await context.log(f"Pulled {attachment.path} ({size} bytes)")
        await context.progress(len(pulled) / len(attachments))

      result = await self._move_and_update_attachments(context, dataset_id, url, commit, in_repository, pulled)
    finally:
      shutil.rmtree(staging, ignore_errors=True)

    await context.log(
      f"Done: pulled {result.pulled}, unchanged {result.unchanged}, missing {result.missing}, deleted {result.deleted} copies of removed attachments"
    )
    if too_large:
      count = "1 attachment is" if len(too_large) == 1 else f"{len(too_large)} attachments are"
      pulled_or_not = "wasn't" if len(too_large) == 1 else "weren't"
      raise JobError(f"{count} larger than the limit of {max_size} bytes and {pulled_or_not} pulled: {', '.join(too_large)}", result=result)

    return result

  async def _move_and_update_attachments(
    self, context: JobContext, dataset_id: int, url: str, commit: str, in_repository: dict[str, str], pulled: dict[int, Pulled]
  ) -> AttachmentPullResult:
    """Moves the pulled files into place and updates the attachments, then deletes the copies of removed attachments."""
    folder = attachments_dir(dataset_id)
    counts = {"pulled": 0, "unchanged": 0, "missing": 0}

    async with context.session() as session:
      # the repository url may have changed while the repository was listed, so check it again before replacing the files
      dataset = await session.get(Dataset, dataset_id, with_for_update=True)
      if dataset is None or dataset.repository_url != url:
        raise JobError("repository_url changed while the attachments were pulled. Pull them again")

      # read again, as attachments may have been added or removed during the pull
      attachments = (await session.exec(select(Attachment).where(Attachment.dataset_id == dataset_id))).all()
      for attachment in attachments:
        assert attachment.id is not None
        if (new := pulled.get(attachment.id)) is not None:
          # move the new content into place and update the attachment
          destination = folder / attachment.path
          destination.parent.mkdir(parents=True, exist_ok=True)
          new.staged.replace(destination)
          attachment.sqlmodel_update({"status": AttachmentStatus.ok, "blob_sha": new.blob_sha, "size": new.size, "pulled_at": datetime.now(UTC)})
          counts["pulled"] += 1
        elif attachment.path not in in_repository or not is_safe_relative_path(attachment.path):
          # the attachment is no longer in the repository, so mark it missing and keep the last copy
          attachment.status = AttachmentStatus.missing
          counts["missing"] += 1
        elif attachment.blob_sha == in_repository[attachment.path]:
          # the attachment is still in the repository and hasn't changed, so leave it as it is
          attachment.status = AttachmentStatus.ok
          counts["unchanged"] += 1
        else:
          # the attachment is still in the repository but has changed, but it wasn't pulled because it was too large
          continue
        session.add(attachment)

      kept = {attachment.path for attachment in attachments}
      await session.commit()

    deleted = delete_other_files(folder, kept)
    return AttachmentPullResult(commit=commit, deleted=deleted, **counts)


def delete_other_files(folder: Path, kept: set[str]) -> int:
  """Deletes the files in `folder` whose path isn't in `kept`, and the folders that are empty then. Returns how many files were deleted."""
  if not folder.exists():
    return 0

  deleted = 0
  for path in sorted(folder.rglob("*"), reverse=True):  # files before the folders that hold them
    if path.is_dir():
      if not any(path.iterdir()):
        # delete the empty folder
        path.rmdir()
    elif path.relative_to(folder).as_posix() not in kept:
      path.unlink()
      deleted += 1
  return deleted
