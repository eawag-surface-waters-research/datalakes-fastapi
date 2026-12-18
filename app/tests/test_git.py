"""
Reading git repositories, against local repositories in `tmp_path`, read through `file://` addresses (allowed with private endpoints).
"""

import subprocess
from pathlib import Path

import pytest

from app import git
from app.git import GitError, TreeFile, classify_error, clone_url, fetch, git_env, list_files, write_blob
from app.storage import git_dir

DATASET_ID = 7


class Repo:
  """A local repository that serves partial clones like GitHub does."""

  def __init__(self, path: Path, branch: str = "main"):
    self.path = path
    self.url = path.as_uri()
    self._git("init", "--quiet", "--initial-branch", branch, str(path), cwd=path.parent)
    for setting in ["user.name=Test", "user.email=test@example.org", "uploadpack.allowFilter=true", "uploadpack.allowAnySHA1InWant=true"]:
      self._git("config", *setting.split("=", 1))

  def _git(self, *args: str, cwd: Path | None = None) -> str:
    env = {**git_env(), "GIT_CONFIG_GLOBAL": "/dev/null"}
    return subprocess.run(["git", *args], cwd=cwd or self.path, check=True, capture_output=True, text=True, env=env).stdout.strip()

  def commit(self, files: dict[str, str | bytes | None]) -> str:
    """Writes the files (`None` deletes one), commits, and returns the commit."""
    for name, content in files.items():
      path = self.path / name
      if content is None:
        self._git("rm", "--quiet", name)
        continue
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_bytes(content.encode() if isinstance(content, str) else content)
      self._git("add", name)
    self._git("commit", "--quiet", "--allow-empty", "-m", "change")
    return self.head()

  def head(self) -> str:
    return self._git("rev-parse", "HEAD")

  def blob(self, path: str) -> str:
    return self._git("rev-parse", f"HEAD:{path}")

  def rename_branch(self, name: str) -> None:
    self._git("branch", "-m", name)


@pytest.fixture
def filesystem(monkeypatch, tmp_path) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path / "filesystem"))
  monkeypatch.setenv("SOURCE_ALLOW_PRIVATE_ENDPOINTS", "true")
  return tmp_path / "filesystem"


@pytest.fixture
def repo(filesystem, tmp_path) -> Repo:
  repo = Repo(tmp_path / "repo")
  repo.commit({"README.md": "hello\n", "notes/events.csv": "time,event\n2024-06-01,storm\n"})
  return repo


def is_local(blob_sha: str) -> bool:
  """Whether the clone has the blob, without downloading it."""
  command = git.git_command("--no-lazy-fetch", "cat-file", "-e", blob_sha, git_dir=git_dir(DATASET_ID))
  return subprocess.run(command, check=False, capture_output=True, env=git_env()).returncode == 0


# clone_url


@pytest.mark.parametrize(
  ("given", "expected"),
  [
    ("https://github.com/LeXPLORE-Platform/Meteostation", "https://github.com/LeXPLORE-Platform/Meteostation"),
    ("https://github.com/LeXPLORE-Platform/Meteostation/", "https://github.com/LeXPLORE-Platform/Meteostation/"),
    ("https://github.com/LeXPLORE-Platform/Meteostation.git", "https://github.com/LeXPLORE-Platform/Meteostation.git"),
    ("https://gitlab.com/group/subgroup/repo", "https://gitlab.com/group/subgroup/repo"),
    ("https://gitlab.eawag.ch/surf/lexplore/meteostation", "https://gitlab.eawag.ch/surf/lexplore/meteostation"),
    ("https://git.sr.ht/~user/repo", "https://git.sr.ht/~user/repo"),
    (" https://github.com/a/b ", "https://github.com/a/b"),
  ],
)
def test_clone_url(given, expected):
  assert clone_url(given) == expected


@pytest.mark.parametrize(
  ("url", "message"),
  [
    ("http://github.com/a/b", "must be an HTTPS address"),
    ("ssh://git@github.com/a/b", "must be an HTTPS address"),
    ("git@github.com:a/b.git", "must be an HTTPS address"),
    ("file:///etc", "must be an HTTPS address"),
    ("https://user:secret@github.com/a/b", "must not contain a user name or password"),
    ("https://github.com/a/b?ref=main", "must not have a query or fragment"),
    ("https://github.com/a/b#readme", "must not have a query or fragment"),
    ("https://localhost/a/b", "localhost is not a public address"),
    ("https://10.0.0.1/a/b", "10.0.0.1 is not a public address"),
    ("https://gitlab.internal/a/b", "gitlab.internal is not a public address"),
    ("https://github.com:x/a/b", "not a valid URL"),
  ],
)
def test_clone_url_rejects(url, message):
  with pytest.raises(GitError) as error:
    clone_url(url)
  assert error.value.code == "invalid_repository_url"
  assert message in error.value.detail


