import os
from pathlib import Path


def filesystem_root() -> Path:
  return Path(os.getenv("FILESYSTEM", "filesystem")).resolve()


def raw_dir(dataset_id: int) -> Path:
  """The dataset's archive."""
  return filesystem_root() / "raw" / str(dataset_id)


def repo_dir(dataset_id: int) -> Path:
  """The dataset's Icechunk repository"""
  return filesystem_root() / "icechunk" / str(dataset_id)


def git_dir(dataset_id: int) -> Path:
  """The bare clone of the dataset's git repository"""
  return filesystem_root() / "git" / str(dataset_id)


def attachments_dir(dataset_id: int) -> Path:
  """The content of the dataset's attachments, under their path in the repository"""
  return filesystem_root() / "attachments" / str(dataset_id)


def attachments_tmp_dir(dataset_id: int) -> Path:
  """Where the worker downloads a dataset's attachments before moving them into `attachments_dir`."""
  return filesystem_root() / "tmp" / "attachments" / str(dataset_id)


def export_tmp_dir() -> Path:
  """Where the worker writes an export's zip before uploading it."""
  return filesystem_root() / "tmp" / "exports"


def is_safe_relative_path(path: str) -> bool:
  """
  Whether a path from a source stays inside the folder it's copied into.
  S3 keys can be anything, e.g. `../../etc/passwd`, so they're checked before they're used as local paths.
  """
  return "\\" not in path and all(part not in ("", ".", "..") for part in path.split("/"))
