import asyncio
from datetime import UTC, datetime

from pydantic import Field
from sqlmodel import col, update

from app.enums import FeatureType, JobType
from app.file_reading import DataError, axis_variable, cast_depth_variable
from app.models import File, Source
from app.repos import BRANCH, clean_up, open_or_create_repo
from app.worker.build import (
  FailedFile,
  Update,
  WriteMode,
  affected_range,
  check_files,
  depth_parameter_id,
  load_coverage,
  load_sources,
  load_variables,
  read_coverage,
  switch,
  write_changes,
)
from app.worker.context import JobContext, JobError
from app.worker.handlers.base import Handler, NoParams
from app.worker.handlers.fetch import FetchHandler, FetchResult

FETCH_PROGRESS = 0.5  # the part of a sync's progress that its fetch reports
CHECK_PROGRESS = 0.6  # the end of the part the file checks report. Writing the data reports the rest.


class SyncResult(FetchResult):
  files_checked: int = Field(description="Files checked against the dataset's variables")
  files_ignored: int = Field(description="Files that aren't NetCDF, left out of the data")
  files_failed: list[FailedFile] = Field(description="Files that failed the checks, with their problems")
  write: WriteMode | None = Field(
    default=None,
    description="How the data was written: `all` of it, the changed time steps `in_place`, or everything `from` `written_from` on. "
    "`null` if nothing changed",
  )
  written_from: datetime | None = Field(default=None, description="Where the rewritten data starts. `null` when all of it was written")
  snapshot_id: str | None = Field(default=None, description="The snapshot of the dataset's repository that holds the new data, if any")
  version: int = Field(description="The dataset's version after the job. It goes up when the data changes")


class SyncHandler(Handler[NoParams]):
  """
  Updates a dataset from its source: a fetch, then processing of the new, changed and removed files.
  The data is written to the dataset's Icechunk repository, and only the time range that new, changed and removed files touch is
  written again. Committing it creates a snapshot, and switching the dataset to that snapshot also recomputes its time and depth
  extents and increases its `version`.
  If the fetch fails, the sync fails with the fetch's error. If a file fails the checks, the sync fails with every file's problems,
  after the files that passed were written, unless the dataset has never been built.
  """

  type = JobType.sync
  params_model = NoParams

  def __init__(self) -> None:
    self.fetcher = FetchHandler()

  async def run(self, context: JobContext, params: NoParams) -> SyncResult:
    if context.dataset_id is None:
      raise JobError("A sync job needs a dataset")

    # Fetch: make the archive match the source. New and changed files are copied and marked `new` in the index, removed files are deleted from the archive and the index
    with context.progress_range(0, FETCH_PROGRESS):
      fetched = await self.fetcher.fetch(context)
    await context.progress(FETCH_PROGRESS)

    # Build the new, changed and removed files, whose old time ranges come from `fetched`
    result = await build(
      context, context.dataset_id, fetched.result, [*fetched.changed, *fetched.removed], check_progress=(FETCH_PROGRESS, CHECK_PROGRESS)
    )

    # Record the successful sync on the source
    await _mark_synced(context, context.dataset_id)
    return result


