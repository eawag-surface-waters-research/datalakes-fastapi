"""
Settings of the export bucket from environment variables.

Only the worker writes to the bucket, so only the worker needs `EXPORT_S3_*`. The API needs only `EXPORT_TTL`.
"""

import os
from dataclasses import dataclass, field
from datetime import timedelta

DEFAULT_EXPORT_TTL = timedelta(hours=2)
DEFAULT_EXPORT_PREFIX = "exports"


class ExportSettingsError(RuntimeError):
  """The export bucket isn't configured, or its configuration is invalid."""


def export_ttl() -> timedelta:
  """How long an export is kept after it's ready: `EXPORT_TTL` in seconds, 2 hours by default."""
  value = os.getenv("EXPORT_TTL", "").strip()
  if not value:
    return DEFAULT_EXPORT_TTL

  try:
    seconds = int(value)
  except ValueError:
    raise ExportSettingsError(f"EXPORT_TTL must be a whole number of seconds, not {value!r}") from None
  if seconds <= 0:
    raise ExportSettingsError(f"EXPORT_TTL must be positive, not {seconds}")

  return timedelta(seconds=seconds)


@dataclass(frozen=True)
class ExportBucket:
  """The S3 bucket that holds the exports."""

  bucket: str
  prefix: str
  access_key_id: str = field(repr=False)
  secret_access_key: str = field(repr=False)
  endpoint: str | None = None  # AWS when not set
  region: str | None = None

  def key(self, export_id: str) -> str:
    """The object key of an export's zip."""
    return f"{self.prefix}/{export_id}.zip" if self.prefix else f"{export_id}.zip"


def export_bucket() -> ExportBucket:
  """The export bucket, from `EXPORT_S3_*` environment variables"""

  def get(name: str) -> str | None:
    return os.getenv(name, "").strip() or None

  required = ["EXPORT_S3_BUCKET", "EXPORT_S3_ACCESS_KEY_ID", "EXPORT_S3_SECRET_ACCESS_KEY"]
  missing = [name for name in required if get(name) is None]
  if missing:
    raise ExportSettingsError(f"The export bucket isn't configured: set {', '.join(missing)}")

  prefix = os.getenv("EXPORT_S3_PREFIX", DEFAULT_EXPORT_PREFIX).strip().strip("/")
  return ExportBucket(
    bucket=get("EXPORT_S3_BUCKET"),  # type: ignore[arg-type]
    prefix=prefix,
    access_key_id=get("EXPORT_S3_ACCESS_KEY_ID"),  # type: ignore[arg-type]
    secret_access_key=get("EXPORT_S3_SECRET_ACCESS_KEY"),  # type: ignore[arg-type]
    endpoint=get("EXPORT_S3_ENDPOINT"),
    region=get("EXPORT_S3_REGION"),
  )
