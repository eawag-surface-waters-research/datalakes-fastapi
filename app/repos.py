"""
A dataset's data lives in one Icechunk repository at `repo_dir(dataset_id)` on the local filesystem.
"""

import icechunk as ic

from app.storage import repo_dir

BRANCH = "main"

# Icechunk warns at every open that local storage isn't safe for concurrent commits.
# This is no problem for us since it is ensured that only one job per dataset is running at a time.
# Thus, we can silence the warning.
ic.set_logs_destination("python")
ic.set_logs_filter("warn,icechunk_arrow_object_store=error,icechunk_storage::readback=error")


def _storage(dataset_id: int) -> ic.Storage:
  return ic.local_filesystem_storage(str(repo_dir(dataset_id)))


def open_repo(dataset_id: int) -> ic.Repository | None:
  """The dataset's repository or `None` if it has none yet."""
  storage = _storage(dataset_id)
  if not ic.Repository.exists(storage):
    return None
  return ic.Repository.open(storage)


def open_or_create_repo(dataset_id: int) -> ic.Repository:
  """The dataset's repository. Created if it doesn't exist yet."""
  return ic.Repository.open_or_create(_storage(dataset_id))
