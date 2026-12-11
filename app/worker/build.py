import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

import numpy as np
import xarray as xr
from icechunk import Session
from pydantic import BaseModel
from sqlmodel import col, delete, func, insert, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.cast_store import expected_arrays, rewrite_casts, write_casts
from app.coverage import Recomputed, cast_coverage, flags_in_store, time_series_coverage
from app.datastore import SourceFile, Written, array_names, rewrite_region, write
from app.enums import FeatureType, FileStatus, VariableRole
from app.file_checks import FileCheck, check_file
from app.file_reading import DEPTH_CF_NAME, PROFILE_TIME, axis_noun, axis_variable, time_variable
from app.models import Coverage, Dataset, File, Parameter, Variable
from app.schemas.variables import VariableCommon
from app.storage import raw_dir
from app.worker.context import JobContext, JobError

MAX_GROUPS = 10  # problems listed in a job's error. The rest are counted
MAX_WARNINGS = 20  # warnings written to a job's log. The rest are counted
COVERAGE_BATCH_SIZE = 5000  # coverage rows per insert. Postgres only allows 32767 parameters


class FailedFile(BaseModel):
  path: str
  error: str


class WriteMode(StrEnum):
  all = "all"  # the whole dataset was written again
  in_place = "in_place"  # the time steps of the changed files were written again in place
  from_time = "from"  # everything from the first changed time step on was written again


@dataclass
class Update:
  """What `write_changes` wrote into a session, before it's committed."""

  mode: WriteMode
  written: Written
  written_from: datetime | None  # where the rewritten data starts. `None` when everything was written
  reason: str  # why it was written this way, for the job log


type CoverageKey = tuple[int, bool]  # a data variable's id, and whether its values flagged as bad are masked
type CoverageByVariable = dict[CoverageKey, list[tuple[datetime, datetime]]]  # a dataset's coverage: the intervals of each data variable
type CoverageUpdate = dict[CoverageKey, Recomputed]  # what changes in a dataset's coverage


@dataclass
class Checked:
  """The outcome of checking the files to build."""

  strict: bool  # whether every archived file was checked and one failing file fails the build: the dataset has never been built, or a rebuild
  checks: dict[str, FileCheck]  # by path, every checked file
  failed: list[str]  # paths of the files that failed, including the unsupported ones when strict
  ignored: list[str]  # paths of the unsupported files when not strict

  @property
  def passed(self) -> list[str]:
    return [path for path, check in self.checks.items() if check.ok]

  @property
  def failed_files(self) -> list[FailedFile]:
    return [FailedFile(path=path, error=file_error(self.checks[path])) for path in self.failed]

  def error(self) -> str:
    """The job's error: the failed files' problems, the same problem in several files grouped."""
    total = len(self.checks)
    if self.strict:
      header = f"Nothing was built: {len(self.failed)} of {total} files failed the checks"
    else:
      header = f"{len(self.failed)} of {total} new files failed the checks and were skipped"
    return "\n".join([header, *describe_problems([self.checks[path] for path in self.failed], total)])


async def load_variables(context: JobContext, dataset_id: int) -> tuple[Dataset, list[Variable]]:
  """The dataset and its variables. Fails the job if the dataset has no variables, as there is nothing to check its files against."""
  async with context.session() as session:
    dataset = await session.get(Dataset, dataset_id)
    if dataset is None:
      raise JobError(f"Dataset {dataset_id} no longer exists")
    variables = list((await session.exec(select(Variable).where(Variable.dataset_id == dataset_id).order_by(col(Variable.id)))).all())
  if not variables:
    raise JobError(f"Dataset {dataset_id} has no variables. Fetch, inspect and create the variables, then rebuild it.")
  return dataset, variables


async def depth_parameter_id(context: JobContext) -> int | None:
  """The id of the parameter that marks a profile's depth coordinate, the one with the `cf_name` `DEPTH_CF_NAME`."""
  async with context.session() as session:
    return (await session.exec(select(Parameter.id).where(Parameter.cf_name == DEPTH_CF_NAME).order_by(col(Parameter.id)))).first()


