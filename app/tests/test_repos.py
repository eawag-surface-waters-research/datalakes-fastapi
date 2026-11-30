import time
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
import zarr

from app import repos
from app.repos import BRANCH, clean_up, open_or_create_repo

DATASET_ID = 1


@pytest.fixture
def filesystem(tmp_path, monkeypatch) -> Path:
  monkeypatch.setenv("FILESYSTEM", str(tmp_path))
  return tmp_path


@pytest.fixture
def repo(filesystem):
  return open_or_create_repo(DATASET_ID)


def commit(repo, value: float) -> str:
  """A snapshot that replaces the array's one chunk, so the chunk of the snapshot before becomes garbage once that one expires."""
  session = repo.writable_session(BRANCH)
  array = zarr.create_array(session.store, name="values", shape=(1000,), chunks=(1000,), dtype="float64", overwrite=True)
  values = np.random.default_rng(int(value)).random(1000)  # random, so the compressed chunk is too large to be inlined in the manifest
  values[0] = value
  array[:] = values  # written once: a chunk written twice in a session leaves the first write behind as garbage too
  snapshot = session.commit(f"value {value}")
  time.sleep(0.2)
  return snapshot


def written_at(repo, snapshot_id: str):
  return repo.lookup_snapshot(snapshot_id).written_at


def history(repo) -> list[str]:
  return [snapshot.id for snapshot in repo.ancestry(branch=BRANCH)][:-1]  # without the empty first snapshot


def read(repo, snapshot_id: str) -> float:
  return float(zarr.open_array(repo.readonly_session(snapshot_id=snapshot_id).store, path="values", mode="r")[0])


def test_nothing_is_cleaned_before_its_time(repo):
  for value in range(3):
    commit(repo, value)
  assert clean_up(repo) is None  # the snapshots are seconds old


def test_snapshots_are_expired_once_their_successor_is_older_than_keep(repo, monkeypatch):
  commit(repo, 1)  # `first`
  second, third = commit(repo, 2), commit(repo, 3)

  # `second` was written more than KEEP ago, `third` not: `second` is K, so only `first` is expired
  now = written_at(repo, third) + timedelta(seconds=0.05)
  monkeypatch.setattr(repos, "KEEP", now - written_at(repo, second) - timedelta(seconds=0.05))
  cleanup = clean_up(repo, now)

  assert cleanup is not None
  assert cleanup.snapshots_expired == 1
  assert cleanup.summary.chunks_deleted == 1  # the chunk only `first` used
  assert history(repo) == [third, second]
  assert (read(repo, second), read(repo, third)) == (2.0, 3.0)


def test_nothing_is_expired_when_only_k_is_old_enough(repo, monkeypatch):
  first, second = commit(repo, 1), commit(repo, 2)

  # `first` is K: it stays, as it was current until `second` was written a moment ago
  now = written_at(repo, second) + timedelta(seconds=0.05)
  monkeypatch.setattr(repos, "KEEP", now - written_at(repo, first) - timedelta(seconds=0.05))
  assert clean_up(repo, now) is None
  assert history(repo) == [second, first]
