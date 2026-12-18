"""
Reads public git repositories with the git CLI for the attachments of datasets.

A repository is cloned in a bare, shallow, blobless manner.
It holds the latest commit of the  default branch and its trees, but no file content (blobs).
The file content is downloaded on demand when it's first read.

git runs without any config or credentials from the host, only over HTTPS without following redirects.
"""

import asyncio
import ipaddress
import os
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from app.backends.base import is_internal_host, private_endpoints_allowed
from app.rclone import resolve
from app.storage import git_dir, is_safe_relative_path

FETCH_TIMEOUT = 30.0  # seconds a clone, fetch or blob download may take
READ_TIMEOUT = 15.0  # seconds a local command may take, e.g. `ls-tree`
CHUNK_SIZE = 64 * 1024  # bytes read from git at a time when downloading a blob

SYMLINK_MODE = "120000"  # git ls-tree prints this for a symbolic link, which we don't want to store
BLOB_SHA_PATTERN = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # SHA-1 or SHA-256


class GitError(Exception):
  """A repository that can't be read, with a message for the user."""

  def __init__(self, code: str, detail: str):
    super().__init__(detail)
    self.code = code
    self.detail = detail


@dataclass(frozen=True)
class TreeFile:
  """A file in a commit."""

  path: str
  blob_sha: str


def clone_url(repository_url: str) -> str:
  """
  The address to clone for a dataset's repository.
  Raises `GitError` (`invalid_repository_url`) unless it's the HTTPS address of a repository on a public host, without user name, password,
  query or fragment. The address of a page in a repository, such as a branch, folder or file (`…/tree/main/docs`), is rejected too.

  With `SOURCE_ALLOW_PRIVATE_ENDPOINTS`, `http` and `file` addresses and private hosts are allowed too, for tests and development.
  """
  example = "e.g. https://github.com/LeXPLORE-Platform/Meteostation"
  try:
    url = urlsplit(repository_url.strip())
    host, _ = url.hostname, url.port
  except ValueError:
    raise GitError("invalid_repository_url", f"repository_url is not a valid URL, {example}") from None

  private = private_endpoints_allowed()
  local = private and url.scheme == "file"

  if not local and (url.scheme not in (("https", "http") if private else ("https",)) or not host):
    raise GitError("invalid_repository_url", f"repository_url must be an HTTPS address, {example}")
  if url.username is not None or url.password is not None:
    raise GitError("invalid_repository_url", "repository_url must not contain a user name or password. Repositories are read anonymously")
  if url.query or url.fragment:
    raise GitError("invalid_repository_url", "repository_url must not have a query or fragment")

  if local:
    return urlunsplit(url)

  assert host
  if not private and is_internal_host(host):
    raise GitError("invalid_repository_url", f"repository_url: {host} is not a public address")

  segments = [segment for segment in url.path.split("/") if segment]
  if (length := repository_path_length(segments)) is not None:
    repository = urlunsplit(url._replace(path="/" + "/".join(segments[:length])))
    raise GitError(
      "invalid_repository_url",
      f"repository_url must be the address of the repository, not of a branch, folder or file in it. Did you mean {repository}?",
    )
  return urlunsplit(url)


# Possible segments of a URL path that indicate it's a page in a repository rather than the repository itself.
PAGE_SEGMENTS = {"-", "tree", "blob", "src"}


def repository_path_length(segments: list[str]) -> int | None:
  """If the path is of a page in a repository rather than of the repository, how many of its segments are the repository's path."""
  for index, segment in enumerate(segments[2:], start=2):  # a repository has at least an owner and a name
    if segment in PAGE_SEGMENTS:
      return index
  return None


async def check_resolves_publicly(url: str) -> None:
  """Raises `GitError` if the URL's host resolves to a private or internal address."""
  if private_endpoints_allowed():
    return

  host = urlsplit(url).hostname
  assert host  # checked by `clone_url`

  for address in await resolve(host):
    if not ipaddress.ip_address(address).is_global:
      raise GitError("invalid_repository_url", f"repository_url: {host} is not a public address")


def allowed_protocols() -> list[str]:
  return ["https", "http", "file"] if private_endpoints_allowed() else ["https"]