async def check_files(
  context: JobContext,
  dataset: Dataset,
  variables: list[Variable],
  axis_variable: VariableCommon | None = None,
  profile: bool = False,
  strict: bool = False,
) -> Checked:
  """
  Checks the files to build and records the outcome in the file index: a failing file is marked `failed` with its problems, a file
  that isn't NetCDF `ignored` (when not strict), and a passing file stays `new` with the time range it covers and its depths.
  `axis_variable` is the dataset's second axis. Only a vertical one (a `timeSeriesProfile`'s) gives the file's depths, a `timeSeries`'s
  axis (e.g. wavelength) doesn't. `profile` for a profile dataset, whose `axis_variable` is its casts' depth coordinate.
  `strict` (a rebuild) checks every archived file and counts unsupported ones as failed, as for a dataset that has never been built.
  Reports progress from 0 to 1.
  """
  assert dataset.id is not None

  # If this dataset has never been built (or it's rebuilt), check every archived file. Otherwise only the new files, as the others
  # have already been checked and built
  strict = strict or dataset.built_at is None
  vertical = dataset.feature_type == FeatureType.time_series_profile

  async with context.session() as session:
    query = select(File.path).where(File.dataset_id == dataset.id)
    if not strict:
      # only check all files in a strict build, otherwise only the new files
      query = query.where(File.status == FileStatus.new)
    paths = list((await session.exec(query.order_by(col(File.path)))).all())

  await context.log(f"Checking {len(paths)} {'archived' if strict else 'new'} files against {len(variables)} variables")
  archive_path = raw_dir(dataset.id)

  checks: dict[str, FileCheck] = {}
  for done, path in enumerate(paths, start=1):
    # in a thread, so the event loop stays free and the worker sees cancel requests and timeouts while a big file is checked
    checks[path] = await asyncio.to_thread(check_file, archive_path / path, variables, axis_variable, profile=profile, vertical=vertical)
    await context.progress(done / len(paths))

  failed = [path for path, check in checks.items() if not check.ok and (strict or not check.unsupported)]
  ignored = [path for path, check in checks.items() if not strict and check.unsupported]
  checked = Checked(strict=strict, checks=checks, failed=failed, ignored=ignored)

  await _log(context, checked)
  await _record(context, dataset.id, checked, vertical)
  return checked


def affected_range(checked: Checked, old_files: list[File]) -> tuple[datetime, datetime] | None:
  """
  The time range whose data changes: that of the files that passed the checks and the one `old_files` had before the fetch (changed and removed files).
  `None` if nothing changes.
  """
  ranges = [(check.time_start, check.time_end) for check in checked.checks.values() if check.ok]  # the new files that passed the checks
  ranges += [(file.time_start, file.time_end) for file in old_files]  # the old files that were changed or removed
  ranges = [(start, end) for start, end in ranges if start is not None and end is not None]  # only the files that have a time range

  if not ranges:
    return None
  return min(start for start, _ in ranges), max(end for _, end in ranges)  # the time range that covers all of them


async def load_sources(context: JobContext, dataset_id: int) -> list[SourceFile]:
  """The archived files whose data the dataset has: those that are `new` or `ok` and cover a time range."""
  async with context.session() as session:
    query = select(File.path, File.time_start, File.time_end).where(
      File.dataset_id == dataset_id, col(File.status).in_([FileStatus.new, FileStatus.ok]), col(File.time_start).is_not(None)
    )
    rows = (await session.exec(query.order_by(col(File.path)))).all()

  archive = raw_dir(dataset_id)
  return [SourceFile(path=archive / path, time_start=start, time_end=end) for path, start, end in rows if end is not None]


