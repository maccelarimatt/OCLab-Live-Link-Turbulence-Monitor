import os
import numpy as np, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
HERE = os.path.dirname(os.path.abspath(__file__))
d = np.genfromtxt(os.path.join(HERE, "2026-11-27_voa_sweep.csv"), delimiter=",", names=True)
v, p = d["voltage_v"], d["power_mw"]
pin = 6.08
att = 10*np.log10(pin/p)
fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 4.2))
a1.plot(v, p, "o-", color="#1f6fb4")
a1.axhline(pin, color="grey", ls="--", lw=1); a1.text(0.05, pin*1.0, " input 6.08 mW", va="bottom", color="grey", fontsize=9)
a1.set_xlabel("Drive voltage (V)"); a1.set_ylabel("Output power (mW)"); a1.set_title("Transmitted power")
a1.set_ylim(0, 6.6); a1.grid(alpha=.3)
a2.plot(v, att, "o-", color="#c0392b")
a2.set_xlabel("Drive voltage (V)"); a2.set_ylabel("Attenuation re 6.08 mW input (dB)"); a2.set_title("Attenuation")
a2.grid(alpha=.3)
for x, y in [(0, att[0]), (5, att[-1])]:
    a2.annotate("%.1f dB" % y, (x, y), textcoords="offset points", xytext=(8, -4 if x else 6), fontsize=9)
fig.suptitle("MEMS VOA sweep, 1550 nm, 27 Nov 2026 (bright type: 0 V = most light)")
fig.tight_layout(rect=(0,0,1,0.94)); fig.savefig(os.path.join(HERE, "2026-11-27_voa_sweep.png"), dpi=150)
for vi, a in zip(v, att): pass
print("IL %.2f dB, max %.1f dB, dynamic %.1f dB" % (att[0], att[-1], att[-1]-att[0]))
print("3dB pt", np.interp(att[0]+3, att, v), "10dB pt", np.interp(att[0]+10, att, v), "20dB", np.interp(att[0]+20, att, v))
