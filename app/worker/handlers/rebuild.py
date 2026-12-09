from app.enums import JobType
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams
from app.worker.handlers.fetch import FetchResult
from app.worker.handlers.sync import SyncResult, build

CHECK_PROGRESS = 0.3  # the part of a rebuild's progress that the file checks report. Writing the data reports the rest.


class RebuildHandler(Handler[NoParams]):
  """
  Builds a dataset's data again from scratch, from all the files in its archive. Never contacts the source.
  Every archived file is checked against the dataset's variables and all the data is written again into a new snapshot of the
  dataset's repository. If the rebuild fails, nothing is switched.
  Every rebuild is strict, like the first build of a dataset: one failing file, or one that isn't NetCDF, fails the job before
  anything is written.
  The result is a `SyncResult` with nothing fetched.
  """

  type = JobType.rebuild
  params_model = NoParams

  async def run(self, context: JobContext, params: NoParams) -> SyncResult:
    if context.dataset_id is None:
      raise JobError("A rebuild job needs a dataset")

    nothing_fetched = FetchResult(files_new=0, files_changed=0, files_removed=0, files_unchanged=0, bytes_copied=0)
    return await build(context, context.dataset_id, nothing_fetched, [], check_progress=(0, CHECK_PROGRESS), rebuild=True)
