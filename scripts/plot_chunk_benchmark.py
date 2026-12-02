"""
Plots the results of `scripts/benchmark_chunks.py` into `docs/benchmarks/chunk_sizes/`.

matplotlib isn't a project dependency:
  uv run --with matplotlib python -m scripts.plot_chunk_benchmark
"""

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.colors import LinearSegmentedColormap, LogNorm
from matplotlib.ticker import FuncFormatter, NullFormatter

from scripts.benchmark_chunks import CONFIGS, RESULTS_DIR

INK, INK_2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
SLOTS = ["#257de0", "#f47230", "#00b894"]  # categorical slots 1-3
DATASET_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600"]  # slots 1-4, for the datasets where the layouts are on the x axis
MIB = 1024 * 1024
# one categorical hue and one marker per layout, so the lines stay apart even where they cross. C, the current layout, takes slot 1
STYLE = {
  "A": ("#f47230", "s"),
  "B": ("#00b894", "^"),
  "C": ("#257de0", "o"),
  "D": ("#ec4647", "*"),
  "E": ("#f2a600", "v"),
  "F": ("#ee7fac", "D"),
  "G": ("#008a17", "P"),
  "H": ("#6a4ce2", "X"),
}
LABEL = {config.name: f"{config.name}: {config.label}" for config in CONFIGS}
TICK = {
  "A": "A\n16 KiB",
  "B": "B\n64 KiB",
  "C": "C\n256 KiB\n(current)",
  "D": "D\n512 KiB",
  "E": "E\n1 MiB",
  "F": "F\n4 MiB",
  "G": "G\n30 days",
  "H": "H\n16 KiB in\n1 MiB shards",
}
WINDOWS = ["1 day", "1 week", "1 month", "1 year", "full"]

plt.rcParams.update(
  {
    "font.family": "sans-serif",
    "font.size": 9,
    "text.color": INK,
    "axes.labelcolor": INK_2,
    "axes.edgecolor": AXIS,
    "axes.linewidth": 0.8,
    "axes.grid": True,
    "axes.axisbelow": True,
    "grid.color": GRID,
    "grid.linewidth": 0.6,
    "xtick.color": INK_2,
    "ytick.color": INK_2,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "legend.frameon": False,
    "savefig.dpi": 150,
    "savefig.bbox": "tight",
  }
)


def plain_log(axis, ticks: list[float]) -> None:
  """Log axis with plain numbers at `ticks` instead of powers of ten."""
  axis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}"))
  axis.set_minor_formatter(NullFormatter())
  axis.set_ticks(ticks)


def save(fig, name: str) -> None:
  fig.savefig(RESULTS_DIR / name)
  plt.close(fig)
  print(RESULTS_DIR / name)


def reads() -> None:
  df = pd.read_csv(RESULTS_DIR / "reads.csv")
  df = df[df.placement != "latest"]  # random windows and the full record
  medians = df.groupby(["dataset", "varset", "window", "config"]).seconds.median().mul(1000)
  panels = [
    (448, "1-D var", "448 · one 1-D variable"),
    (448, "2-D temp", "448 · 2-D temp (61 depths)"),
    (448, "all", "448 · all 7 variables"),
    (459, "1 var", "459 · one variable"),
    (459, "var + flag", "459 · one variable + its flag"),
    (459, "all", "459 · all 19 variables"),
    (886, "1 var", "886 · one variable"),
    (886, "all", "886 · all 7 variables"),
  ]

  fig, axes = plt.subplots(4, 2, figsize=(9, 12), sharex=True)
  for ax, (dataset, varset, title) in zip(axes.flat, panels, strict=True):
    for config, (color, marker) in STYLE.items():
      ys = [medians[dataset, varset, window, config] for window in WINDOWS]
      ax.plot(
        WINDOWS,
        ys,
        color=color,
        marker=marker,
        markersize=6,
        linewidth=2.5 if config == "C" else 1.5,
        zorder=3 if config == "C" else 2,
        label=LABEL[config],
      )
    ax.set_yscale("log")
    low, high = ax.get_ylim()
    ticks = [20, 30, 40, 50, 70, 100, 200, 500] if high / low < 20 else [20, 50, 100, 200, 500, 1000, 2000, 5000]
    plain_log(ax.yaxis, [t for t in ticks if low <= t <= high])
    ax.set_title(title, loc="left", fontsize=10, color=INK)
    ax.set_ylabel("median read time (ms, log)")
  handles, labels = axes.flat[0].get_legend_handles_labels()
  fig.legend(handles, labels, loc="upper center", ncol=4, bbox_to_anchor=(0.5, 1.035))
  fig.tight_layout()
  save(fig, "reads.png")