def write_changes(
  session: Session,
  sources: list[SourceFile],
  variables: list[Variable],
  feature_type: FeatureType,
  checked: Checked,
  affected: tuple[datetime, datetime] | None,
  build_everything_reason: str | None,
  fresh: bool = False,
) -> Update | None:
  """
  Writes the changed data into the session in the cheapest way possible:
  1. Everything, if `build_everything_reason` says why (e.g. the dataset was never written), if the store has no data, if the dataset's
     variables differ from the store's, or if the files have axis values (e.g. depths) the store's second axis doesn't have.
  2. Otherwise, the `affected` time steps in place, if the files still have exactly the time steps the store has there.
  3. Otherwise, everything from the start of `affected` on.

  Returns `None` if there is nothing to write.
  """
  if feature_type == FeatureType.profile:
    return _write_cast_changes(session, sources, variables, affected, build_everything_reason)

  time_name = time_variable(variables).key
  axis_var = axis_variable(variables, feature_type)
  current_var_names = array_names(session)
  has_data = time_name in current_var_names

  store_axis = None
  if has_data and axis_var is not None and axis_var.key in current_var_names:
    store_axis = xr.open_zarr(session.store, consolidated=False, chunks=None)[axis_var.key].values

  axis = (
    None if axis_var is None else _axis_values(None if fresh else store_axis, checked)
  )  # the sorted union of the store's axis values and those of the files that passed the checks
  expected_var_names = {variable.key for variable in variables if variable.key != time_name and (axis_var is None or variable.key != axis_var.key)}

  if build_everything_reason is None:
    if not has_data:
      build_everything_reason = "the store has no data yet"
    elif not expected_var_names <= current_var_names or current_var_names - expected_var_names - {time_name} - (
      {axis_var.key} if axis_var else set()
    ):
      build_everything_reason = "the dataset's variables changed"
    elif axis_var is not None and (store_axis is None or not np.array_equal(store_axis, axis)):
      new_values = "depths" if axis_noun(feature_type) == "depth" else f"{axis_var.key} values"
      build_everything_reason = f"a file has {new_values} the dataset didn't have yet"

  if build_everything_reason is not None:
    if not sources and not has_data:
      return None  # nothing to write, the dataset has no data and no files
    # write everything
    return Update(WriteMode.all, write(session, sources, variables, feature_type, axis), None, build_everything_reason)

  if affected is None:
    return None

  start, end = affected
  written = rewrite_region(session, sources, variables, feature_type, axis, start, end)  # rewrite the affected time steps in place if possible
  if written is not None:
    # the changed files have the same time steps as before, so they were rewritten in place
    return Update(WriteMode.in_place, written, start, "the changed files have the same time steps as before")

  # could not rewrite in place, so everything from the first changed time step on is rewritten
  written = write(session, sources, variables, feature_type, axis, start)
  return Update(WriteMode.from_time, written, start, "the changed files add or remove time steps")


def _write_cast_changes(
  session: Session,
  sources: list[SourceFile],
  variables: list[Variable],
  affected: tuple[datetime, datetime] | None,
  build_everything_reason: str | None,
) -> Update | None:
  """`write_changes` for a profile dataset, whose files are casts: all casts, the affected casts in place, or the casts from the first affected one on."""
  names = array_names(session)
  has_data = PROFILE_TIME in names
  if build_everything_reason is None:
    if not has_data:
      build_everything_reason = "the store has no data yet"
    elif names != expected_arrays(variables):
      build_everything_reason = "the dataset's variables changed"

  if build_everything_reason is not None:
    if not sources and not has_data:
      return None
    return Update(WriteMode.all, write_casts(session, sources, variables), None, build_everything_reason)

  if affected is None:
    return None

  start, end = affected
  written = rewrite_casts(session, sources, variables, start, end)
  if written is not None:
    return Update(WriteMode.in_place, written, start, "the changed files have the same casts with the same number of samples as before")

  written = write_casts(session, sources, variables, start)
  return Update(WriteMode.from_time, written, start, "the changed files add, remove or resize casts")


async def load_coverage(context: JobContext, dataset_id: int, intervals: bool) -> CoverageByVariable | None:
  """
  The dataset's stored coverage, that of the snapshot it points at. `None` if it has none yet: it was built before coverage existed,
  or it has no valid values. Without `intervals` (a profile's casts don't need them), `{}` if it has some.
  """
  async with context.session() as session:
    if not intervals:
      exists = (await session.exec(select(Coverage.id).where(Coverage.dataset_id == dataset_id).limit(1))).first()
      return None if exists is None else {}
    query = select(Coverage.variable_id, Coverage.masked, Coverage.start, Coverage.end).where(Coverage.dataset_id == dataset_id)
    rows = (await session.exec(query.order_by(col(Coverage.variable_id), col(Coverage.masked), col(Coverage.start)))).all()

  if not rows:
    return None
  coverage: CoverageByVariable = defaultdict(list)
  for variable_id, masked, start, end in rows:
    coverage[(variable_id, masked)].append((start, end))
  return dict(coverage)


