"""Plot the 14 Dec B210 link sweep: power at RX2 against TX gain, from the B210 and from the RF power meter.

Run with the system Python: python3 playback/runs/plot_2026-12-14_b210_link_sweep.py
"""
import csv, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = os.path.dirname(os.path.abspath(__file__))
rows = [r for r in csv.DictReader(open(os.path.join(HERE, "2026-12-14_b210_link_sweep_rfb.csv")))
        if r["tx_gain_db"] != "off" and r["rx_gain_db"] == "20.0"]
g = [float(r["tx_gain_db"]) for r in rows]
dbfs = [float(r["carrier_dbfs"]) for r in rows]
noise = float(rows[0]["noise_dbfs_per_bin"])
est = [d - 13.8 for d in dbfs]  # meter-calibrated at RX gain 20, RF B RX2
mtr = [(float(r["tx_gain_db"]), float(r["meter_dbm"])) for r in rows if r["meter_dbm"] and float(r["meter_dbm"]) > -90]

INK, MUTED, BLUE, ORANGE, RED, GRID = "#1f2328", "#6e7781", "#2f6fdb", "#d9822b", "#c0392b", "#e6e8eb"
fig, ax = plt.subplots(figsize=(8, 5.5))
ax.grid(color=GRID, lw=0.8); ax.set_axisbelow(True)
for s in ("top", "right"): ax.spines[s].set_visible(False)
for s in ("left", "bottom"): ax.spines[s].set_color(MUTED)
ax.tick_params(colors=MUTED)
ax.axhline(-15, color=RED, lw=1.2); ax.text(1, -13.8, "B210 RX damage limit: -15 dBm", color=RED, fontsize=9)
ax.axhline(-30, color=MUTED, lw=1, ls="--"); ax.text(1, -28.8, "sweep's automatic stop: -30 dBm", color=MUTED, fontsize=9)
ax.plot(g, est, color=BLUE, lw=2, marker="o", ms=6, label="Measured by the B210 on RX2")
mx, my = zip(*[m for m in mtr if m[1] > -88])
ax.plot(mx, my, color=ORANGE, lw=0, marker="s", ms=7, label="RF power meter reading - 40 dB")
ax.annotate("%.1f dBm at TX gain %g" % (est[-1], g[-1]), (80, est[-1]), xytext=(-8, 10), textcoords="offset points", ha="right", color=INK)
ax.set_xlabel("B210 TX gain (dB)", color=INK)
ax.set_ylabel("Power at RX2 input (dBm)", color=INK)
ax.set_ylim(-120, -10)
ax.set_title("70 MHz carrier through the optical link into RF B RX2 (DC block + 40 dB), VOA at most light", color=INK, fontsize=10.5)
ax.legend(frameon=False, loc="lower right")
fig.tight_layout()
fig.savefig(os.path.join(HERE, "2026-12-14_b210_link_sweep.png"), dpi=130)
print("saved")