def git_command(*args: str, git_dir: Path | None = None) -> list[str]:
  """A git command line that only uses the allowed protocols, doesn't follow redirects, and never asks for credentials."""

  git = shutil.which("git")
  if git is None:
    raise RuntimeError("git is not installed")

  config = [
    "protocol.allow=never",  # disallow all protocols by default, then allow only the ones we want
    *(f"protocol.{protocol}.allow=always" for protocol in allowed_protocols()),
    "http.followRedirects=false",  # a redirect could lead to a private address
    "credential.helper=",  # don't use any credential helper, so git can't ask for credentials or pick them up from the host
    "core.hooksPath=/dev/null",  # don't run any hooks
    "gc.autoDetach=false",  # no gc left running in the background after the command
  ]
  options = [item for setting in config for item in ("-c", setting)]
  location = [] if git_dir is None else [f"--git-dir={git_dir}"]

  return [git, *options, *location, *args]


def git_env() -> dict[str, str]:
  """A minimal environment, so git can't pick up config, credentials or prompts from the host."""
  return {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/nonexistent",
    "GIT_CONFIG_NOSYSTEM": "1",  # don't read the system config
    "GIT_CONFIG_GLOBAL": "/dev/null",  # don't read the user's config
    "GIT_TERMINAL_PROMPT": "0",  # don't ask for credentials
    "LC_ALL": "C",  # ensure english messages so we can parse them
  }


# What git prints for each kind of failure
NOT_FOUND_MESSAGES = (
  "could not read Username",  # GitHub asks for credentials for a private or missing repository
  "Authentication failed",
  "not found",
  "does not appear to be a git repository",
  "returned error: 401",
  "returned error: 403",
  "returned error: 404",
)
UNREACHABLE_MESSAGES = ("Could not resolve host", "Failed to connect", "Connection refused", "Connection timed out", "SSL", "TLS")


def classify_error(stderr: str) -> GitError:
  """Turns git's error output into an error a user can act on."""
  lines = [line.strip().removeprefix("fatal: ").removeprefix("error: ") for line in stderr.splitlines() if line.strip()]
  last = lines[-1] if lines else "git failed without a message"

  if any(text in stderr for text in NOT_FOUND_MESSAGES):
    return GitError("repository_not_found", "The repository doesn't exist or isn't public. Repositories are read anonymously, so it must be public.")
  if any(text in stderr for text in UNREACHABLE_MESSAGES):
    return GitError("repository_unreachable", f"Couldn't connect to the repository: {last}")

  return GitError("repository_error", f"Couldn't read the repository: {last}")


async def _stop(process: asyncio.subprocess.Process) -> None:
  if process.returncode is None:  # timed out, or the job was cancelled
    process.kill()
    await process.wait()


async def run_git(*args: str, git_dir: Path | None = None, timeout: float = READ_TIMEOUT) -> bytes:
  """Runs git and returns its output. Raises `GitError` if it fails or takes longer than `timeout` seconds."""
  process = await asyncio.create_subprocess_exec(
    *git_command(*args, git_dir=git_dir),
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    env=git_env(),
  )

  try:
    async with asyncio.timeout(timeout):
      stdout, stderr = await process.communicate()
  except TimeoutError:
    raise GitError("repository_timeout", f"The repository couldn't be read within {timeout:g} s") from None
  finally:
    await _stop(process)

  if process.returncode != 0:
    raise classify_error(stderr.decode(errors="replace"))
  return stdout


async def _remote_url(folder: Path) -> str | None:
  """The URL the clone in `folder` was made from, or `None` if it isn't a clone."""
  try:
    return (await run_git("config", "--get", "remote.origin.url", git_dir=folder)).decode().strip()
  except GitError:
    return None


