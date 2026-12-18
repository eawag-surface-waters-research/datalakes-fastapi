import shutil
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.enums import JobType
from app.models import Dataset
from app.storage import attachments_dir, git_dir, raw_dir, repo_dir
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler


class DatasetCleanupParams(BaseModel):
  model_config = ConfigDict(extra="forbid")

  dataset_id: int = Field(ge=1, description="The deleted dataset whose files are deleted.")


class DatasetCleanupResult(BaseModel):
  files_deleted: int = Field(description="Number of files deleted from the dataset's archive, Icechunk repository, git clone and attachments")


def delete_folder(folder: Path) -> int:
  """Deletes the folder and everything in it. Returns how many files it held (0 if it didn't exist)"""
  if not folder.exists():
    return 0

  files = sum(1 for path in folder.rglob("*") if not path.is_dir())
  shutil.rmtree(folder)
  return files


class DatasetCleanupHandler(Handler[DatasetCleanupParams]):
  """
  Deletes the local files of a deleted dataset: its archive in `raw/{dataset_id}/`, its Icechunk repository in `icechunk/{dataset_id}/`,
  the clone of its git repository in `git/{dataset_id}/` and its attachments in `attachments/{dataset_id}/`.
  """

  type = JobType.dataset_cleanup
  params_model = DatasetCleanupParams

  async def run(self, context: JobContext, params: DatasetCleanupParams) -> DatasetCleanupResult:
    async with context.session() as session:
      if await session.get(Dataset, params.dataset_id) is not None:
        # a new dataset was created with the same ID before this job ran: its files must not be deleted
        raise JobError(f"Dataset {params.dataset_id} exists, so its files weren't deleted")

    files = 0
    for folder in [raw_dir(params.dataset_id), repo_dir(params.dataset_id), git_dir(params.dataset_id), attachments_dir(params.dataset_id)]:
      await context.log(f"Deleting {folder}")
      files += delete_folder(folder)
    await context.log(f"Deleted {files} files")

    return DatasetCleanupResult(files_deleted=files)
