# Chunk sizes of the Icechunk stores

Benchmark from 2026-12-02. It checks the chunk layout described in [Storage layout](../../SPEC.md#storage-layout) (M23) against seven alternatives on four real datasets.

## Result

**Both 256 KiB (current) and 512 KiB per chunk along time are good choices, with the whole depth axis in each chunk and no sharding. 256 KiB is the most balanced. 512 KiB reads the full record about 20% faster, but writes almost twice as much per append.**

|                                          | 16–64 KiB                            | **256 KiB (current)** | 512 KiB                  | 1–4 MiB                               |
| ---------------------------------------- | ------------------------------------ | --------------------- | ------------------------ | ------------------------------------- |
| Reads of a day to a month                | fast                                 | **fast**              | fast (up to 6 ms slower) | slower with many variables (up to 2×) |
| Reads of the full record                 | 1.4–8× slower                        | **baseline**          | 5–30% faster             | up to 2.4× faster                     |
| Bytes written per hourly append (median) | 0.3–0.8 MiB (2.2 on 667 with 16 KiB) | **0.6–1.0 MiB**       | 0.6–1.4 MiB              | 0.7–12 MiB                            |
| Time per hourly append                   | 60–235 ms                            | **67–212 ms**         | 82–202 ms                | 74–436 ms                             |
| Writing a whole dataset                  | up to 10× slower                     | **0.5–9.6 s**         | 0.6–5.7 s                | 0.6–4.8 s                             |

- **Short reads cost about the same for every layout up to 512 KiB.** About 35–60 ms of each request is opening the store, whatever the layout.
- **Long reads need big chunks.** Moving from 256 to 512 KiB makes full-record reads 5–30% faster. Larger chunks gain more on long reads but slow down short reads of many variables.
- **Every append rewrites the last chunk of every array, so its cost doesn't depend on how much is appended.** An hourly append writes as much as a daily one. Most datasets sync hourly, so this cost is paid 24 times a day.
- **Sharding doesn't pay off.** It reads like the small inner chunks it contains, and appends write up to 3.6× more than with 256 KiB.

## Setup

| Dataset | Type                                 | Size                                                                      |
| ------- | ------------------------------------ | ------------------------------------------------------------------------- |
| 448     | timeSeriesProfile, temperature chain | 340k time steps × 61 depths (2019–2026); `temp` (2-D) and 6 1-D variables |
| 459     | timeSeries, meteo station            | 377k time steps, 19 variables (10 with `_qual` flags)                     |
| 886     | timeSeries, heat flux                | 311k time steps, 7 variables                                              |
| 667     | profile, Idronaut casts              | 15,756 casts, 11.5M samples, 32 variables                                 |

| Layout | Chunk per array (uncompressed) | Rows per chunk on 448 `temp` / 1-D arrays |
| ------ | ------------------------------ | ----------------------------------------- |
| A      | 16 KiB                         | 33 / 2,048                                |
| B      | 64 KiB                         | 134 / 8,192                               |
| **C**  | **256 KiB (current)**          | **537 / 32,768**                          |
| D      | 512 KiB                        | 1,074 / 65,536                            |
| E      | 1 MiB                          | 2,148 / 131,072                           |
| F      | 4 MiB                          | 8,594 / 524,288 (the whole record)        |
| G      | 30 days for every array        | 4,320 / 4,320                             |
| H      | 16 KiB chunks in 1 MiB shards  | 33 in 2,112 / 2,048 in 131,072            |

The `time` array has 1 MiB chunks in every layout. The arrays on `profile` (one value per cast) also keep one chunk size in every layout; the layouts change the sample (`obs`) chunks.

**How each store was written and read:**
- **Source:** each dataset's existing store was written again into one repository per layout, in yearly batches as the sync does. This measures storage only, without reading NetCDF files.
- **Reads:** through `app.reading` (`read_data`, `read_casts`, `read_cast_data`), with a fresh `Repository` for each read, as each API request opens one.
- **Writes:** every write was followed by a commit and `os.sync()`, which flushes the files to disk.
- **Repetitions:** the layouts were measured in random order. Values are medians; p90 is within 1.7× of the median everywhere.

## Reads

![Median read time by window, per layout](chunk_sizes/reads.png)

There are 20 random windows of each length, and 5 reads of the full record. The appendix has the numbers for every panel.

- **A day to a month:** A, B, C, D and G are within about 10 ms of each other. E and F are slower when reading many variables, because they decompress a whole 1 or 4 MiB chunk per variable even for one day. Reading all 7 variables of 886 for one day takes 49 ms with C, 67 ms with E and 101 ms with F.
- **A year or the full record:** the time scales with the number of chunks. Full `temp` of 448 takes:

| Layout | A     | B     | **C**      | D      | E      | F      | G      | H     |
| ------ | ----- | ----- | ---------- | ------ | ------ | ------ | ------ | ----- |
| Time   | 6.2 s | 2.5 s | **0.94 s** | 0.65 s | 0.50 s | 0.39 s | 0.42 s | 2.4 s |

- **G (30 days per chunk)** works for 2-D `temp`, where its chunks are about 2 MiB. For 1-D variables its chunks are only 34 KiB, so a full-record read of all 19 variables of 459 takes 775 ms, against 215 ms with C.
- **The fixed cost per request** of about 35–60 ms comes from:

| Part                    | Time                 |
| ----------------------- | -------------------- |
| Array metadata          | about 1 ms per array |
| Decompressing `time`    | about 13 ms          |
| `xr.open_zarr` overhead | about 20 ms          |

  None of this depends on the chunk size.

## Appends

![One hourly append per layout and dataset](chunk_sizes/appends.png)

An append's cost depends on how full the last chunk of each array is. So appends were timed at 20 random positions in the last year of each time series, and 10 for 667. At each position, a branch was cut there, leaving the store as if it had only ever been appended to up to that point. Then two appends were committed and flushed: 1 hour and then 1 day of data. For 667 they were 1 cast and then 1 day of casts.

| Dataset      | A    | B    | **C**    | D    | E    | F     | G    | H    |
| ------------ | ---- | ---- | -------- | ---- | ---- | ----- | ---- | ---- |
| 448          | 0.69 | 0.60 | **0.64** | 1.40 | 2.09 | 9.33  | 0.60 | 2.28 |
| 459          | 0.76 | 0.67 | **0.99** | 1.13 | 2.43 | 7.00  | 0.71 | 2.69 |
| 886          | 0.27 | 0.41 | **0.60** | 1.44 | 1.45 | 12.39 | 0.31 | 1.50 |
| 667 (1 cast) | 2.24 | 0.75 | **0.62** | 0.55 | 0.66 | 6.23  | 2.17 | 0.83 |

MiB written to disk per hourly append, median.

- **An hourly append writes as much as a daily one** (within 0.25 MiB): the last chunk is rewritten either way. At the p90 position, an hourly append with C writes 0.9–1.3 MiB, and with D 1.4–2.1 MiB.
- **Time per hourly append:**
  - C: 67–125 ms on the time series, 212 ms on 667.
  - D: 82–129 ms, 202 ms on 667.
  - F: 160–278 ms, 436 ms on 667.

  The commit takes at most 10 ms (59 ms on 667 with A) and the flush at most 18 ms. The rest is reading, compressing and writing the last chunks.
- **On 667, 16 KiB chunks write more per append (2.2 MiB):** the manifest that lists their 78k chunks is rewritten at every commit.
- **On 667, the large layouts' append numbers depend on chance.** The last year of 667 has fewer samples than one chunk of E, F or G, so every test position falls into the same last chunk. Its fill level, and so the bytes per append, depends on where that layout's chunk boundaries happen to fall. That's why G writes 2.2 MiB per append there, while E, with chunks of about the same size, writes 0.66 MiB.
- **After a cut, an append is more expensive.** When a changed file makes the sync rewrite everything from that file's start, `_truncate` shrinks the arrays first. The cut chunk keeps its old values beyond the new end, so the next append rewrites a full chunk: 0.9–1.7 MiB with C and 2.4–3.0 MiB with E.
- **Rewriting one month in place** on the time series writes 0.7–1.4 MiB with C, 1.3–2.7 MiB with D, 2.5–5.5 MiB with E and 7–13 MiB with F. On 667 it writes 5.6–11 MiB with every layout.

## How balanced each layout is

![Each layout's cost relative to the best layout, per criterion](chunk_sizes/scorecard.png)

Each cell is the layout's time or bytes divided by the best layout's, per dataset, then averaged over the datasets (geometric mean). Reads use all variables of 448, 459 and 886. Appends use the same three datasets, because 667's depend on chance. Writing uses all four. Lower is better.

- **C is never more than 1.7× the best** (on full-record reads). It's the only layout within 2× on every criterion.
- **D trades append cost for long reads.** It reads the full record 20% faster than C, but an hourly append writes almost twice as much (2.8× the best, against 1.5×). Its append time is only a little higher (1.3× against 1.1×).
- **Every other layout is at least 3.4× the best on some criterion.** The small chunks (A, B, H) are slow on long reads and when writing a whole dataset. The large ones (E, F) write the most per append. G is slow on full-record reads of the datasets with only 1-D variables (459, 886).

## Writing a whole dataset

A whole dataset is written when it's first built, or when its variables or its depth axis change. Each dataset was written from memory into a new repository, 3 times per layout.

![Time to write a whole dataset, per layout](chunk_sizes/write_times.png)

| Dataset | Uncompressed | A    | B    | **C**   | D   | E   | F   | G   | H    |
| ------- | ------------ | ---- | ---- | ------- | --- | --- | --- | --- | ---- |
| 448     | 177 MiB      | 7.4  | 2.3  | **1.2** | 1.2 | 1.0 | 1.1 | 0.8 | 3.8  |
| 459     | 55 MiB       | 3.0  | 1.3  | **0.9** | 1.1 | 0.9 | 1.4 | 1.6 | 2.2  |
| 886     | 19 MiB       | 1.0  | 0.5  | **0.5** | 0.6 | 0.6 | 0.9 | 0.6 | 0.9  |
| 667     | 2,639 MiB    | 90.9 | 27.1 | **9.6** | 5.7 | 4.8 | 4.1 | 4.5 | 46.7 |

Median seconds, from the first `to_icechunk` to the end of `os.sync()`.

- **Compressing and writing the chunks takes almost all the time.** The commit takes at most 0.12 s, and flushing to disk at most 0.2 s.
- **The time grows with the number of chunks.** 16 KiB chunks (A) write 18–29 MiB/s of uncompressed data. 256 KiB chunks write 39–275 MiB/s; the profile dataset is the fastest because its arrays are the longest.
- **Large chunks can be slow on short arrays.** With F, a 1-D array of 459 or 886 fits in one chunk that spans the whole record, so every yearly batch rewrites it.

**Storage** (after garbage collection):

| Dataset |             | A      | B      | **C**     | D     | E     | F     | G     | H     |
| ------- | ----------- | ------ | ------ | --------- | ----- | ----- | ----- | ----- | ----- |
| 448     | MiB         | 80.7   | 78.1   | **76.6**  | 76.5  | 76.2  | 75.9  | 76.2  | 80.7  |
|         | chunk files | 10,583 | 2,673  | **683**   | 349   | 177   | 49    | 498   | 179   |
| 667     | MiB         | 300.9  | 250.3  | **231.0** | 222.3 | 218.4 | 214.5 | 217.5 | 302.0 |
|         | chunk files | 78,412 | 19,764 | **4,992** | 2,526 | 1,288 | 352   | 1,047 | 2,243 |

On the time series, the layouts differ by at most 5 MiB. Only the profile dataset pays for small chunks: about 30% more space and 16× more files than C.

## Profiles

![Reading casts of dataset 667](chunk_sizes/profiles.png)

One cast has about 730 samples, so it fits in one chunk in every layout. B, C, D and H read one cast with all 32 variables in 126–146 ms; F takes 261 ms, because it decompresses much more than the cast. The cast list (47–69 ms) depends only on the arrays on `profile`, which keep one chunk size in every layout.

## Beyond chunk size

- **Opening the store dominates short reads.** The 35–60 ms per request is more than any layout saves. A snapshot never changes, so the opened dataset and its `time` axis could be cached per `snapshot_id`. That would cut short reads by more than any chunk size.
- **Parallel reads hardly help.** With 4 parallel readers (the size of `READ_POOL`), one-month reads of all 19 variables of 459 reached 12–17 requests per second. One reader manages about 12. Most of the read time holds Python's GIL (global interpreter lock), so the threads take turns.

## AWS compared with the laptop

The whole benchmark was run a second time on the kind of machine the app will run on: an EC2 t3.medium (2 vCPU, 4 GiB, CPU credits *Unlimited*) in eu-north-1, with a 500 GiB gp3 volume and 4 GiB of swap. The steps are in the [runbook](aws_runbook.md); the results, plots and logs are in [chunk_sizes_aws/](chunk_sizes_aws/).

**The conclusion holds.** On AWS, C is again the most balanced layout: at most 1.5× the best on any criterion (1.7× on the laptop). D follows at 2.8×, and every other layout is at 3.2× or more.

|                                            | Laptop (WSL2)            | AWS t3.medium            |
| ------------------------------------------ | ------------------------ | ------------------------ |
| Whole run                                  | about 80 min             | 48 min                   |
| Opening a store                            | 36–59 ms                 | 37–53 ms                 |
| One day of all variables, C                | 49–59 ms                 | 58 ms                    |
| Full `temp` of 448, C / D                  | 939 / 653 ms             | 793 / 578 ms             |
| Full record of all variables of 459, C / D | 215 / 165 ms             | 253 / 191 ms             |
| Hourly append, C                           | 67–125 ms, 212 ms on 667 | 73–139 ms, 253 ms on 667 |
| Writing 667 as a whole, C / D / E          | 9.6 / 5.7 / 4.8 s        | 14.2 / 11.3 / 9.4 s      |
| Writing 448 as a whole, C                  | 1.2 s                    | 2.1 s                    |

- **Reads take about the same time.** They range from 20% faster to 30% slower than on the laptop, and the order of the layouts doesn't change.
- **Appends are up to 35% slower.** They write exactly the same bytes. The large layouts lose the most, for example F on 448 takes 201 instead of 160 ms.
- **Writing a whole dataset is up to 2.6× slower, most of all with large chunks.** On 448 and 667, layouts D–G take about twice as long, A and B about 1.3–1.5× as long. Compressing the chunks takes almost all of the time, so this is most likely the slower CPU. Memory pressure isn't the main cause: 448 is small and slows down as much as 667.
- **Memory is tight when writing 667 as a whole.** Its data takes 3.1 GB. That left about 330 MiB free, shrank the file cache from 2.7 GB to 0.4 GB and caused two short bursts of swapping, at 1–3 MB/s for one 30-second sample each. With the API and the database on the same instance, a full rebuild of 667 on a t3.medium could run out of memory.
- **The CPU wasn't throttled.** CPU time taken away by the hypervisor (`st`) averaged 0.8% and peaked at 5%.
- **Reads came mostly from the cache here as well.** During the read phase, the instance read 0.9 MB/s from the volume on average, with 2.4 GB of file cache.

## Limits

- **Warm cache:** the OS page cache was warm (it can't be dropped without root), so the reads measure decompression and decoding, not disk I/O. Cold reads would favour fewer, larger chunks slightly more.
- **Platform:** a laptop (WSL2 on a local ext4 disk) and one EC2 instance, both on local block storage. Object storage such as S3 has a much higher cost per request and would shift the balance towards larger chunks. `os.sync()` flushes to WSL2's virtual disk, and Windows may still cache those writes.
- **Variation between runs:** absolute times varied between runs by up to about 50%; opening 448's store, for example, took 40 ms in one run and 58 ms in the next. Within a run the layouts were interleaved, so the comparison between them holds.
- **Only the storage step was timed:** reading and combining the NetCDF files costs the same for every layout.

## Reproduce

```sh
uv run python -m scripts.benchmark_chunks build    # about 7 min, ~4 GB in filesystem/_bench
uv run python -m scripts.benchmark_chunks read     # about 35 min
uv run python -m scripts.benchmark_chunks write    # about 15 min, holds 667 in memory (~3 GB)
uv run python -m scripts.benchmark_chunks append   # about 25 min, needs the stores from `build`
uv run --with matplotlib python -m scripts.plot_chunk_benchmark
uv run python -m scripts.benchmark_chunks clean
```

The raw results are in [chunk_sizes/](chunk_sizes/): `reads.csv`, `opens.csv`, `concurrency.csv`, `casts.csv`, `writes.csv` (storage and the month rewrite), `write_times.csv` and `append_times.csv`.

## Appendix: read times

Median ms over 20 random windows (5 reads for the full record).

**448, one 1-D variable**

| Window  | A   | B   | **C**  | D   | E   | F   | G   | H   |
| ------- | --- | --- | ------ | --- | --- | --- | --- | --- |
| 1 day   | 41  | 41  | **42** | 44  | 44  | 52  | 40  | 44  |
| 1 week  | 44  | 43  | **42** | 45  | 47  | 53  | 43  | 45  |
| 1 month | 44  | 41  | **41** | 42  | 47  | 53  | 43  | 46  |
| 1 year  | 54  | 44  | **43** | 43  | 44  | 48  | 48  | 51  |
| full    | 139 | 73  | **53** | 50  | 49  | 51  | 98  | 92  |

**448, 2-D `temp` (61 depths)**

| Window  | A    | B    | **C**   | D   | E   | F   | G   | H    |
| ------- | ---- | ---- | ------- | --- | --- | --- | --- | ---- |
| 1 day   | 44   | 41   | **40**  | 40  | 42  | 48  | 45  | 43   |
| 1 week  | 56   | 45   | **43**  | 41  | 45  | 47  | 43  | 51   |
| 1 month | 108  | 63   | **47**  | 45  | 45  | 52  | 47  | 76   |
| 1 year  | 976  | 381  | **159** | 119 | 108 | 94  | 98  | 405  |
| full    | 6195 | 2464 | **939** | 653 | 500 | 390 | 423 | 2389 |

**448, all 7 variables**

| Window  | A    | B    | **C**    | D   | E   | F   | G   | H    |
| ------- | ---- | ---- | -------- | --- | --- | --- | --- | ---- |
| 1 day   | 56   | 56   | **59**   | 63  | 72  | 108 | 59  | 61   |
| 1 week  | 69   | 60   | **60**   | 62  | 70  | 105 | 57  | 69   |
| 1 month | 126  | 75   | **65**   | 66  | 74  | 105 | 63  | 93   |
| 1 year  | 1049 | 411  | **179**  | 147 | 143 | 162 | 154 | 438  |
| full    | 7778 | 2709 | **1021** | 789 | 534 | 466 | 851 | 2797 |

**459, one variable**

| Window  | A   | B   | **C**  | D   | E   | F   | G   | H   |
| ------- | --- | --- | ------ | --- | --- | --- | --- | --- |
| 1 day   | 60  | 49  | **54** | 54  | 53  | 62  | 55  | 55  |
| 1 week  | 48  | 47  | **48** | 48  | 49  | 52  | 47  | 51  |
| 1 month | 51  | 49  | **50** | 49  | 50  | 54  | 49  | 53  |
| 1 year  | 59  | 52  | **49** | 48  | 48  | 52  | 54  | 57  |
| full    | 133 | 80  | **57** | 54  | 53  | 52  | 96  | 96  |

**459, one variable and its flag**

| Window  | A   | B   | **C**  | D   | E   | F   | G   | H   |
| ------- | --- | --- | ------ | --- | --- | --- | --- | --- |
| 1 day   | 47  | 47  | **47** | 47  | 49  | 53  | 47  | 51  |
| 1 week  | 47  | 47  | **47** | 47  | 49  | 52  | 47  | 51  |
| 1 month | 49  | 48  | **48** | 48  | 49  | 52  | 48  | 53  |
| 1 year  | 67  | 55  | **50** | 49  | 49  | 53  | 59  | 64  |
| full    | 206 | 99  | **65** | 59  | 58  | 59  | 134 | 139 |

**459, all 19 variables**

| Window  | A    | B   | **C**   | D   | E   | F   | G   | H   |
| ------- | ---- | --- | ------- | --- | --- | --- | --- | --- |
| 1 day   | 69   | 72  | **75**  | 78  | 86  | 116 | 70  | 88  |
| 1 week  | 77   | 71  | **75**  | 78  | 85  | 116 | 71  | 93  |
| 1 month | 92   | 80  | **80**  | 80  | 90  | 122 | 84  | 107 |
| 1 year  | 259  | 134 | **99**  | 97  | 90  | 124 | 175 | 207 |
| full    | 1446 | 487 | **215** | 165 | 138 | 134 | 775 | 806 |

**886, one variable**

| Window  | A   | B   | **C**  | D   | E   | F   | G   | H   |
| ------- | --- | --- | ------ | --- | --- | --- | --- | --- |
| 1 day   | 34  | 34  | **36** | 36  | 39  | 45  | 35  | 36  |
| 1 week  | 35  | 35  | **35** | 36  | 38  | 44  | 34  | 36  |
| 1 month | 36  | 35  | **36** | 36  | 38  | 44  | 35  | 37  |
| 1 year  | 47  | 39  | **38** | 37  | 41  | 44  | 42  | 43  |
| full    | 138 | 72  | **52** | 48  | 51  | 46  | 86  | 80  |

**886, all 7 variables**

| Window  | A   | B   | **C**   | D   | E   | F   | G   | H   |
| ------- | --- | --- | ------- | --- | --- | --- | --- | --- |
| 1 day   | 43  | 45  | **49**  | 55  | 67  | 101 | 44  | 50  |
| 1 week  | 48  | 45  | **50**  | 55  | 67  | 101 | 44  | 52  |
| 1 month | 54  | 46  | **51**  | 55  | 68  | 103 | 50  | 56  |
| 1 year  | 161 | 97  | **74**  | 82  | 94  | 122 | 112 | 114 |
| full    | 773 | 327 | **176** | 148 | 133 | 131 | 475 | 409 |