async def fetch(dataset_id: int, repository_url: str, timeout: float = FETCH_TIMEOUT) -> str:
  """
  Brings the dataset's clone to the latest commit of the repository's default branch and returns that commit.
  The repository is cloned first if there's no clone yet, or if the clone is of another URL.
  Only commits and trees are downloaded, no file content.
  Raises `GitError` if the repository can't be read.
  """
  url = clone_url(repository_url)
  await check_resolves_publicly(url)

  folder = git_dir(dataset_id)
  if folder.exists() and await _remote_url(folder) != url:
    # the clone is of another repository, so remove it and clone the new one
    shutil.rmtree(folder)

  if folder.exists():
    # clone already exists
    await run_git(
      "fetch", "--quiet", "--depth", "1", "--no-tags", "origin", "HEAD", git_dir=folder, timeout=timeout
    )  # fetch the latest commit of the default branch
    await run_git(
      "update-ref", "--no-deref", "HEAD", "FETCH_HEAD", git_dir=folder
    )  # update the clone's HEAD to point to the latest commit of the default branch
  else:
    # clone is done in a temporary folder, so it's either complete or leaves nothing behind if it fails
    partial = folder.with_name(f".{folder.name}.clone")
    shutil.rmtree(partial, ignore_errors=True)
    folder.parent.mkdir(parents=True, exist_ok=True)

    try:
      await run_git(
        "clone", "--quiet", "--bare", "--depth", "1", "--filter=blob:none", "--no-tags", "--template=", "--", url, str(partial), timeout=timeout
      )  # clone the repository without file content
      partial.rename(folder)
    finally:
      shutil.rmtree(partial, ignore_errors=True)

  return (await run_git("rev-parse", "HEAD", git_dir=folder)).decode().strip()  # the latest commit of the default branch


async def list_files(dataset_id: int) -> list[TreeFile]:
  """
  Lists the files in the clone's `HEAD`, sorted by path. Only files and no symbolic links are returned.
  Paths that can't be stored safely, e.g. with a backslash, a line break or bytes that aren't UTF-8, are left out.
  """
  output = await run_git("ls-tree", "-r", "-z", "--full-tree", "HEAD", git_dir=git_dir(dataset_id))

  files = []
  for entry in output.decode(errors="surrogateescape").split("\0"):
    if not entry:
      continue
    info, path = entry.split("\t", 1)
    mode, kind, sha = info.split(" ")
    if kind == "blob" and mode != SYMLINK_MODE and is_safe_relative_path(path) and path.isprintable():
      files.append(TreeFile(path=path, blob_sha=sha))

  return sorted(files, key=lambda file: file.path)


async def write_blob(dataset_id: int, blob_sha: str, destination: Path, max_size: int, timeout: float = FETCH_TIMEOUT) -> int:
  """
  Writes a file's content from the dataset's clone to `destination` and returns its size in bytes.
  The content is downloaded if the clone doesn't have it yet. It's written to a temporary file first, so `destination` is either replaced completely or left as it was.

  Raises `GitError` if the content is larger than `max_size` bytes.
  """
  if not BLOB_SHA_PATTERN.fullmatch(blob_sha):
    raise ValueError(f"Not a blob SHA: {blob_sha!r}")

  destination.parent.mkdir(parents=True, exist_ok=True)
  partial = destination.with_name(f".{destination.name}.partial")

  process = await asyncio.create_subprocess_exec(
    *git_command("cat-file", "blob", blob_sha, git_dir=git_dir(dataset_id)),  # download the blob content
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    env=git_env(),
  )
  assert process.stdout and process.stderr
  stderr = asyncio.create_task(process.stderr.read())
  size = 0

  try:
    # read the blob in chunks, so we can stop if it exceeds the size limit
    async with asyncio.timeout(timeout):
      with partial.open("wb") as file:
        while chunk := await process.stdout.read(CHUNK_SIZE):
          size += len(chunk)
          if size > max_size:
            raise GitError("file_too_large", f"The file is larger than the limit of {max_size} bytes")
          file.write(chunk)

      await process.wait()
      error_output = (await stderr).decode(errors="replace")

    if process.returncode != 0:
      raise classify_error(error_output)

    partial.replace(destination)
  except TimeoutError:
    raise GitError("repository_timeout", f"The file couldn't be downloaded within {timeout:g} s") from None
  finally:
    await _stop(process)
    stderr.cancel()
    with suppress(asyncio.CancelledError):
      await stderr
    partial.unlink(missing_ok=True)
  return size