@pytest.mark.parametrize(
  ("url", "repository"),
  [
    ("https://github.com/org/repo/tree/main", "https://github.com/org/repo"),
    ("https://github.com/org/repo/tree/main/docs", "https://github.com/org/repo"),
    ("https://github.com/org/repo/blob/main/README.md", "https://github.com/org/repo"),
    ("https://gitlab.com/group/repo/-/tree/main", "https://gitlab.com/group/repo"),
    ("https://gitlab.com/group/subgroup/repo/-/blob/main/notes/events.csv", "https://gitlab.com/group/subgroup/repo"),
    ("https://gitlab.eawag.ch/surf/lexplore/meteostation/-/tree/dev/docs", "https://gitlab.eawag.ch/surf/lexplore/meteostation"),
    ("https://codeberg.org/org/repo/src/branch/main/docs", "https://codeberg.org/org/repo"),
    ("https://gitea.example.org/org/repo/src/branch/main", "https://gitea.example.org/org/repo"),
    ("https://bitbucket.org/workspace/repo/src/main/docs/", "https://bitbucket.org/workspace/repo"),
    ("https://git.sr.ht/~user/repo/tree/main/item/docs", "https://git.sr.ht/~user/repo"),
  ],
)
def test_clone_url_rejects_pages_in_a_repository(url, repository):
  """A branch, folder or file is not a repository: the address isn't changed, but the error names the repository's address."""
  with pytest.raises(GitError) as error:
    clone_url(url)
  assert error.value.code == "invalid_repository_url"
  assert error.value.detail == (
    f"repository_url must be the address of the repository, not of a branch, folder or file in it. Did you mean {repository}?"
  )


def test_clone_url_allows_local_addresses_with_private_endpoints(monkeypatch):
  monkeypatch.setenv("SOURCE_ALLOW_PRIVATE_ENDPOINTS", "true")
  assert clone_url("file:///srv/repo") == "file:///srv/repo"
  assert clone_url("http://localhost:3000/a/b") == "http://localhost:3000/a/b"


async def test_fetch_rejects_a_host_that_resolves_to_a_private_address(monkeypatch):
  async def resolve(host):
    return ["192.168.1.10"]

  monkeypatch.setattr(git, "resolve", resolve)
  with pytest.raises(GitError) as error:
    await fetch(DATASET_ID, "https://git.example.org/a/b")
  assert error.value.detail == "repository_url: git.example.org is not a public address"


# git's environment and errors


def test_git_env_leaves_out_credentials(monkeypatch):
  monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/askpass")
  monkeypatch.setenv("GITHUB_TOKEN", "ghp_example")
  assert set(git_env()) == {"PATH", "HOME", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT", "LC_ALL"}


def test_git_command_only_allows_https():
  command = git.git_command("fetch")
  assert "protocol.allow=never" in command
  assert [setting for setting in command if setting.startswith("protocol.") and setting.endswith("=always")] == ["protocol.https.allow=always"]
  assert "http.followRedirects=false" in command


@pytest.mark.parametrize(
  ("stderr", "code"),
  [
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "repository_not_found"),
    ("fatal: repository 'https://github.com/a/b/tree/main/' not found", "repository_not_found"),
    ("fatal: unable to access 'https://no-such-host.invalid/x/': Could not resolve host: no-such-host.invalid", "repository_unreachable"),
    ("fatal: transport 'ssh' not allowed", "repository_error"),
  ],
)
def test_classify_error(stderr, code):
  assert classify_error(stderr).code == code


def test_classify_error_names_the_cause():
  error = classify_error("fatal: unable to access 'https://x.org/a/': Could not resolve host: x.org")
  assert error.detail == "Couldn't connect to the repository: unable to access 'https://x.org/a/': Could not resolve host: x.org"


# fetch and list_files