async def build(
  context: JobContext,
  dataset_id: int,
  fetch_result: FetchResult,
  old_files: list[File],
  *,
  check_progress: tuple[float, float],
  rebuild: bool = False,
) -> SyncResult:
  """
  Processes a dataset's archived files into its data, after a fetch (a sync) or on their own (a rebuild).

  A sync writes only the time range of the files marked `new` and of `old_files`, the index entries of the changed and removed
  files as they were before the fetch. A `rebuild` checks every archived file strictly, as for a dataset that has never been built
  (one failing file fails the job before anything is written), and writes all the data again.
  """
  # 1. Load the dataset's variables (the schema of its files)
  dataset, variables = await load_variables(context, dataset_id)
  feature_type = dataset.feature_type
  if feature_type is None:
    raise JobError(f"Dataset {dataset_id} has no feature_type")
  profile = feature_type == FeatureType.profile

  try:
    if profile:
      depth = cast_depth_variable(variables, await depth_parameter_id(context))  # the casts' depth coordinate
    else:
      depth = axis_variable(variables, feature_type)  # the second axis (a timeSeriesProfile's depth), the union of the files' values
  except DataError as error:
    raise JobError(f"Dataset {dataset_id}'s variables don't fit a {feature_type}: {error}") from None

  # 2. Check the files to build against the variables and record the outcome in the file index:
  #  - Not built yet, or a rebuild (strict): every archived file is checked, and one failing or unsupported file fails the job before anything is written.
  #  - Built: only the `new` files are checked. A failing file is marked `failed` and skipped, a file in another format is marked `ignored`, the others go on.
  with context.progress_range(*check_progress):
    checked = await check_files(context, dataset, variables, depth, profile, strict=rebuild)

  result = SyncResult(
    **fetch_result.model_dump(),
    files_checked=len(checked.checks),
    files_ignored=len(checked.ignored),
    files_failed=checked.failed_files,
    version=dataset.version,
  )
  if checked.strict and checked.failed:
    raise JobError(checked.error(), result=result)

  # 3. The time range whose data changes: that of each new file, the old and new ones of a changed file, and the old one of a removed file.
  # A rebuild writes everything anyway
  affected = None if rebuild else affected_range(checked, old_files)
  sources = await load_sources(context, dataset_id)

  # 4. Write the changes into a session of the dataset's repository
  repo = await asyncio.to_thread(open_or_create_repo, dataset_id)
  if not rebuild and dataset.snapshot_id is not None and repo.lookup_branch(BRANCH) != dataset.snapshot_id:
    # an earlier job committed but couldn't switch the dataset to its snapshot.
    # since the database is the source of truth, reset the repository to the dataset's snapshot so the new data is written on top of it.
    # A rebuild writes everything again, so it doesn't matter what the branch has. The repository may even be new, without the dataset's snapshot
    repo.reset_branch(BRANCH, dataset.snapshot_id)
    await context.log(f"Warning: the repository was ahead of the dataset, reset it to snapshot {dataset.snapshot_id}")

  build_everything_reason = None
  if dataset.built_at is None:
    build_everything_reason = "the dataset has never been built"
  elif rebuild:
    build_everything_reason = "the dataset is rebuilt"
  elif dataset.snapshot_id is None:
    build_everything_reason = "the dataset has no data in its repository yet"

  session = repo.writable_session(BRANCH)
  await context.log("Writing the data")
  try:
    # in a thread, so the event loop stays free while the files are read and the chunks are written
    changes = await asyncio.to_thread(
      write_changes, session, sources, variables, feature_type, checked, affected, build_everything_reason, fresh=rebuild
    )
  except DataError as error:
    raise JobError(f"Nothing was written: {error}", result=result) from None
  await context.progress(1)

  # 5. Compute when each data variable has data, and commit
  snapshot_id = coverage = None
  if changes is not None and session.has_uncommitted_changes:
    for warning in changes.written.warnings:
      await context.log(f"Warning: {warning}")
    await context.log(_describe(changes, "casts" if profile else "time steps"))

    stored = await load_coverage(context, dataset_id, intervals=not profile)
    coverage = await asyncio.to_thread(read_coverage, session, variables, feature_type, stored, changes.written_from)
    # each variable has its own casts or intervals: the count is their sum over the variables, without the masked ones
    unmasked = [recomputed for (_, masked), recomputed in coverage.items() if not masked]
    count = f"{sum(len(recomputed.intervals) for recomputed in unmasked)} {'casts' if profile else 'intervals'} over all variables"
    if all(recomputed.since is None for recomputed in coverage.values()):
      await context.log(f"Computed the availability of {len(unmasked)} variables: {count}")
    else:
      await context.log(f"Computed the availability of {len(unmasked)} variables again from the changes on: {count}")

    snapshot_id = session.commit(f"job {context.job_id}: {changes.mode} ({changes.reason})", metadata={"job_id": context.job_id})

  # 6. In one transaction: switch to the new snapshot, recompute the time and depth extents, increase the `version`, replace the coverage
  # and mark the written files `ok`.
  result.version = await switch(context, dataset_id, changes, snapshot_id, checked.passed, depth_from_index=profile, coverage=coverage)
  if snapshot_id is not None and changes is not None:
    result.write, result.written_from, result.snapshot_id = changes.mode, changes.written_from, snapshot_id
    await context.log(f"Switched to the new data, the dataset's version is now {result.version}")

    # 7. Delete what old snapshots used.
    try:
      cleanup = clean_up(repo)
    except Exception as error:  # noqa: BLE001
      await context.log(f"Warning: cleaning up the repository failed, it's tried again at the next sync: {error}")
    else:
      if cleanup is not None:
        summary = cleanup.summary
        await context.log(
          f"Cleaned up the repository: expired {cleanup.snapshots_expired} snapshots, deleted {summary.chunks_deleted} chunks "
          f"({summary.bytes_deleted / 1e6:.1f} MB)"
        )

  # 8. If a file failed, fail the job with the grouped problems
  if checked.failed:
    raise JobError(checked.error(), result=result)
  return result


async def _mark_synced(context: JobContext, dataset_id: int) -> None:
  """Sets the source's `last_synced_at` to now"""
  async with context.session() as session:
    statement = update(Source).where(col(Source.dataset_id) == dataset_id).values(last_synced_at=datetime.now(UTC), updated_at=col(Source.updated_at))
    await session.exec(statement)
    await session.commit()


def _describe(changes: Update, rows_name: str) -> str:
  rows = changes.written.rows
  if changes.mode == WriteMode.all:
    return f"Wrote all data, {rows} {rows_name}, as {changes.reason}"
  start = changes.written_from.isoformat() if changes.written_from else "?"
  if changes.mode == WriteMode.in_place:
    return f"Rewrote {rows} {rows_name} in place from {start}, as {changes.reason}"
  return f"Rewrote the data from {start}, {rows} {rows_name}, as {changes.reason}"
