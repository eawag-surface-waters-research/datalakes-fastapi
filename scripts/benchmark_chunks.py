"""
Benchmarks chunk layouts of the Icechunk stores on real datasets.

Each built dataset's current store (`filesystem/icechunk/{id}`, branch `main`) is the source. For every chunk configuration it is
written again into `filesystem/_bench/{id}/{config}` the way the app writes it (yearly batches, then appends and a region rewrite),
and then read back through `app.reading`. Results go to CSV files in `docs/benchmarks/chunk_sizes/`, or in `$BENCH_RESULTS`.

Usage:
  uv run python -m scripts.benchmark_chunks build [--datasets 448 459] [--configs A C]
  uv run python -m scripts.benchmark_chunks read [--datasets ...] [--configs ...]
  uv run python -m scripts.benchmark_chunks write [--datasets ...] [--configs ...]   # time to write whole datasets to disk
  uv run python -m scripts.benchmark_chunks append [--datasets ...] [--configs ...]  # time of appends, after `build`
  uv run python -m scripts.benchmark_chunks clean
"""

import argparse
import itertools
import math
import os
import random
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import icechunk as ic
import numpy as np
import pandas as pd
import xarray as xr
import zarr
from icechunk.xarray import to_icechunk

from app.datastore import TIME_CHUNK_BYTES, TIME_UNITS
from app.file_reading import LATITUDE, LONGITUDE, PROFILE_DIM, PROFILE_TIME, ROW_SIZE, SAMPLE_DIM
from app.reading import read_cast_data, read_casts, read_data
from app.storage import filesystem_root

ic.set_logs_filter("error")

KiB, MiB = 1024, 1024 * 1024
BENCH_DIR = filesystem_root() / "_bench"
# results of another machine go to their own folder, e.g. BENCH_RESULTS=docs/benchmarks/chunk_sizes_aws
RESULTS_DIR = Path(os.getenv("BENCH_RESULTS", Path(__file__).resolve().parent.parent / "docs" / "benchmarks" / "chunk_sizes")).resolve()
CAST_CHUNK = TIME_CHUNK_BYTES // 8  # arrays on `profile` are read whole, so they keep one chunk size in every configuration
TIME = "time"
SEED = 42
RANDOM_WINDOWS = 20  # random placements per window size
REPEATS = 5  # repetitions of a fixed query (latest window, full record)
APPENDS = 10  # appends of one day each after the build
WRITE_REPEATS = 3  # writes of a whole dataset per layout
APPEND_POSITIONS = 20  # random positions in the last year at which appends are timed
APPEND_POSITIONS_PROFILE = 10


@dataclass(frozen=True)
class Config:
  name: str
  label: str
  chunk_bytes: int | None = None  # uncompressed bytes per chunk (per inner chunk when sharded)
  span_days: float | None = None  # alternatively: the same time span per chunk for every array
  shard_bytes: int | None = None


CONFIGS = [
  Config("A", "16 KiB", chunk_bytes=16 * KiB),
  Config("B", "64 KiB", chunk_bytes=64 * KiB),
  Config("C", "256 KiB (current)", chunk_bytes=256 * KiB),
  Config("D", "512 KiB", chunk_bytes=512 * KiB),
  Config("E", "1 MiB", chunk_bytes=MiB),
  Config("F", "4 MiB", chunk_bytes=4 * MiB),
  Config("G", "30 days per chunk", span_days=30),
  Config("H", "16 KiB in 1 MiB shards", chunk_bytes=16 * KiB, shard_bytes=MiB),
]

TIME_SERIES = {  # dataset -> variable sets (name -> whether it has the depth dimension); `None` means all variables
  448: {"1-D var": {"surfacetemp": False}, "2-D temp": {"temp": True}, "all": None},
  459: {"1 var": {"airtc": False}, "var + flag": {"airtc": False, "airtc_qual": False}, "all": None},
  886: {"1 var": {"ws_10m": False}, "all": None},
}
PROFILES = {667: {"1 var": ["time", "depth", "temp"], "all": None}}
DEPTH = {448: "depth"}
WINDOWS = {"1 day": 1, "1 week": 7, "1 month": 30, "1 year": 365, "full": None}