def appends() -> None:
  df = pd.read_csv(RESULTS_DIR / "append_times.csv")
  df = df[df["append"].isin(["1 hour", "1 cast"])]  # the common sync: hourly, or one new cast
  datasets = {448: "448", 459: "459", 886: "886", 667: "667 (1 cast)"}
  configs = list(STYLE)
  medians = df.groupby(["dataset", "config"])[["bytes_added", "total_s"]].median()

  fig, axes = plt.subplots(2, 1, figsize=(8, 5.6), sharex=True)
  width = 0.2
  for i, (dataset, label) in enumerate(datasets.items()):
    xs = [x + (i - 1.5) * width for x in range(len(configs))]
    rows = medians.loc[dataset].reindex(configs)
    axes[0].bar(xs, rows.bytes_added / MIB, width=width - 0.03, color=DATASET_COLORS[i], label=label)
    axes[1].bar(xs, rows.total_s * 1000, width=width - 0.03, color=DATASET_COLORS[i])
  axes[0].set_ylabel("written to disk (MiB)")
  axes[1].set_ylabel("time incl. commit and flush (ms)")
  axes[0].legend(loc="upper left", ncol=4, title="dataset", title_fontsize=8, alignment="left")
  axes[1].set_xticks(range(len(configs)), [TICK[c] for c in configs], fontsize=8)
  for ax in axes:
    ax.grid(axis="x", visible=False)
  axes[0].set_title("One hourly append, median over 20 positions in the last year (667: 10)", loc="left", fontsize=10, color=INK)
  fig.tight_layout()
  save(fig, "appends.png")


def scorecard() -> None:
  """
  How far each layout is from the best one on each criterion: its value divided by the best layout's, per dataset, then the geometric
  mean over the datasets. Reads and appends use the time series, writes all four datasets (appends to 667 depend on chance, see the report).
  """
  reads = pd.read_csv(RESULTS_DIR / "reads.csv")
  reads = reads[(reads.placement == "random") | (reads.window == "full")]
  reads = reads[(reads.varset == "all") & (reads.dataset != 667)].groupby(["dataset", "window", "config"]).seconds.median().unstack()
  appended = pd.read_csv(RESULTS_DIR / "append_times.csv")
  appended = appended[(appended["append"] == "1 hour")].groupby(["dataset", "config"])[["bytes_added", "total_s"]].median()
  written = pd.read_csv(RESULTS_DIR / "write_times.csv").groupby(["dataset", "config"]).total_s.median().unstack()
  short = reads[reads.index.get_level_values("window").isin(["1 day", "1 week", "1 month"])].groupby(level="dataset").mean()
  criteria = {
    "Reads of a day to a month": short,
    "Reads of a year": reads.xs("1 year", level="window"),
    "Reads of the full record": reads.xs("full", level="window"),
    "Bytes per hourly append": appended.bytes_added.unstack(),
    "Time per hourly append": appended.total_s.unstack(),
    "Writing a whole dataset": written,
  }
  configs = list(STYLE)
  scores = pd.DataFrame({name: np.exp(np.log(df.div(df.min(axis=1), axis=0)).mean()) for name, df in criteria.items()}).T.reindex(columns=configs)
  scores.loc["Worst of the above"] = scores.max()

  fig, ax = plt.subplots(figsize=(9, 4.4))
  norm = LogNorm(vmin=1, vmax=6)
  cmap = LinearSegmentedColormap.from_list("blues", ["#f2f7fd", "#9cc4f2", "#257de0", "#0d3f7a"])
  ax.imshow(scores.to_numpy(), cmap=cmap, norm=norm, aspect="auto")
  for (row, col), value in np.ndenumerate(scores.to_numpy()):
    ax.text(
      col,
      row,
      f"{value:.1f}×",
      ha="center",
      va="center",
      fontsize=9,
      color="white" if value >= 2.2 else INK,
      fontweight="bold" if row == len(scores) - 1 else "normal",
    )
  ax.axhline(len(scores) - 1.5, color="white", linewidth=4)
  ax.set_xticks(range(len(configs)), [TICK[c] for c in configs], fontsize=8)
  ax.set_yticks(range(len(scores)), scores.index)
  ax.xaxis.tick_top()
  ax.tick_params(length=0)
  ax.grid(visible=False)
  for spine in ax.spines.values():
    spine.set_visible(False)
  fig.tight_layout()
  save(fig, "scorecard.png")


