"""Plot the 14 Dec B210 TX sweep: RF power at the photodetector's RF output and MON, against TX gain.

Run with the system Python: python3 playback/runs/plot_2026-12-14_b210_tx_sweep.py
"""
import csv, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = os.path.dirname(os.path.abspath(__file__))
rf = [r for r in csv.DictReader(open(os.path.join(HERE, "2026-12-14_b210_tx_rf_power.csv")))]
g = [float(r["tx_gain_db"]) for r in rf]
p = [float(r["rf_power_dbm"]) for r in rf]
floor = -51.1

runs, cur = [], None
for r in csv.DictReader(open(os.path.join(HERE, "2026-12-14_b210_tx_sweep.csv"))):
    if r["tx_gain_db"] == "off":
        cur = []; runs.append(cur); continue
    cur.append((float(r["tx_gain_db"]), float(r["mon_mean_v"])))
runs = [r for r in runs if len(r) == 15]

INK, MUTED, BLUE, GRID = "#1f2328", "#6e7781", "#2f6fdb", "#e6e8eb"
fig, (a1, a2) = plt.subplots(2, 1, figsize=(8, 8), sharex=True, gridspec_kw={"height_ratios": [2, 1]})
for ax in (a1, a2):
    ax.grid(color=GRID, lw=0.8); ax.set_axisbelow(True)
    for s in ("top", "right"): ax.spines[s].set_visible(False)
    for s in ("left", "bottom"): ax.spines[s].set_color(MUTED)
    ax.tick_params(colors=MUTED, labelcolor=INK)

a1.axhline(floor, color=MUTED, lw=1, ls=":")
a1.text(1, floor + 1, "power meter floor (%.1f dBm)" % floor, color=MUTED, fontsize=9)
ref = [p[-1] - (70 - x) for x in g]
a1.plot(g, ref, color=MUTED, lw=1, ls="--")
a1.text(36, ref[7] + 3.5, "1 dB per dB (linear)", color=MUTED, fontsize=9, rotation=0)
a1.plot(g, p, color=BLUE, lw=2, marker="o", ms=6)
a1.axhline(-15, color="#c0392b", lw=1)
a1.text(1, -14, "B210 RX damage limit: -15 dBm", color="#c0392b", fontsize=9)
a1.annotate("%.1f dBm" % p[-1], (70, p[-1]), xytext=(-10, 8), textcoords="offset points", ha="right", color=INK)
a1.set_ylabel("RF power at detector RF out (dBm)", color=INK)
a1.set_title("70 MHz carrier, B210 TX/RX -> laser -> VOA 0 V -> detector -> RF power meter", color=INK, fontsize=11)
a1.set_ylim(-55, -5)

for i, run in enumerate(runs):
    x, y = zip(*run)
    a2.plot(x, y, color=BLUE, lw=1.2, alpha=0.35 + 0.13 * i)
a2.set_ylabel("MON (V)", color=INK)
a2.set_xlabel("B210 TX gain (dB)", color=INK)
a2.set_ylim(1.55, 1.67)
a2.text(1, 1.56, "MON, %d sweeps: flat to within 0.01 V, so the laser is not clipping" % len(runs), color=MUTED, fontsize=9)
fig.text(0.01, 0.005, "Readings at 45 and 50 dB were sent as +38.6 and +29.8 and are plotted as negative.", color=MUTED, fontsize=8)
fig.tight_layout(rect=(0, 0.02, 1, 1))
fig.savefig(os.path.join(HERE, "2026-12-14_b210_tx_sweep.png"), dpi=130)
print("saved")