async def test_fetch_clones_without_file_content(repo):
  assert await fetch(DATASET_ID, repo.url) == repo.head()
  assert await list_files(DATASET_ID) == [
    TreeFile(path="README.md", blob_sha=repo.blob("README.md")),
    TreeFile(path="notes/events.csv", blob_sha=repo.blob("notes/events.csv")),
  ]
  assert not is_local(repo.blob("README.md"))
  assert not (git_dir(DATASET_ID).parent / f".{DATASET_ID}.clone").exists()


async def test_fetch_gets_new_commits(repo):
  await fetch(DATASET_ID, repo.url)
  commit = repo.commit({"README.md": "changed\n", "notes/events.csv": None, "scripts/process.py": "print('hi')\n"})

  assert await fetch(DATASET_ID, repo.url) == commit
  assert [(file.path, file.blob_sha) for file in await list_files(DATASET_ID)] == [
    ("README.md", repo.blob("README.md")),
    ("scripts/process.py", repo.blob("scripts/process.py")),
  ]


async def test_fetch_follows_the_default_branch(repo):
  await fetch(DATASET_ID, repo.url)
  repo.rename_branch("trunk")
  commit = repo.commit({"README.md": "on trunk\n"})

  assert await fetch(DATASET_ID, repo.url) == commit


async def test_fetch_clones_again_when_the_url_changes(repo, tmp_path):
  await fetch(DATASET_ID, repo.url)
  other = Repo(tmp_path / "other")
  other.commit({"other.txt": "other\n"})

  assert await fetch(DATASET_ID, other.url) == other.head()
  assert [file.path for file in await list_files(DATASET_ID)] == ["other.txt"]


async def test_fetch_replaces_a_broken_clone(repo):
  git_dir(DATASET_ID).mkdir(parents=True)
  (git_dir(DATASET_ID) / "junk").write_text("not a repository")

  assert await fetch(DATASET_ID, repo.url) == repo.head()


async def test_fetch_of_a_missing_repository(filesystem, tmp_path):
  with pytest.raises(GitError) as error:
    await fetch(DATASET_ID, (tmp_path / "missing").as_uri())
  assert error.value.code == "repository_not_found"
  assert not git_dir(DATASET_ID).exists()


async def test_list_files_skips_symlinks_submodules_and_unsafe_paths(repo):
  (repo.path / "link").symlink_to("README.md")
  repo._git("add", "link")
  repo._git("update-index", "--add", "--cacheinfo", f"160000,{repo.head()},submodule")
  repo.commit({"back\\slash.txt": "x", "line\nbreak.txt": "x"})

  await fetch(DATASET_ID, repo.url)
  assert [file.path for file in await list_files(DATASET_ID)] == ["README.md", "notes/events.csv"]


# write_blob


async def test_write_blob_downloads_only_that_file(repo, tmp_path):
  await fetch(DATASET_ID, repo.url)
  destination = tmp_path / "out" / "notes" / "events.csv"

  size = await write_blob(DATASET_ID, repo.blob("notes/events.csv"), destination, max_size=1000)

  assert destination.read_text() == "time,event\n2024-06-01,storm\n"
  assert size == destination.stat().st_size
  assert not is_local(repo.blob("README.md"))
  assert [path.name for path in destination.parent.iterdir()] == ["events.csv"]  # no temporary file left


async def test_write_blob_replaces_the_old_content(repo, tmp_path):
  destination = tmp_path / "README.md"
  destination.write_text("old\n")
  repo.commit({"README.md": "new\n"})
  await fetch(DATASET_ID, repo.url)

  await write_blob(DATASET_ID, repo.blob("README.md"), destination, max_size=1000)
  assert destination.read_text() == "new\n"


async def test_write_blob_too_large_keeps_the_old_content(repo, tmp_path):
  repo.commit({"big.bin": b"x" * 200_000})
  await fetch(DATASET_ID, repo.url)
  destination = tmp_path / "big.bin"
  destination.write_text("old\n")

  with pytest.raises(GitError) as error:
    await write_blob(DATASET_ID, repo.blob("big.bin"), destination, max_size=100_000)

  assert error.value.code == "file_too_large"
  assert error.value.detail == "The file is larger than the limit of 100000 bytes"
  assert destination.read_text() == "old\n"
  assert [path.name for path in tmp_path.iterdir() if path.name.startswith(".big")] == []


async def test_write_blob_rejects_what_isnt_a_blob_sha(repo, tmp_path):
  await fetch(DATASET_ID, repo.url)
  with pytest.raises(ValueError):
    await write_blob(DATASET_ID, "--output=/etc/passwd", tmp_path / "x", max_size=1000)