def read_coverage(
  session: Session, variables: list[Variable], feature_type: FeatureType, stored: CoverageByVariable | None, changed_from: datetime | None
) -> CoverageUpdate:
  """
  The coverage of each data variable in the session's store: the intervals of a time series, or the casts of a profile with a valid value.
  Flags have no coverage.
  Each variable has it twice: as stored, and with the values flagged as bad masked. Only the variables with flags are read again for
  the masked coverage, the others have the same both ways.
  After a write that changed the data from `changed_from` on, only the coverage from there on is computed again, joined to the
  `stored` coverage before it. Without `changed_from` (everything was written), or without stored coverage, all of it is computed.
  """
  data_variables = [variable for variable in variables if variable.role == VariableRole.data and variable.id is not None]
  names = array_names(session)
  in_store = [variable for variable in data_variables if variable.key in names]
  # none without data
  coverage: CoverageUpdate = {
    (variable.id, masked): Recomputed([]) for variable in data_variables if variable.id is not None for masked in (False, True)
  }
  if not in_store:
    return coverage

  if stored is None:
    changed_from = None
  ds = xr.open_zarr(session.store, consolidated=False, chunks=None)
  flags: dict[str, list[str]] = defaultdict(list)
  for variable in variables:
    if variable.role == VariableRole.flag and variable.flag_for is not None:
      flags[variable.flag_for].append(variable.key)
  flagged = [variable for variable in in_store if flags_in_store(ds, variable.key, flags[variable.key])]

  def compute(computed: list[Variable], masked: bool) -> dict[str, Recomputed]:
    keys = [variable.key for variable in computed]
    if feature_type == FeatureType.profile:
      return cast_coverage(ds, keys, changed_from, flags if masked else None)
    stored_by_key = (
      None if stored is None else {variable.key: stored.get((variable.id, masked), []) for variable in computed if variable.id is not None}
    )
    return time_series_coverage(ds, time_variable(variables).key, keys, stored_by_key, changed_from, flags if masked else None)

  unmasked, masked = compute(in_store, False), compute(flagged, True)
  for variable in in_store:
    if variable.id is not None:
      coverage[(variable.id, False)] = unmasked[variable.key]
      coverage[(variable.id, True)] = masked.get(variable.key, unmasked[variable.key])  # without flags, masking changes nothing
  return coverage


async def switch(
  context: JobContext,
  dataset_id: int,
  changes: Update | None,
  snapshot_id: str | None,
  passed: list[str],
  depth_from_index: bool = False,
  coverage: CoverageUpdate | None = None,
) -> int:
  """
  In one transaction: points the dataset at the committed snapshot with the extents of its data, increases its `version`,
  updates its `coverage` to that of the snapshot and marks the files that passed the checks `ok`.
  `built_at` is set if the dataset has data.
  With `depth_from_index` (a profile dataset), the depth extents are the range of its `ok` files' depths in the index, as the store
  only has its casts' samples.
  Without a snapshot (nothing was written) only the files are marked.

  Returns the dataset's version.
  """
  async with context.session() as session:
    if passed:
      # mark the files that passed the checks `ok` and clear their error. The others stay `new` or `failed`
      statement = update(File).where(col(File.dataset_id) == dataset_id, col(File.path).in_(passed)).values(status=FileStatus.ok, error=None)
      await session.exec(statement)

    if snapshot_id is not None and changes is not None:
      written = changes.written
      values = {
        "snapshot_id": snapshot_id,
        "time_start": written.time_start,
        "time_end": written.time_end,
        "depth_min": written.depth_min,
        "depth_max": written.depth_max,
        "version": col(Dataset.version) + 1,
      }
      if depth_from_index:
        query = select(func.min(File.depth_min), func.max(File.depth_max)).where(File.dataset_id == dataset_id, File.status == FileStatus.ok)
        values["depth_min"], values["depth_max"] = (await session.exec(query)).one()
      if written.time_start is not None:
        values["built_at"] = datetime.now(UTC)

      statement = update(Dataset).where(col(Dataset.id) == dataset_id).values(**values).returning(col(Dataset.version))
      version = (await session.exec(statement)).scalar_one()

      if coverage is not None:
        await _update_coverage(session, dataset_id, coverage)
    else:
      version = (await session.exec(select(Dataset.version).where(Dataset.id == dataset_id))).one()

    await session.commit()
  return version


