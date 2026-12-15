"""Plot the three one-hour playback traces: the fading over the hour, a 10 s close-up, its spectrum and its depth.

    cd playback/runs && PYTHONPATH=..:../../src:../.voa-py38 python3 plot_one_hour_traces.py
"""
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from oclab_voa import analysis, cli

HERE = Path(__file__).resolve().parent
TRACES = [("2026-11-30_1908_1h", "Calm", "#2a78d6"), ("2026-11-30_2008_1h", "Medium", "#1baf7a"),
          ("2026-12-01_0008_1h", "Deep fading", "#4a3aa7")]
INK, MUTED, GRID = "#1f2328", "#667085", "#eceff3"
CLOSE_UP_S = 1800                     # start of the 10 s close-up
plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": INK, "axes.edgecolor": "#c9ced6",
                     "xtick.color": MUTED, "ytick.color": MUTED})


def db(x):
    return 10 * np.log10(np.maximum(x, 1e-3))


fig = plt.figure(figsize=(15, 11), facecolor="white")
grid = fig.add_gridspec(4, 3, height_ratios=[1, 1, 1, 1.25], width_ratios=[2.2, 0.9, 0.001], hspace=0.48, wspace=0.14,
                        left=0.055, right=0.985, top=0.925, bottom=0.055)
lower = grid[3, :].subgridspec(1, 2, wspace=0.16)
spectrum, depth = fig.add_subplot(lower[0]), fig.add_subplot(lower[1])
for i, (name, label, colour) in enumerate(TRACES):
    columns, meta = cli.load_trace(HERE / (name + ".csv"))
    h = columns["h"]
    minutes = np.arange(720) * 5 / 60
    block = np.sort(h[:3_600_000].reshape(720, 5000), axis=1)
    start = meta["window"]["first_burst_started_utc"]
    tens = h.reshape(-1, 10_000)
    fast = np.median(tens.var(1) / tens.mean(1) ** 2)
    ax = fig.add_subplot(grid[i, 0])
    ax.fill_between(minutes, db(block[:, 50]), db(block[:, -51]), color=colour, alpha=0.25, lw=0)
    ax.plot(minutes, db(block.mean(axis=1)), color=colour, lw=1.5)
    ax.set_title("%s: %s UTC, %s.  Scintillation index %.3f over the hour, %.3f typical within 10 s" % (
        label, start[11:16], start[:10], meta["statistics"]["scintillation_index"], fast), loc="left", fontsize=10.5)
    ax.set_xlim(0, 60)
    ax.set_ylabel("dB about mean")
    close = fig.add_subplot(grid[i, 1], sharey=ax)
    part = h[CLOSE_UP_S * 1000:(CLOSE_UP_S + 10) * 1000]
    close.plot(np.arange(part.size) / 1000, db(part), color=colour, lw=0.7)
    close.set_title("10 s from minute %d, every sample" % (CLOSE_UP_S // 60), loc="left", fontsize=10.5)
    close.set_xlim(0, 10)
    ax.set_ylim(-30, 7)
    if i == 2:
        ax.set_xlabel("Minutes into the trace. Line: 5 s mean. Band: 1 to 99 % of the samples in each 5 s")
        close.set_xlabel("Seconds")
    f, p = analysis.welch_psd(h, 1000, 65536)
    edges = np.geomspace(0.03, 500, 90)
    k = np.digitize(f, edges)
    use = [j for j in range(1, len(edges)) if (k == j).any()]
    spectrum.loglog([f[k == j].mean() for j in use], [p[k == j].mean() for j in use], color=colour, lw=2, label=label)
    level = np.sort(db(h))
    pick = np.unique(np.geomspace(1, h.size, 3000).astype(int)) - 1
    depth.semilogy(level[pick], (pick + 1) / h.size, color=colour, lw=2, label=label)
spectrum.set_title("How fast it fades: power spectrum of the normalised light", loc="left", fontsize=10.5)
spectrum.set_xlabel("Frequency (Hz)")
spectrum.set_ylabel("1/Hz")
depth.set_title("How deep it fades: share of the hour spent below a level", loc="left", fontsize=10.5)
depth.set_xlabel("dB about mean")
depth.set_xlim(-25, 6)
depth.set_ylim(1e-5, 1.3)
for ax in fig.axes:
    ax.grid(color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
for ax in (spectrum, depth):
    ax.legend(frameon=False, loc="lower left" if ax is spectrum else "upper left")
fig.suptitle("Three one-hour traces from the 300 m link, 30 November 2026 (continuous, 1 kHz, each normalised to its own mean)",
             x=0.055, ha="left", fontsize=13)
fig.savefig(HERE / "one_hour_traces.png", dpi=110)
