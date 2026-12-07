"""
The export bucket actions through rclone: upload a zip, create a presigned link to it, list and delete zips.

The credentials reach rclone through its environment (`RCLONE_CONFIG_EXPORTS_*`).
"""

import asyncio
import json
import shutil
import tempfile
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

from app.export_settings import ExportBucket
from app.rclone import rclone_env

REMOTE = "exports"  # name of the rclone remote, configured by `bucket_env`


class ExportBucketError(Exception):
  """An rclone command on the export bucket failed."""


def bucket_env(bucket: ExportBucket) -> dict[str, str]:
  """rclone's environment: a remote named `REMOTE` for the bucket."""
  prefix = f"RCLONE_CONFIG_{REMOTE.upper()}_"
  env = {
    **rclone_env(),
    f"{prefix}TYPE": "s3",
    f"{prefix}PROVIDER": "Other" if bucket.endpoint else "AWS",
    f"{prefix}ENV_AUTH": "false",
    f"{prefix}ACCESS_KEY_ID": bucket.access_key_id,
    f"{prefix}SECRET_ACCESS_KEY": bucket.secret_access_key,
    f"{prefix}NO_CHECK_BUCKET": "true",  # the bucket exists. Don't try to create it, which the credentials may not allow
  }
  if bucket.endpoint:
    env[f"{prefix}ENDPOINT"] = bucket.endpoint
  if bucket.region:
    env[f"{prefix}REGION"] = bucket.region
  return env


def object_path(bucket: ExportBucket, key: str) -> str:
  return f"{REMOTE}:{bucket.bucket}/{key}"


def command(name: str, *arguments: str) -> list[str]:
  rclone = shutil.which("rclone")
  if rclone is None:
    raise RuntimeError("rclone is not installed")

  return [rclone, name, "--config", "", *arguments]


async def run(bucket: ExportBucket, action: str, name: str, *arguments: str) -> str:
  """Runs an rclone command on the bucket and returns its output."""
  process = await asyncio.create_subprocess_exec(
    *command(name, *arguments),
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    env=bucket_env(bucket),
  )
  try:
    stdout, stderr = await process.communicate()
  finally:
    if process.returncode is None:  # the job was cancelled
      process.kill()
      await process.wait()

  if process.returncode != 0:
    lines = [line.strip() for line in stderr.decode(errors="replace").splitlines() if line.strip()]
    message = lines[-1] if lines else "rclone failed without a message"
    raise ExportBucketError(f"Couldn't {action}: {message.replace(bucket.secret_access_key, '***')}")

  return stdout.decode().strip()


async def upload(bucket: ExportBucket, path: Path, key: str) -> None:
  """Uploads a local file to `key` in the bucket, replacing any object there."""
  await run(bucket, "upload the export", "copyto", str(path), object_path(bucket, key))


async def presign(bucket: ExportBucket, key: str, ttl: timedelta) -> str:
  """A link that downloads the object without credentials, valid for `ttl`."""
  return await run(bucket, "create the download link", "link", f"--expire={int(ttl.total_seconds())}s", object_path(bucket, key))


async def list_objects(bucket: ExportBucket) -> dict[str, datetime]:
  """Every object under the prefix, by key, with the time it was uploaded."""
  folder = f"{bucket.prefix}/" if bucket.prefix else ""
  output = await run(
    bucket,
    "list the exports",
    "lsjson",
    "--recursive",
    "--files-only",
    "--no-mimetype",
    "--use-server-modtime",  # when the object was uploaded, not the zip file's time
    f"{REMOTE}:{bucket.bucket}/{folder}",
  )
  return {folder + item["Path"]: datetime.fromisoformat(item["ModTime"]) for item in json.loads(output or "[]")}


async def delete(bucket: ExportBucket, keys: Iterable[str]) -> None:
  """Deletes the objects with these keys. Keys without an object are skipped."""
  keys = list(keys)
  if not keys:
    return

  with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as keys_file:
    keys_file.write("".join(f"{key}\n" for key in keys))
    keys_file.flush()
    # `--no-traverse`: only look at the listed keys, without listing the bucket
    await run(bucket, "delete the exports", "delete", "--files-from-raw", keys_file.name, "--no-traverse", f"{REMOTE}:{bucket.bucket}")