async def _update_coverage(session: AsyncSession, dataset_id: int, coverage: CoverageUpdate) -> None:
  """Replaces each variable's stored intervals from the `since` of its `Recomputed` on, or all of them, with the recomputed ones."""
  if all(recomputed.since is None for recomputed in coverage.values()):
    await session.exec(delete(Coverage).where(col(Coverage.dataset_id) == dataset_id))  # all of it, in one statement
  else:
    for (variable_id, masked), recomputed in coverage.items():
      statement = delete(Coverage).where(col(Coverage.variable_id) == variable_id, col(Coverage.masked) == masked)
      if recomputed.since is not None:
        statement = statement.where(col(Coverage.end) >= recomputed.since)
      await session.exec(statement)

  rows = [
    {"dataset_id": dataset_id, "variable_id": variable_id, "masked": masked, "start": start, "end": end}
    for (variable_id, masked), recomputed in coverage.items()
    for start, end in recomputed.intervals
  ]

  for first in range(0, len(rows), COVERAGE_BATCH_SIZE):
    await session.exec(insert(Coverage).values(rows[first : first + COVERAGE_BATCH_SIZE]))


def _axis_values(store_axis: np.ndarray | None, checked: Checked) -> np.ndarray:
  """
  The second axis: the sorted union of the store's axis values and those of the files that passed the checks.
  Missing values (NaN) are left out.
  """
  values = [np.asarray(check.axis_values, dtype="float64") for check in checked.checks.values() if check.ok and check.axis_values is not None]
  if store_axis is not None:
    values.append(np.asarray(store_axis, dtype="float64"))
  axis = np.unique(np.concatenate(values)) if values else np.array([], dtype="float64")
  return axis[np.isfinite(axis)]


def file_error(check: FileCheck) -> str:
  """A failed file's `error` in the index: its problems, one per line."""
  return "\n".join(problem.detail for problem in check.problems)


def describe_problems(checks: list[FileCheck], total: int) -> list[str]:
  """
  One line per problem, with the number of files that have it, most common first, e.g.
  `- 37 of 40 files: no variable 'oxygen' (e.g. L2_202410.nc)`.
  """
  files_by_problem: dict[str, list[str]] = defaultdict(list)
  for check in checks:
    for problem in check.problems:
      files_by_problem[problem.detail].append(problem.file)

  groups = sorted(files_by_problem.items(), key=lambda group: -len(group[1]))  # stable, so ties keep the order they were found in
  lines = [f"- {len(files)} of {total} files: {detail} ({'e.g. ' if len(files) > 1 else ''}{files[0]})" for detail, files in groups[:MAX_GROUPS]]
  if len(groups) > MAX_GROUPS:
    lines.append(f"- and {len(groups) - MAX_GROUPS} other problems, see the file index")
  return lines


async def _log(context: JobContext, checked: Checked) -> None:
  warnings = [warning for check in checked.checks.values() for warning in check.warnings]
  for warning in warnings[:MAX_WARNINGS]:
    await context.log(f"Warning: {warning}")
  if len(warnings) > MAX_WARNINGS:
    await context.log(f"… and {len(warnings) - MAX_WARNINGS} more warnings")

  if checked.ignored:
    await context.log(f"Ignored {len(checked.ignored)} files that aren't NetCDF, e.g. {checked.ignored[0]}")
  await context.log(f"{len(checked.passed)} files passed the checks, {len(checked.failed)} failed")


async def _record(context: JobContext, dataset_id: int, checked: Checked, vertical: bool) -> None:
  """Updates the checked files in the index, in one transaction. Their axis values are their depths only if the axis is `vertical`."""
  async with context.session() as session:
    for path, check in checked.checks.items():
      if path in checked.ignored:
        values = {"status": FileStatus.ignored, "error": file_error(check)}
      elif not check.ok:
        values = {"status": FileStatus.failed, "error": file_error(check)}
      else:
        # stays `new` until its data is written. Clears the error of a file that failed before
        values = {"status": FileStatus.new, "error": None}
      values |= {
        "time_start": check.time_start,
        "time_end": check.time_end,
        "depths": _file_depths(check) if vertical else None,
        "depth_min": check.depth_min,
        "depth_max": check.depth_max,
      }
      await session.exec(update(File).where(col(File.dataset_id) == dataset_id, col(File.path) == path).values(**values))
    await session.commit()


def _file_depths(check: FileCheck) -> list[float] | None:
  if check.axis_values is None:
    return None
  values = np.asarray(check.axis_values, dtype="float64")
  return np.unique(values[np.isfinite(values)]).tolist()