def profiles() -> None:
  df = pd.read_csv(RESULTS_DIR / "casts.csv")
  df = df[df.placement != "latest"]
  groups = [
    ("cast list", "all", "list of 15,756 casts"),
    ("one cast", "1 var", "one cast, 3 variables"),
    ("one cast", "all", "one cast, all 32 variables"),
  ]
  configs = list(STYLE)

  fig, ax = plt.subplots(figsize=(8, 3.6))
  width = 0.26
  for i, (query, varset, label) in enumerate(groups):
    medians = df[(df["query"] == query) & (df.varset == varset)].groupby("config").seconds.median().mul(1000)
    xs = [x + (i - 1) * width for x in range(len(configs))]
    ax.bar(xs, [medians[c] for c in configs], width=width - 0.03, color=SLOTS[i], label=label)
  ax.set_xticks(range(len(configs)), [TICK[c] for c in configs], fontsize=8)
  ax.set_ylabel("median time (ms)")
  ax.grid(axis="x", visible=False)
  ax.legend(loc="upper left", ncol=3)
  ax.set_title("Dataset 667 (profiles): reading casts", loc="left", fontsize=10, color=INK)
  ax.set_ylim(0, ax.get_ylim()[1] * 1.12)
  save(fig, "profiles.png")


def write_times() -> None:
  df = pd.read_csv(RESULTS_DIR / "write_times.csv")
  titles = {448: "448 · 340k × 61 + 6 arrays", 459: "459 · 19 arrays", 886: "886 · 7 arrays", 667: "667 · 15,756 casts, 33 arrays"}
  configs = list(STYLE)

  fig, axes = plt.subplots(2, 2, figsize=(9, 5.6))
  for ax, (dataset, title) in zip(axes.flat, titles.items(), strict=True):
    runs = df[df.dataset == dataset].groupby("config").total_s
    mid, low, high = (runs.agg(stat).reindex(configs) for stat in ("median", "min", "max"))
    xs = range(len(configs))
    ax.bar(xs, mid, width=0.6, color=SLOTS[0])
    ax.errorbar(xs, mid, yerr=[mid - low, high - mid], fmt="none", ecolor=INK_2, elinewidth=1, capsize=3)
    for x, value in zip(xs, mid, strict=True):
      ax.annotate(f"{value:.1f}", (x, high.iloc[x]), xytext=(0, 3), textcoords="offset points", ha="center", fontsize=8, color=INK)
    ax.set_xticks(list(xs), configs)
    ax.set_ylim(0, high.max() * 1.18)
    ax.set_ylabel("seconds")
    ax.grid(axis="x", visible=False)
    ax.set_title(title, loc="left", fontsize=10, color=INK)
  fig.suptitle("Writing a whole dataset to disk: median of 3 runs (whiskers: min–max)", x=0.01, ha="left", fontsize=10, color=INK)
  fig.text(0.01, -0.02, "  ".join(f"{LABEL[c]}" for c in configs), fontsize=8, color=INK_2)
  fig.tight_layout()
  save(fig, "write_times.png")


if __name__ == "__main__":
  write_times()
  reads()
  appends()
  scorecard()
  profiles()