# --- chunk layouts ---


def array_encoding(config: Config, row_bytes: int, rows_per_day: float, extra: list[int]) -> dict:
  """Chunks (and shards) along the first dimension, with whole other dimensions."""
  if config.span_days is not None:
    rows = max(1, round(config.span_days * rows_per_day))
  else:
    assert config.chunk_bytes is not None
    rows = max(1, config.chunk_bytes // row_bytes)
  encoding: dict = {"chunks": (rows, *extra)}
  if config.shard_bytes is not None:
    encoding["shards"] = (rows * max(1, config.shard_bytes // (rows * row_bytes)), *extra)
  return encoding


def series_encoding(ds: xr.Dataset, config: Config, rows_per_day: float) -> dict:
  encoding: dict = {TIME: {"units": TIME_UNITS, "dtype": "int64", "chunks": (TIME_CHUNK_BYTES // 8,)}}
  for name, var in ds.data_vars.items():
    extra = [ds.sizes[dim] for dim in var.dims[1:]]
    encoding[name] = array_encoding(config, 8 * math.prod(extra), rows_per_day, extra)
  return encoding


def sample_encoding(samples: xr.Dataset, config: Config, rows_per_day: float) -> dict:
  encoding: dict = {name: array_encoding(config, 8, rows_per_day, []) for name in samples.data_vars}
  encoding[TIME] |= {"units": TIME_UNITS, "dtype": "int64"}
  return encoding


def cast_encoding(casts: xr.Dataset) -> dict:
  encoding: dict = {name: {"chunks": (CAST_CHUNK,)} for name in casts.data_vars}
  encoding[PROFILE_TIME] |= {"units": TIME_UNITS, "dtype": "int64"}
  return encoding


# --- helpers ---


def source(dataset_id: int) -> xr.Dataset:
  repo = ic.Repository.open(ic.local_filesystem_storage(str(filesystem_root() / "icechunk" / str(dataset_id))))
  ds = xr.open_zarr(repo.readonly_session(branch="main").store, consolidated=False, chunks=None)
  for var in ds.variables.values():
    var.encoding = {}
  return ds


def bench_path(dataset_id: int, config: Config) -> Path:
  return BENCH_DIR / str(dataset_id) / config.name


def new_repo(path: Path) -> ic.Repository:
  shutil.rmtree(path, ignore_errors=True)
  path.parent.mkdir(parents=True, exist_ok=True)
  return ic.Repository.create(ic.local_filesystem_storage(str(path)))


def open_store(path: Path):
  return ic.Repository.open(ic.local_filesystem_storage(str(path))).readonly_session(branch="main").store


def disk_usage(path: Path) -> tuple[int, int]:
  """Bytes of all files of the repository, and the number of chunk files."""
  size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
  chunks = sum(1 for f in (path / "chunks").rglob("*") if f.is_file()) if (path / "chunks").exists() else 0
  return size, chunks


def year_slices(times: np.ndarray, start: int, stop: int) -> list[slice]:
  years = times[start:stop].astype("datetime64[Y]")
  bounds = [start, *(start + np.flatnonzero(years[1:] != years[:-1]) + 1).tolist(), stop]
  return [slice(a, b) for a, b in itertools.pairwise(bounds)]


def as_datetime(value: np.datetime64) -> datetime:
  return pd.Timestamp(value).to_pydatetime().replace(tzinfo=UTC)


def timed(fn, *args) -> float:
  t0 = time.perf_counter()
  fn(*args)
  return time.perf_counter() - t0


def save(rows: list[dict], name: str, keys: list[str]) -> None:
  """Writes the rows to `name`, replacing the earlier rows of the same datasets and configs."""
  RESULTS_DIR.mkdir(parents=True, exist_ok=True)
  path = RESULTS_DIR / name
  new = pd.DataFrame(rows)
  if path.exists() and len(new):
    old = pd.read_csv(path)
    replaced = old.set_index(keys).index.isin(new.set_index(keys).index.unique())
    new = pd.concat([old[~replaced], new], ignore_index=True)
  new.to_csv(path, index=False)
  print(f"  -> {path} ({len(new)} rows)")


# --- writes ---


def build_series(dataset_id: int, configs: list[Config]) -> list[dict]:
  src = source(dataset_id).load()
  times = src[TIME].values
  rows_per_day = round(86400 / (np.median(np.diff(times)).astype("timedelta64[s]").astype(float)))
  base_end = len(times) - APPENDS * rows_per_day
  middle = times[0] + (times[-1] - times[0]) // 2
  region = slice(int(np.searchsorted(times, middle)), int(np.searchsorted(times, middle + np.timedelta64(30, "D"))))
  depth = DEPTH.get(dataset_id)
  results = []

  for config in configs:
    path = bench_path(dataset_id, config)
    repo = new_repo(path)
    encoding = series_encoding(src, config, rows_per_day)

    t0 = time.perf_counter()
    session = repo.writable_session("main")
    zarr.open_group(session.store, mode="w")
    for i, part in enumerate(year_slices(times, 0, base_end)):
      if i == 0:
        to_icechunk(src.isel({TIME: part}), session, mode="w", encoding=encoding)
      else:
        to_icechunk(src.isel({TIME: part}), session, append_dim=TIME, mode="a-")
    session.commit("build")
    seconds = time.perf_counter() - t0
    repo.garbage_collect(datetime.now(UTC))  # the chunks that later yearly batches replaced aren't part of the store
    size, chunks = disk_usage(path)
    results.append(
      {"dataset": dataset_id, "config": config.name, "kind": "build", "step": 0, "seconds": seconds, "bytes_added": size, "chunk_files": chunks}
    )

    for i in range(APPENDS):
      part = src.isel({TIME: slice(base_end + i * rows_per_day, base_end + (i + 1) * rows_per_day)})
      before = disk_usage(path)
      t0 = time.perf_counter()
      session = repo.writable_session("main")
      to_icechunk(part, session, append_dim=TIME, mode="a-")
      session.commit(f"append {i}")
      seconds = time.perf_counter() - t0
      after = disk_usage(path)
      results.append(
        {
          "dataset": dataset_id,
          "config": config.name,
          "kind": "append",
          "step": i,
          "seconds": seconds,
          "bytes_added": after[0] - before[0],
          "chunk_files": after[1] - before[1],
        }
      )

    part = src.isel({TIME: region})
    part = part.drop_vars([depth]) if depth else part
    before = disk_usage(path)
    t0 = time.perf_counter()
    session = repo.writable_session("main")
    to_icechunk(part, session, region={TIME: region}, mode="r+")
    session.commit("rewrite a month")
    seconds = time.perf_counter() - t0
    after = disk_usage(path)
    results.append(
      {
        "dataset": dataset_id,
        "config": config.name,
        "kind": "rewrite",
        "step": 0,
        "seconds": seconds,
        "bytes_added": after[0] - before[0],
        "chunk_files": after[1] - before[1],
      }
    )
    print(f"  {dataset_id} {config.name}: build {results[-APPENDS - 2]['seconds']:.1f}s, {size / MiB:.1f} MiB, {chunks} chunk files")
  return results


def build_profiles(dataset_id: int, configs: list[Config]) -> list[dict]:
  src = source(dataset_id)
  samples_src = src[[name for name, var in src.data_vars.items() if var.dims == (SAMPLE_DIM,)]]
  casts_src = src[[name for name, var in src.data_vars.items() if var.dims == (PROFILE_DIM,)]].load()
  cast_times = casts_src[PROFILE_TIME].values
  offsets = np.concatenate([[0], np.cumsum(casts_src[ROW_SIZE].values)])
  span_days = (cast_times[-1] - cast_times[0]) / np.timedelta64(1, "D")
  rows_per_day = offsets[-1] / span_days
  casts_per_day = max(1, round(len(cast_times) / span_days))
  base_end = len(cast_times) - APPENDS * casts_per_day
  middle = cast_times[0] + (cast_times[-1] - cast_times[0]) // 2
  region = slice(int(np.searchsorted(cast_times, middle)), int(np.searchsorted(cast_times, middle + np.timedelta64(30, "D"))))

  def part(casts: slice) -> tuple[xr.Dataset, xr.Dataset]:
    samples = samples_src.isel({SAMPLE_DIM: slice(int(offsets[casts.start]), int(offsets[casts.stop]))}).load()
    return casts_src.isel({PROFILE_DIM: casts}), samples

  results = []
  for config in configs:
    path = bench_path(dataset_id, config)
    repo = new_repo(path)

    t0 = time.perf_counter()
    session = repo.writable_session("main")
    zarr.open_group(session.store, mode="w")
    for i, year in enumerate(year_slices(cast_times, 0, base_end)):
      casts, samples = part(year)
      if i == 0:
        to_icechunk(samples, session, mode="w", encoding=sample_encoding(samples, config, rows_per_day))
        to_icechunk(casts, session, mode="a", encoding=cast_encoding(casts))
      else:
        to_icechunk(samples, session, append_dim=SAMPLE_DIM, mode="a")
        to_icechunk(casts, session, append_dim=PROFILE_DIM, mode="a")
    session.commit("build")
    seconds = time.perf_counter() - t0
    repo.garbage_collect(datetime.now(UTC))  # the chunks that later yearly batches replaced aren't part of the store
    size, chunks = disk_usage(path)
    results.append(
      {"dataset": dataset_id, "config": config.name, "kind": "build", "step": 0, "seconds": seconds, "bytes_added": size, "chunk_files": chunks}
    )

    for i in range(APPENDS):
      casts, samples = part(slice(base_end + i * casts_per_day, base_end + (i + 1) * casts_per_day))
      before = disk_usage(path)
      t0 = time.perf_counter()
      session = repo.writable_session("main")
      to_icechunk(samples, session, append_dim=SAMPLE_DIM, mode="a")
      to_icechunk(casts, session, append_dim=PROFILE_DIM, mode="a")
      session.commit(f"append {i}")
      seconds = time.perf_counter() - t0
      after = disk_usage(path)
      results.append(
        {
          "dataset": dataset_id,
          "config": config.name,
          "kind": "append",
          "step": i,
          "seconds": seconds,
          "bytes_added": after[0] - before[0],
          "chunk_files": after[1] - before[1],
        }
      )

    casts, samples = part(region)
    before = disk_usage(path)
    t0 = time.perf_counter()
    session = repo.writable_session("main")
    to_icechunk(samples, session, region={SAMPLE_DIM: slice(int(offsets[region.start]), int(offsets[region.stop]))}, mode="r+")
    to_icechunk(casts[[LATITUDE, LONGITUDE]], session, region={PROFILE_DIM: region}, mode="r+")
    session.commit("rewrite a month")
    seconds = time.perf_counter() - t0
    after = disk_usage(path)
    results.append(
      {
        "dataset": dataset_id,
        "config": config.name,
        "kind": "rewrite",
        "step": 0,
        "seconds": seconds,
        "bytes_added": after[0] - before[0],
        "chunk_files": after[1] - before[1],
      }
    )
    print(f"  {dataset_id} {config.name}: build {results[-APPENDS - 2]['seconds']:.1f}s, {size / MiB:.1f} MiB, {chunks} chunk files")
  return results


# --- reads ---


def read_series(dataset_id: int, configs: list[Config]) -> tuple[list[dict], list[dict], list[dict]]:
  rng = random.Random(SEED + dataset_id)
  paths = {config.name: bench_path(dataset_id, config) for config in configs}
  with xr.open_zarr(open_store(paths[configs[0].name]), consolidated=False, chunks=None) as ds:
    times = ds[TIME].values
    all_vars = {str(name): var.ndim == 2 for name, var in ds.data_vars.items()}
  depth = DEPTH.get(dataset_id)
  first, last = times[0], times[-1]

  queries = []  # (window, placement, rep, start, end)
  for window, days in WINDOWS.items():
    if days is None:
      queries += [(window, "full", rep, None, None) for rep in range(REPEATS)]
      continue
    length = np.timedelta64(days, "D")
    queries += [(window, "latest", rep, as_datetime(last - length), None) for rep in range(REPEATS)]
    span = (last - length - first) / np.timedelta64(1, "s")
    for rep in range(RANDOM_WINDOWS):
      start = first + np.timedelta64(int(rng.random() * span), "s")
      queries.append((window, "random", rep, as_datetime(start), as_datetime(start + length)))

  for path in paths.values():  # warm up
    read_data(open_store(path), TIME, all_vars, None, None, depth)

  reads = []
  for varset, names in TIME_SERIES[dataset_id].items():
    names = names or all_vars
    for window, placement, rep, start, end in queries:
      order = list(configs)
      rng.shuffle(order)
      for config in order:
        t0 = time.perf_counter()
        data = read_data(open_store(paths[config.name]), TIME, names, start, end, depth)
        seconds = time.perf_counter() - t0
        reads.append(
          {
            "dataset": dataset_id,
            "config": config.name,
            "varset": varset,
            "window": window,
            "placement": placement,
            "rep": rep,
            "seconds": seconds,
            "time_steps": len(data.times),
          }
        )
    print(f"  {dataset_id} {varset}: {len(queries)} queries x {len(configs)} configs")

  opens = []
  for rep in range(REPEATS * 2):
    for config in configs:

      def open_only(path: Path) -> None:
        with xr.open_zarr(open_store(path), consolidated=False, chunks=None) as ds:
          _ = ds[TIME].values
          if depth:
            _ = ds[depth].values

      opens.append({"dataset": dataset_id, "config": config.name, "rep": rep, "seconds": timed(open_only, paths[config.name])})

  # 4 parallel readers, like the API's read pool, on random one-month windows of the heaviest variable set
  heaviest = list(TIME_SERIES[dataset_id])[-2 if dataset_id == 448 else -1]
  names = TIME_SERIES[dataset_id][heaviest] or all_vars
  months = [(start, end) for window, placement, _, start, end in queries if window == "1 month" and placement == "random"]
  concurrency = []
  for config in configs:
    for rep in range(3):
      t0 = time.perf_counter()
      with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda w, p=paths[config.name]: read_data(open_store(p), TIME, names, w[0], w[1], depth), months * 2))
      seconds = time.perf_counter() - t0
      concurrency.append(
        {"dataset": dataset_id, "config": config.name, "varset": heaviest, "rep": rep, "requests": len(months) * 2, "seconds": seconds}
      )
  return reads, opens, concurrency


def read_profiles(dataset_id: int, configs: list[Config]) -> list[dict]:
  rng = random.Random(SEED + dataset_id)
  paths = {config.name: bench_path(dataset_id, config) for config in configs}
  with xr.open_zarr(open_store(paths[configs[0].name]), consolidated=False, chunks=None) as ds:
    cast_times = ds[PROFILE_TIME].values
    all_vars = [str(name) for name, var in ds.data_vars.items() if var.dims == (SAMPLE_DIM,)]

  for path in paths.values():  # warm up
    read_casts(open_store(path))

  queries = [("cast list", "all", None, rep) for rep in range(REPEATS * 2)]
  for varset, names in PROFILES[dataset_id].items():
    queries += [("one cast", varset, None, rep) for rep in range(REPEATS * 2)]
    for rep in range(RANDOM_WINDOWS):
      queries.append(("one cast", varset, {"nearest": as_datetime(cast_times[rng.randrange(len(cast_times))])}, rep))

  results = []
  for query, varset, selection, rep in queries:
    order = list(configs)
    rng.shuffle(order)
    for config in order:
      store_path = paths[config.name]
      t0 = time.perf_counter()
      if query == "cast list":
        read_casts(open_store(store_path))
      else:
        names = PROFILES[dataset_id][varset] or all_vars
        read_cast_data(open_store(store_path), names, selection)
      seconds = time.perf_counter() - t0
      results.append(
        {
          "dataset": dataset_id,
          "config": config.name,
          "query": query,
          "varset": varset,
          "placement": "latest" if query == "one cast" and selection is None else ("random" if selection else "-"),
          "rep": rep,
          "seconds": seconds,
        }
      )
  print(f"  {dataset_id}: {len(queries)} queries x {len(configs)} configs")
  return results


# --- writing whole datasets ---


def series_steps(dataset_id: int) -> tuple[list[list[tuple[xr.Dataset, dict]]], int]:
  """The `to_icechunk` calls that write the whole dataset, a year at a time, with its data in memory. And its uncompressed size."""
  src = source(dataset_id).load()
  times = src[TIME].values
  rows_per_day = round(86400 / (np.median(np.diff(times)).astype("timedelta64[s]").astype(float)))

  def steps(config: Config) -> list[list[tuple[xr.Dataset, dict]]]:
    encoding = series_encoding(src, config, rows_per_day)
    return [
      [(src.isel({TIME: part}), {"mode": "w", "encoding": encoding} if i == 0 else {"append_dim": TIME, "mode": "a-"})]
      for i, part in enumerate(year_slices(times, 0, len(times)))
    ]

  return steps, src.nbytes


def profile_steps(dataset_id: int):
  """As `series_steps`, for a profile dataset: each year its samples, then its casts."""
  src = source(dataset_id).load()
  samples_src = src[[name for name, var in src.data_vars.items() if var.dims == (SAMPLE_DIM,)]]
  casts_src = src[[name for name, var in src.data_vars.items() if var.dims == (PROFILE_DIM,)]]
  cast_times = casts_src[PROFILE_TIME].values
  offsets = np.concatenate([[0], np.cumsum(casts_src[ROW_SIZE].values)])
  rows_per_day = offsets[-1] / ((cast_times[-1] - cast_times[0]) / np.timedelta64(1, "D"))

  def steps(config: Config) -> list[list[tuple[xr.Dataset, dict]]]:
    result = []
    for i, year in enumerate(year_slices(cast_times, 0, len(cast_times))):
      casts = casts_src.isel({PROFILE_DIM: year})
      samples = samples_src.isel({SAMPLE_DIM: slice(int(offsets[year.start]), int(offsets[year.stop]))})
      if i == 0:
        result.append(
          [
            (samples, {"mode": "w", "encoding": sample_encoding(samples, config, rows_per_day)}),
            (casts, {"mode": "a", "encoding": cast_encoding(casts)}),
          ]
        )
      else:
        result.append([(samples, {"append_dim": SAMPLE_DIM, "mode": "a"}), (casts, {"append_dim": PROFILE_DIM, "mode": "a"})])
    return result

  return steps, src.nbytes


def write_times(dataset_id: int, configs: list[Config]) -> list[dict]:
  """
  Times writing the whole dataset into a new repository on disk, `WRITE_REPEATS` times per layout in random order:
  the chunks (`to_icechunk`, a year at a time), the commit, and flushing the files to disk (`os.sync`). The data is in memory beforehand.
  """
  steps_of, raw_bytes = profile_steps(dataset_id) if dataset_id in PROFILES else series_steps(dataset_id)
  path = BENCH_DIR / "write" / str(dataset_id)
  rng = random.Random(SEED + dataset_id)
  runs = [(config, rep) for config in configs for rep in range(WRITE_REPEATS)]
  rng.shuffle(runs)

  results = []
  for config, rep in runs:
    steps = steps_of(config)
    shutil.rmtree(path, ignore_errors=True)
    os.sync()  # nothing of an earlier run is still being written
    repo = new_repo(path)

    t0 = time.perf_counter()
    session = repo.writable_session("main")
    zarr.open_group(session.store, mode="w")
    for step in steps:
      for ds, kwargs in step:
        to_icechunk(ds, session, **kwargs)
    t1 = time.perf_counter()
    session.commit("build")
    t2 = time.perf_counter()
    os.sync()
    t3 = time.perf_counter()

    size, chunks = disk_usage(path)
    results.append(
      {
        "dataset": dataset_id,
        "config": config.name,
        "rep": rep,
        "chunks_s": t1 - t0,
        "commit_s": t2 - t1,
        "sync_s": t3 - t2,
        "total_s": t3 - t0,
        "raw_bytes": raw_bytes,
        "bytes_written": size,  # including the chunks that later yearly batches replaced
        "chunk_files": chunks,
      }
    )
    print(f"  {dataset_id} {config.name} #{rep}: {t3 - t0:.1f}s (chunks {t1 - t0:.1f}, commit {t2 - t1:.2f}, sync {t3 - t2:.2f})")

  shutil.rmtree(path, ignore_errors=True)
  return results


# --- appends ---


def cut(session, lengths: dict[str, int]) -> None:
  """
  Cuts every array on a dimension of `lengths` to that length, as a store that has only ever been appended to up to there.
  A shrinking `resize` (as the app's `_truncate` does) keeps the old values in the rest of the last chunk, so the next append would
  rewrite a full chunk. So the rest of the last chunk (or shard) is first set to the fill value, as it is after an append.
  """
  group = zarr.open_group(session.store, mode="r+")
  for _, array in group.arrays():
    dims = array.metadata.dimension_names
    length = lengths.get(dims[0]) if dims else None
    if length is None or array.shape[0] == length:
      continue
    step = (array.shards or array.chunks)[0]
    end = min(array.shape[0], -(-length // step) * step)  # the end of the chunk (or shard) the new last row is in
    if end > length:
      array[length:end] = np.full((end - length, *array.shape[1:]), array.fill_value, dtype=array.dtype)
    array.resize((length, *array.shape[1:]))


def append_times(dataset_id: int, configs: list[Config]) -> list[dict]:
  """
  Times appends at random positions in the last year, as an append's cost depends on how full the last chunk of each array is.
  At each position, a branch of the layout's repository is cut there (see `cut`), and then two appends are
  committed and flushed to disk: 1 hour then 1 day of data (a profile dataset: 1 cast then 1 day of casts).
  """
  rng = random.Random(SEED + dataset_id)
  profile = dataset_id in PROFILES
  src = source(dataset_id)
  hour, day = np.timedelta64(1, "h"), np.timedelta64(1, "D")

  if profile:
    samples_src = src[[name for name, var in src.data_vars.items() if var.dims == (SAMPLE_DIM,)]]
    casts_src = src[[name for name, var in src.data_vars.items() if var.dims == (PROFILE_DIM,)]].load()
    times = casts_src[PROFILE_TIME].values
    offsets = np.concatenate([[0], np.cumsum(casts_src[ROW_SIZE].values)])

    def cast_calls(casts: slice) -> list[tuple[xr.Dataset, dict]]:
      samples = samples_src.isel({SAMPLE_DIM: slice(int(offsets[casts.start]), int(offsets[casts.stop]))}).load()
      return [(samples, {"append_dim": SAMPLE_DIM, "mode": "a"}), (casts_src.isel({PROFILE_DIM: casts}), {"append_dim": PROFILE_DIM, "mode": "a"})]

    def appends(i: int) -> list[tuple[str, list[tuple[xr.Dataset, dict]]]]:
      end = max(i + 2, int(np.searchsorted(times, times[i + 1] + day)))  # at least one cast
      return [("1 cast", cast_calls(slice(i, i + 1))), ("1 day", cast_calls(slice(i + 1, end)))]

  else:
    src = src.load()
    times = src[TIME].values

    def appends(i: int) -> list[tuple[str, list[tuple[xr.Dataset, dict]]]]:
      h = int(np.searchsorted(times, times[i] + hour))
      d = int(np.searchsorted(times, times[h] + day))
      return [
        (label, [(src.isel({TIME: part}), {"append_dim": TIME, "mode": "a-"})]) for label, part in [("1 hour", slice(i, h)), ("1 day", slice(h, d))]
      ]

  count = APPEND_POSITIONS_PROFILE if profile else APPEND_POSITIONS
  latest = times[-1] - 2 * day  # room for the appends after the cut
  positions = sorted(
    min(len(times) - 3, int(np.searchsorted(times, latest - np.timedelta64(int(rng.random() * 363 * 86400), "s")))) for _ in range(count)
  )

  results = []
  for k, i in enumerate(positions):
    calls = appends(i)
    order = list(configs)
    rng.shuffle(order)
    for config in order:
      path = bench_path(dataset_id, config)
      repo = ic.Repository.open(ic.local_filesystem_storage(str(path)))
      branch = f"append-{k}"
      if branch in repo.list_branches():
        repo.delete_branch(branch)
      repo.create_branch(branch, repo.lookup_branch("main"))
      session = repo.writable_session(branch)
      cut(session, {PROFILE_DIM: i, SAMPLE_DIM: int(offsets[i])} if profile else {TIME: i})
      session.commit("cut")
      os.sync()

      for label, writes in calls:
        before = disk_usage(path)
        t0 = time.perf_counter()
        session = repo.writable_session(branch)
        for ds, kwargs in writes:
          to_icechunk(ds, session, **kwargs)
        t1 = time.perf_counter()
        session.commit(label)
        t2 = time.perf_counter()
        os.sync()
        t3 = time.perf_counter()
        after = disk_usage(path)
        results.append(
          {
            "dataset": dataset_id,
            "config": config.name,
            "append": label,
            "position": k,
            "chunks_s": t1 - t0,
            "commit_s": t2 - t1,
            "sync_s": t3 - t2,
            "total_s": t3 - t0,
            "bytes_added": after[0] - before[0],
            "files_added": after[1] - before[1],
          }
        )
      repo.delete_branch(branch)
    print(f"  {dataset_id} position {k + 1}/{len(positions)}", flush=True)
  return results


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("phase", choices=["build", "read", "write", "append", "clean"])
  parser.add_argument("--datasets", type=int, nargs="*", default=[*TIME_SERIES, *PROFILES])
  parser.add_argument("--configs", nargs="*", default=[config.name for config in CONFIGS])
  args = parser.parse_args()
  configs = [config for config in CONFIGS if config.name in args.configs]
  keys = ["dataset", "config"]

  if args.phase == "clean":
    shutil.rmtree(BENCH_DIR, ignore_errors=True)
    return

  if args.phase in ("write", "append"):
    measure, name = (write_times, "write_times.csv") if args.phase == "write" else (append_times, "append_times.csv")
    rows = []
    for dataset_id in args.datasets:
      print(f"{args.phase} {dataset_id}", flush=True)
      rows += measure(dataset_id, configs)
    save(rows, name, keys)
    return

  writes, reads, opens, concurrency, casts = [], [], [], [], []
  for dataset_id in args.datasets:
    print(f"{args.phase} {dataset_id}")
    if args.phase == "build":
      writes += build_profiles(dataset_id, configs) if dataset_id in PROFILES else build_series(dataset_id, configs)
    elif dataset_id in PROFILES:
      casts += read_profiles(dataset_id, configs)
    else:
      r, o, c = read_series(dataset_id, configs)
      reads, opens, concurrency = reads + r, opens + o, concurrency + c

  if args.phase == "build":
    save(writes, "writes.csv", keys)
  else:
    for rows, name in [(reads, "reads.csv"), (opens, "opens.csv"), (concurrency, "concurrency.csv"), (casts, "casts.csv")]:
      if rows:
        save(rows, name, keys)


if __name__ == "__main__":
  main()
