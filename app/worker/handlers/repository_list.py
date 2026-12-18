from pydantic import BaseModel, Field
from sqlmodel import col, delete, func, insert, select

from app import git
from app.enums import JobType
from app.git import GitError
from app.models import Dataset, RepositoryFile
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams

INSERT_BATCH_SIZE = 5000  # files per statement to avoid "too many SQL variables" errors


class RepositoryListResult(BaseModel):
  """The result of a `repository_list` job."""

  commit: str = Field(description="The commit of the default branch that was listed.")
  files: int = Field(description="Number of files listed.")
  unchanged: bool = Field(description="Whether the commit is the one listed last time, so the listing was kept as it was.")


class RepositoryListHandler(Handler[NoParams]):
  """
  Lists the files on the default branch of the dataset's git repository and replaces the dataset's
  `repository_files` with them. Only commits and trees are downloaded, no file content.
  """

  type = JobType.repository_list
  params_model = NoParams

  async def run(self, context: JobContext, params: NoParams) -> RepositoryListResult:
    dataset_id = context.dataset_id
    if dataset_id is None:
      raise JobError("A repository_list job needs a dataset")

    async with context.session() as session:
      dataset = await session.get(Dataset, dataset_id)

    if dataset is None:
      raise JobError(f"Dataset {dataset_id} doesn't exist")
    if not dataset.repository_url:
      raise JobError(f"Dataset {dataset_id} has no repository_url")
    url = dataset.repository_url

    await context.log(f"Reading {url}")
    try:
      commit = await git.fetch(dataset_id, url)
    except GitError as error:
      raise JobError(error.detail) from None

    # keep the files if the commit was listed already
    # if the repository url changed meanwhile, its files were deleted
    async with context.session() as session:
      listed = (await session.exec(select(RepositoryFile.commit_sha).where(RepositoryFile.dataset_id == dataset_id).limit(1))).first()
      if listed == commit:
        count = (await session.exec(select(func.count()).where(RepositoryFile.dataset_id == dataset_id))).one()
        await context.log(f"Commit {commit} was listed already, so its {count} files are kept as they are")
        return RepositoryListResult(commit=commit, files=count, unchanged=True)

    try:
      files = await git.list_files(dataset_id)
    except GitError as error:
      raise JobError(error.detail) from None

    async with context.session() as session:
      # the repository url may have changed while the repository was listed, so check it again before replacing the files
      dataset = await session.get(Dataset, dataset_id, with_for_update=True)
      if dataset is None or dataset.repository_url != url:
        raise JobError("repository_url changed while the repository was listed. List it again")

      # delete the old files and insert the new ones in batches
      await session.exec(delete(RepositoryFile).where(col(RepositoryFile.dataset_id) == dataset_id))

      rows = [{"dataset_id": dataset_id, "path": file.path, "blob_sha": file.blob_sha, "commit_sha": commit} for file in files]
      for first in range(0, len(rows), INSERT_BATCH_SIZE):
        await session.exec(insert(RepositoryFile).values(rows[first : first + INSERT_BATCH_SIZE]))

      await session.commit()

    await context.log(f"Listed {len(files)} files at commit {commit}")
    return RepositoryListResult(commit=commit, files=len(files), unchanged=False)
