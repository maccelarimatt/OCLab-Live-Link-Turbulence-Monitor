"""Play a trace through the VOA and record everything the link did, on one time axis.

One run is: a VOA staircase, the trace, and the same staircase again. The 5G
modem must already be running (tools/run_modem.py or the control window). Its
logs are copied while the trace plays, so the modem is never stopped or changed.

Each run gets a folder in playback/recordings/ with
  run.h5        all series, at full rate, with their UTC times
  summary.json  the numbers, settings, checks and provenance
  summary.png   the run at a glance

Clocks. The Arduino plays from its own clock, which can be off by seconds in an
hour. Every 64 samples it reports back, and those reports give the PC time of
every sample (the earliest arrivals, as USB can only delay them). Modem frames
are stamped by the PC when they are decoded, a little after the light changed;
that delay is measured for each run by correlating them with the photodetector.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import threading
import time

import numpy as np

from oclab import __version__
from . import analysis, board as board_module, drive

PLAYBACK = Path(__file__).resolve().parents[1]
RECORDINGS = PLAYBACK / "recordings"
RESULTS = Path.home() / "Results"
FS = 1000

FRAME_TYPE = np.dtype([("frame", "<u8"), ("evm_pct", "<f4"), ("mcs", "<u4"), ("epoch_us", "<i8"), ("ber", "<f4")])
POWER_TYPE = np.dtype([("index", "<u4"), ("epoch_us", "<i8"), ("power", "<f4"), ("gain_db", "<f4")])
OVERRUN_TYPE = np.dtype([("index", "<u4"), ("epoch_us", "<i8"), ("lost_s", "<f8")])
QAM_DELIMITER = 0xDEADBEEF
KEEP_SYMBOLS = 2048                 # of each stored constellation

# The modem's MCS table (lib/mcs.h): bits per symbol, information bits per 2048 coded bits, and name.
MCS = [(2, 1024, "QPSK 1/2"), (2, 1368, "QPSK 2/3"), (2, 1536, "QPSK 3/4"), (2, 1704, "QPSK 5/6"),
       (4, 1024, "16-QAM 1/2"), (4, 1368, "16-QAM 2/3"), (4, 1536, "16-QAM 3/4"), (4, 1704, "16-QAM 5/6"),
       (6, 1368, "64-QAM 2/3"), (6, 1536, "64-QAM 3/4"), (6, 1704, "64-QAM 5/6"),
       (8, 1368, "256-QAM 2/3"), (8, 1536, "256-QAM 3/4"), (8, 1704, "256-QAM 5/6")]

STEP_VOLTS = (0.0, 1.0, 1.5, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5, 3.75, 4.0, 4.25, 4.5, 4.75, 5.0)
MAX_CALIBRATION_ERROR_DB = 0.5      # beyond this the fading played would not be the fading asked for
STEP_SETTLE_S = 1.0                 # ignored at the start of each step: link adaptation and decoding delay
MIN_FREE_BYTES = 2_000_000_000
# RX2 power (dBm) = dB below full scale - RX gain + this. From the B210 test carrier of 14 Dec 2026 at 40 dB of
# RX gain, against the RF power meter; good to about 2 dB.
RX2_DBM_OFFSET = 5.2


def payload_bits(mcs, data_symbols: int) -> np.ndarray:
    """Information bits delivered by one good frame at each MCS (without the 2-byte header)."""
    table = np.array([(data_symbols * b * k // 2048 // 8 - 2) * 8 for b, k, _ in MCS])
    return table[np.clip(np.asarray(mcs, dtype=int), 0, len(MCS) - 1)]


class Tail(threading.Thread):
    """Copy what is added to growing log files from now on, in whole records."""

    def __init__(self, files):
        super().__init__(daemon=True)
        self.files = []                # source, target, record size, read position
        for source, target, size in files:
            length = os.path.getsize(source)
            self.files.append([Path(source), open(target, "wb"), size, length - length % size])
        self.halt = threading.Event()
        self.problem = None

    def pump(self):
        for entry in self.files:
            source, target, size, position = entry
            length = os.path.getsize(source)
            if length < position:
                self.problem = f"{source.name} was emptied: the modem was restarted during the run"
                self.halt.set()
                return
            count = (length - position) // size * size
            if count:
                with open(source, "rb") as file:
                    file.seek(position)
                    while count:
                        data = file.read(min(count, 1 << 24))
                        target.write(data)
                        entry[3] += len(data)
                        count -= len(data)
                target.flush()

    def run(self):
        while not self.halt.wait(0.5):
            try:
                self.pump()
            except OSError as e:
                self.problem = f"copying the modem's logs failed: {e}"
                return

    def finish(self):
        self.halt.set()
        self.join(10)
        if self.problem is None:
            self.pump()
        for entry in self.files:
            entry[1].close()


# --------------------------------------------------------------------------
# Time axes
# --------------------------------------------------------------------------

def clock_map(index, seconds, block_s: float = 60.0):
    """Time of every index from late-only observations: (function index -> seconds, rate error in ppm)."""
    index, seconds = np.asarray(index, float), np.asarray(seconds, float)
    if index.size < 4:
        raise ValueError("Too few clock reports")
    slope, offset = np.polyfit(index - index[0], seconds - seconds[0], 1)
    residual = seconds - seconds[0] - offset - slope * (index - index[0])
    block = ((seconds - seconds[0]) // block_s).astype(int)
    last = block.max()
    if last and (block == last).sum() < (block == 0).sum() / 2:   # fold a short last block into the one before
        block[block == last] = last - 1
    centres, floors = [], []
    for b in np.unique(block):
        inside = block == b
        centres.append(index[inside].mean())
        floors.append(residual[inside].min())

    def at(i):
        i = np.asarray(i, float)
        return seconds[0] + offset + slope * (i - index[0]) + np.interp(i, centres, floors)
    return at, (slope * FS - 1) * 1e6


def delay_behind(reference, t_reference, values, t_values, max_s: float = 1.0):
    """Seconds by which ``values`` follows ``reference``, and the correlation there (both in dB, on a 1 ms grid)."""
    grid = np.arange(t_reference[0], t_reference[-1], 1 / FS)
    if grid.size < 4 * FS:
        return None, None
    a, b = np.interp(grid, t_reference, reference), np.interp(grid, t_values, values)

    def high_pass(x):
        width = 2 * FS
        total = np.cumsum(np.concatenate([[0.0], np.pad(x, (width // 2, width - width // 2 - 1), mode="edge")]))
        return x - (total[width:] - total[:-width]) / width
    a, b = high_pass(a), high_pass(b)
    n = 1 << int(np.ceil(np.log2(2 * a.size)))
    r = np.fft.irfft(np.conj(np.fft.rfft(a, n)) * np.fft.rfft(b, n), n)
    k = int(max_s * FS)
    lags = np.arange(-k, k + 1)
    r = r[lags] / (np.sqrt((a * a).sum() * (b * b).sum()) or 1.0)
    best = int(np.argmax(r))
    return lags[best] / FS, float(r[best])


def to_db(x, floor=1e-6):
    return 10 * np.log10(np.maximum(np.asarray(x, dtype=float), floor))


# --------------------------------------------------------------------------
# Reading the copied logs
# --------------------------------------------------------------------------

def read_constellations(path, data_symbols: int):
    record = np.dtype([("delimiter", "<u4"), ("frame", "<u8"), ("symbols", "<c8", (data_symbols,))])
    rows = np.memmap(path, dtype=record, mode="r") if os.path.getsize(path) >= record.itemsize else np.empty(0, record)
    rows = rows[rows["delimiter"] == QAM_DELIMITER] if len(rows) else rows
    return np.array(rows["frame"], dtype=np.uint64), np.array(rows["symbols"][:, :KEEP_SYMBOLS])


def read_channel(path):
    data, position = Path(path).read_bytes(), 0
    epochs, gains, rows = [], [], []
    head = np.dtype([("epoch_us", "<i8"), ("gain_db", "<f4"), ("points", "<u4")])
    while position + head.itemsize <= len(data):
        h = np.frombuffer(data, head, 1, position)[0]
        position += head.itemsize
        if position + 4 * int(h["points"]) > len(data):
            break
        epochs.append(int(h["epoch_us"]))
        gains.append(float(h["gain_db"]))
        rows.append(np.frombuffer(data, "<f4", int(h["points"]), position))
        position += 4 * int(h["points"])
    return np.array(epochs, np.int64), np.array(gains, np.float32), np.array(rows, np.float32)


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def link_statistics(frames, t0: float, t1: float, info: dict, overruns=()) -> dict:
    """Frame loss, errors, MCS use and goodput between two PC times (frame times already corrected for delay).

    ``overruns``: (time, seconds lost) wherever the PC lost samples. Those losses are not the link's, so that
    time is not expected to hold frames, and a gap around one is not counted as an outage.
    """
    overruns = [(t, lost) for t, lost in overruns if t0 <= t < t1]
    inside = (frames["time"] >= t0) & (frames["time"] < t1)
    f = {k: v[inside] for k, v in frames.items()}
    seconds = t1 - t0
    # Each loss also spoils the frame it falls in and the one after, where the receiver finds the frames again.
    expected = max(1.0, (seconds - sum(lost for _, lost in overruns)) * info["frames_per_s"] - 2 * len(overruns))
    n = f["mcs"].size
    good = f["ber"] == 0                         # ber is NaN when the frame's header did not decode
    bits = payload_bits(f["mcs"], info["data_symbols_per_frame"])
    second = np.clip(((f["time"] - t0)).astype(int), 0, max(int(seconds) - 1, 0))
    per_second = np.bincount(second[good], weights=bits[good], minlength=int(seconds))
    # An outage is a stretch without any good frame for longer than ten frame periods.
    stamps = np.sort(np.concatenate([[t0], f["time"][good], [t1]]))
    gaps = np.diff(stamps)
    outage = gaps > 10 / info["frames_per_s"]
    for t, _ in overruns:
        k = np.searchsorted(stamps, [t - 0.02, t + 0.02])
        outage[max(0, k[0] - 1):k[1]] &= gaps[max(0, k[0] - 1):k[1]] > 0.1
    outages = gaps[outage]
    return {
        "seconds": seconds, "frames_expected": int(round(expected)), "frames_received": int(n),
        "frames_lost_fraction": float(max(0.0, 1 - n / expected)),
        "frames_bad_fraction_of_received": float(1 - good.mean()) if n else None,
        "frame_error_rate": float(max(0.0, 1 - good.sum() / expected)),
        "quality_db": None if not n else {
            "median": float(np.median(f["quality_db"])), "p01": float(np.quantile(f["quality_db"], 0.01)),
            "p10": float(np.quantile(f["quality_db"], 0.1)), "p90": float(np.quantile(f["quality_db"], 0.9))},
        "goodput_mbps": float(bits[good].sum() / seconds / 1e6),
        "goodput_mbps_1s_p01": float(np.quantile(per_second, 0.01) / 1e6),
        # A frame whose header failed reports a meaningless MCS, so only good frames are counted here.
        "mcs_fraction_of_good_frames": {str(i): float((f["mcs"][good] == i).mean()) if good.any() else 0.0 for i in range(len(MCS))},
        "mcs_changes_per_s": float((np.diff(f["mcs"][good].astype(int)) != 0).sum() / seconds),
        "outages": {"definition": "no good frame for more than 10 frame periods", "count": int(outages.size),
                    "fraction_of_time": float(outages.sum() / seconds),
                    "mean_ms": float(outages.mean() * 1e3) if outages.size else 0.0,
                    "longest_ms": float(outages.max() * 1e3) if outages.size else 0.0},
    }


def step_table(steps, frames, rf, info, overruns=()) -> list:
    """Per staircase level: A0, received RF power, quality, MCS and frame loss."""
    table = []
    for s in steps:
        t0, t1 = s["start"] + STEP_SETTLE_S, s["end"]
        row = {"drive_v": s["drive_v"], "a0_v": s["a0_v"], "start_utc": utc(s["start"]), "end_utc": utc(s["end"])}
        inside = (rf["time"] >= t0) & (rf["time"] < t1)
        if inside.any():
            row["rf_dbfs_minus_gain"] = float(10 * np.log10((rf["power"][inside] / 10 ** (rf["gain_db"][inside] / 10)).mean()))
            row["rx_gain_db"] = float(np.median(rf["gain_db"][inside]))
        stats = link_statistics(frames, t0, t1, info, overruns)
        inside = (frames["time"] >= t0) & (frames["time"] < t1)
        row["quality_db"] = float(np.median(frames["quality_db"][inside])) if inside.any() else None
        row["mcs"] = int(np.median(frames["mcs"][inside])) if inside.any() else None
        row["frame_error_rate"] = stats["frame_error_rate"]
        row["goodput_mbps"] = stats["goodput_mbps"]
        table.append(row)
    return table


def calibration_error_db(steps, calibration) -> float | None:
    """RMS difference (dB) between the light at the staircase levels and what an A0 calibration says it should be."""
    if calibration.unit != "monitor_v":
        return None
    dark = float(calibration.meta.get("monitor_dark_v") or 0.0)
    errors = []
    for s in steps:
        expected = 10 ** np.interp(s["drive_v"], calibration.voltage, np.log10(calibration.power))
        if 0.03 < expected / calibration.power[0] < 0.97 and s["a0_v"] > dark:
            errors.append(10 * np.log10((s["a0_v"] - dark) / expected))
    return float(np.sqrt(np.mean(np.square(errors)))) if errors else None


def utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds")


def assemble(raw: dict, info: dict, monitor_dark_v: float = 0.0):
    """Put one run on a common time axis. Returns (series for run.h5, results for summary.json)."""
    frames_raw, rf_raw = raw["frames"], raw["rf"]
    at, ppm = clock_map(*np.array(raw["credits"], float).T)
    n = raw["monitor_v"].size
    t_drive = at(np.arange(n) + 1.0)              # a credit for sample k arrives once k samples have been played
    light = raw["monitor_v"] - monitor_dark_v
    valid = np.isfinite(light)

    # Number the 1 ms rows by the B210's clock, which keeps running while samples are lost.
    lost = raw.get("overruns", np.empty(0, OVERRUN_TYPE))
    row = rf_raw["index"].astype(float)
    if lost.size:
        row += np.concatenate([[0.0], lost["lost_s"]])[np.searchsorted(lost["index"], rf_raw["index"], "right")] * FS
    rf_at, _ = clock_map(row, rf_raw["epoch_us"] / 1e6)
    events = np.diff(np.concatenate([[0.0], lost["lost_s"]]))
    overruns = [(float(rf_at(i + total * FS)), float(e)) for i, total, e in zip(lost["index"], lost["lost_s"], events) if e > 0]
    rf = {"time_raw": rf_at(row), "power": rf_raw["power"], "gain_db": rf_raw["gain_db"]}
    quality = -20 * np.log10(np.maximum(frames_raw["evm_pct"], 1e-3) / 100)
    frames = {"time_raw": frames_raw["epoch_us"] / 1e6, "frame": frames_raw["frame"], "quality_db": quality,
              "evm_pct": frames_raw["evm_pct"], "mcs": frames_raw["mcs"], "ber": frames_raw["ber"]}

    light_db = to_db(light[valid], 1e-3)
    rf_level = to_db(rf["power"] / 10 ** (rf["gain_db"] / 10), 1e-15)
    delays = {}
    for name, values, times in (("rf", rf_level, rf["time_raw"]), ("frames", quality, frames["time_raw"])):
        delay, r = (None, None)
        if valid.sum() > 4 * FS and times.size > 100:
            delay, r = delay_behind(light_db, t_drive[valid], values, times)
        trusted = r is not None and r > 0.3
        delays[name] = {"delay_s": delay, "correlation": r, "applied": bool(trusted)}
    rf["time"] = rf["time_raw"] - (delays["rf"]["delay_s"] if delays["rf"]["applied"] else 0.0)
    frames["time"] = frames["time_raw"] - (delays["frames"]["delay_s"] if delays["frames"]["applied"] else 0.0)

    played = [e for t, e in overruns if t_drive[0] <= t <= t_drive[-1]]
    results = {"samples_lost_by_pc": {"events": len(played), "total_ms": 1e3 * sum(played)}, "arduino_clock_error_ppm": ppm, "delays_behind_photodetector": delays}
    for name in ("before", "after"):
        results["steps_" + name] = step_table(raw["steps_" + name], frames, rf, info, overruns)
    if n:
        results["link"] = link_statistics(frames, float(t_drive[0]), float(t_drive[-1]), info, overruns)
    inside = (rf["time"] >= t_drive[0]) & (rf["time"] <= t_drive[-1])
    if inside.any():
        dbm = rf_level[inside] + RX2_DBM_OFFSET
        results["rx2_power_dbm_estimate"] = {
            "maximum_1ms": float(dbm.max()), "median": float(np.median(dbm)),
            "note": "from the B210's samples and the carrier calibration of 14 Dec 2026, about +-2 dB; includes noise",
            "rx_gain_db_min_max": [float(rf["gain_db"][inside].min()), float(rf["gain_db"][inside].max())]}
    results["static_curve"] = static_prediction(results["steps_before"], frames, t_drive[valid], light[valid])
    return {"t_drive": t_drive, "light": light, "rf": rf, "frames": frames, "overruns": overruns}, results


def static_prediction(steps, frames, t_light, light) -> dict | None:
    """How well the staircase alone (quality against light) predicts each frame's quality during the trace."""
    points = [(s["a0_v"], s["quality_db"]) for s in steps if s["a0_v"] > 0 and s["quality_db"] is not None and s["frame_error_rate"] < 0.5]
    if len(points) < 4 or t_light.size == 0:
        return None
    points = sorted(points)
    a0, q = np.array(points).T
    inside = (frames["time"] >= t_light[0]) & (frames["time"] <= t_light[-1])
    if inside.sum() < 100:
        return None
    at_frame = np.interp(frames["time"][inside], t_light, light)
    use = (at_frame >= a0[0]) & (at_frame <= a0[-1])
    if use.sum() < 100:
        return None
    error = frames["quality_db"][inside][use] - np.interp(np.log10(at_frame[use]), np.log10(a0), q)
    return {"frames": int(use.sum()), "mean_error_db": float(error.mean()), "rms_error_db": float(np.sqrt((error ** 2).mean())),
            "note": "frame quality minus the quality the pre-run staircase gives for the light at that moment"}


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def write_h5(path, raw, series, channel, constellations, summary):
    import h5py
    frames, rf = series["frames"], series["rf"]
    with h5py.File(path, "w") as f:
        def put(name, data, note, dtype=None):
            d = f.create_dataset(name, data=np.asarray(data, dtype=dtype), compression="gzip", compression_opts=4,
                                 shuffle=True, chunks=True) if np.size(data) else f.create_dataset(name, data=np.asarray(data, dtype=dtype))
            d.attrs["note"] = note
        f.attrs["summary_json"] = json.dumps(summary)
        f.attrs["times"] = "UTC seconds since 1970 (PC clock)"
        put("drive/time", series["t_drive"], "time each sample was applied to the VOA")
        put("drive/h", raw["h"], "normalised fading asked for", "f4")
        put("drive/target", raw["target"], "target light in the calibration's unit", "f4")
        put("drive/dac_code", raw["codes"], "12-bit code sent to the Arduino", "u2")
        put("drive/photodetector_v", raw["monitor_v"], "A0 1 ms after the sample was applied, dark not subtracted", "f4")
        put("frames/time", frames["time"], "frame time with the decoding delay removed")
        put("frames/time_decoded", frames["time_raw"], "PC time when the modem decoded the frame")
        put("frames/frame", frames["frame"], "modem's count of received frames")
        put("frames/evm_percent", frames["evm_pct"], "RMS EVM against the nearest constellation points", "f4")
        put("frames/mcs", frames["mcs"], "MCS index; names in summary_json", "u1")
        put("frames/ber", frames["ber"], "bit error ratio after decoding; NaN when the frame header failed", "f4")
        put("rf/time", rf["time"], "centre-of-pipeline time of each 1 ms, delay removed")
        put("rf/power", rf["power"], "mean |sample|^2 over 1 ms, 1 = ADC full scale", "f4")
        put("rf/rx_gain_db", rf["gain_db"], "B210 RX gain set by the modem's AGC", "f4")
        put("overruns/time_and_seconds_lost", np.array(series["overruns"], float).reshape(-1, 2),
            "when the PC lost B210 samples, and how much: not effects of the link")
        put("channel/time", channel[0] / 1e6, "PC time")
        put("channel/rx_gain_db", channel[1], "B210 RX gain", "f4")
        put("channel/magnitude_db", channel[2], "equaliser's |H|^2 in dB by subcarrier, lowest first", "f4")
        put("constellation/frame", constellations[0], "matches frames/frame")
        put("constellation/symbols", constellations[1], "first equalised data symbols of every 1000th frame", "c8")


def plot_summary(path, raw, series, results, info, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ink, muted, blue, orange = "#1f2328", "#667085", "#2a6fb0", "#c2571a"
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": "#c9ced6", "text.color": ink, "axes.labelcolor": ink,
                         "xtick.color": muted, "ytick.color": muted})
    t, light, frames, rf = series["t_drive"], series["light"], series["frames"], series["rf"]
    start = t[0]
    span = t[-1] - start
    bins = np.linspace(0, span, 361)
    centre = (bins[:-1] + bins[1:]) / 2
    unit, scale = ("minutes", 60.0) if span > 300 else ("seconds", 1.0)

    def binned(times, values, q):
        k = np.digitize(times - start, bins) - 1
        order = np.argsort(k, kind="stable")
        k, v = k[order], np.asarray(values)[order]
        edges = np.searchsorted(k, np.arange(361))
        return np.array([np.quantile(v[a:b], q) if b > a else np.nan for a, b in zip(edges[:-1], edges[1:])])

    fig = plt.figure(figsize=(14, 9.5), facecolor="white")
    grid = fig.add_gridspec(4, 3, width_ratios=[1, 1, 0.95], hspace=0.38, wspace=0.28, left=0.06, right=0.98, top=0.92, bottom=0.06)
    ok = np.isfinite(light)
    mean = np.nanmean(light)
    panels = [(t[ok], to_db(light[ok] / mean, 1e-4), "Light (dB about mean)", blue),
              (rf["time"], to_db(rf["power"] / 10 ** (rf["gain_db"] / 10), 1e-15) + RX2_DBM_OFFSET, "Power at RX2 (dBm, est.)", blue),
              (frames["time"], frames["quality_db"], "Constellation quality (dB)", blue),
              (frames["time"][frames["ber"] == 0], frames["mcs"][frames["ber"] == 0].astype(float), "MCS index of good frames", orange)]
    first = None
    for i, (times, values, label, colour) in enumerate(panels):
        ax = fig.add_subplot(grid[i, :2], sharex=first)
        first = first or ax
        ax.fill_between(centre / scale, binned(times, values, 0.01), binned(times, values, 0.99), color=colour, alpha=0.22, lw=0)
        ax.plot(centre / scale, binned(times, values, 0.5), color=colour, lw=1.4)
        ax.set_title(label, loc="left", fontsize=9, color=ink)
        ax.grid(axis="y", color="#eceff3", lw=0.8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
    ax.set_xlabel("Time into the trace (%s). Line: median, band: 1 to 99 %% of each %.2g s" % (unit, span / 360))
    ax.set_xlim(0, span / scale)

    ax = fig.add_subplot(grid[0:2, 2])
    target = raw["target"][ok]
    for values, colour, label, style in ((target / target.mean(), orange, "asked for", "-"), (light[ok] / mean, blue, "photodetector", "--")):
        x = np.sort(to_db(values, 1e-4))[:: max(1, values.size // 4000)]
        ax.semilogy(x, (np.arange(x.size) + 1) / x.size, color=colour, lw=1.8, ls=style, label=label)
    ax.set_title("Chance of the light being below a level", loc="left", fontsize=9)
    ax.set_xlabel("Light (dB about mean)")
    ax.set_ylim(1e-4, 1.2)
    ax.legend(frameon=False, loc="lower right")
    ax.grid(color="#eceff3", lw=0.8)

    ax = fig.add_subplot(grid[2, 2])
    inside = (frames["time"] >= t[0]) & (frames["time"] <= t[-1])
    pick = np.flatnonzero(inside)[:: max(1, inside.sum() // 6000)]
    at = np.interp(frames["time"][pick], t[ok], light[ok])
    ax.plot(to_db(at / mean, 1e-4), frames["quality_db"][pick], ".", ms=1.5, color=blue, alpha=0.35, rasterized=True, label="frames in the trace")
    for name, marker in (("before", "o"), ("after", "x")):
        rows = [s for s in results["steps_" + name] if s["quality_db"] is not None and s["a0_v"] > 0 and s["frame_error_rate"] < 0.5]
        if rows:
            ax.plot([to_db(s["a0_v"] / mean) for s in rows], [s["quality_db"] for s in rows], marker, ms=5, color=orange,
                    mfc="none", label="steady steps, %s" % name)
    ax.set_title("Quality against light", loc="left", fontsize=9)
    ax.set_xlabel("Light (dB about mean)")
    ax.legend(frameon=False, fontsize=8)
    ax.grid(color="#eceff3", lw=0.8)

    ax = fig.add_subplot(grid[3, 2])
    share = results["link"]["mcs_fraction_of_good_frames"]
    ax.bar(range(len(MCS)), [100 * share[str(i)] for i in range(len(MCS))], width=0.7, color=orange)
    ax.set_title("Share of good frames at each MCS (%)", loc="left", fontsize=9)
    ax.set_xticks(range(len(MCS)))
    ax.grid(axis="y", color="#eceff3", lw=0.8)
    ax.set_axisbelow(True)
    for a in fig.axes:
        for side in ("top", "right"):
            a.spines[side].set_visible(False)
    link = results["link"]
    fig.suptitle("%s\nGoodput %.1f Mbit/s, frame error rate %.2g, outage %.2g of the time" % (
        title, link["goodput_mbps"], link["frame_error_rate"], link["outages"]["fraction_of_time"]), x=0.06, ha="left", fontsize=11)
    fig.savefig(str(path), dpi=130)
    plt.close(fig)


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

def running_modem() -> dict:
    """Settings of the modem that is running now; an error says what to do if there is none."""
    try:
        info = json.loads((RESULTS / "modem_info.json").read_text())
        os.kill(info["pid"], 0)
        size = os.path.getsize(RESULTS / "rf_power.bin")
    except (OSError, ValueError, KeyError):
        raise ValueError("The 5G modem is not running. Start it from the 5G modem tab (or tools/run_modem.py), "
                         "wait for its constellation, then record.") from None
    time.sleep(1.0)
    if os.path.getsize(RESULTS / "rf_power.bin") <= size:
        raise ValueError("The modem is running but receives no samples from the B210. Stop it, start it again and retry.")
    return info


def command_record(args, ask=input):
    from . import cli                                    # shared trace and calibration handling
    columns, provenance = cli.load_trace(args.trace)
    h = columns["h"][: int(args.limit * FS)] if args.limit else columns["h"]
    if not args.cal:
        raise ValueError("Give a calibration with --cal")
    calibration = drive.load_calibration(args.cal)
    mean_power = args.mean_power
    if args.mean_dbm is not None:
        if calibration.unit != "uW":
            raise ValueError("--mean-dbm needs a calibration in µW")
        mean_power = drive.dbm_to_uw(args.mean_dbm)
    volts, target, stats = drive.plan_drive(h, calibration, mean_power)
    codes = drive.volts_to_codes(volts, args.vdd, args.vmax)
    info = running_modem()
    minutes = (h.size / FS + 2 * args.step_s * len(STEP_VOLTS) + 10) / 60
    RECORDINGS.mkdir(exist_ok=True)
    free = shutil.disk_usage(str(RECORDINGS)).free
    if free < MIN_FREE_BYTES:
        raise ValueError(f"Only {free / 1e9:.1f} GB free on the disk; free at least {MIN_FREE_BYTES / 1e9:.0f} GB first")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = RECORDINGS / f"{stamp}_{Path(args.trace).stem}"
    folder.mkdir()
    print(f"Recording {h.size / FS:.0f} s of {Path(args.trace).name} into {folder}")
    print(f"About {minutes:.0f} min in all, with the VOA staircase before and after. Leave the modem running.")
    print(f"Modem: TX gain {info['tx_gain_db']:g} dB, RX gain up to {info['rx_gain_limit_db']:g} dB, MCS {info['mcs']}. "
          f"Mean light {stats['mean_power']:.3g} {calibration.unit}, {stats['below_0v_transmission_db']:.1f} dB below 0 V")

    qam_size = 12 + 8 * info["data_symbols_per_frame"]
    files = {"frames": ("evm_log.bin", FRAME_TYPE.itemsize), "rf": ("rf_power.bin", POWER_TYPE.itemsize),
             "qam": ("qam_log.bin", qam_size), "channel": ("channel_log.bin", 16 + 4 * info["subcarriers"])}
    tail = Tail([(RESULTS / name, folder / f"{key}.part", size) for key, (name, size) in files.items()])
    stopping = threading.Event()
    reasons = []

    def stop_now(reason):
        if not stopping.is_set():
            reasons.append(reason)
            stopping.set()
    in_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, lambda *_: stop_now("stopped by the user")) if in_main else None

    def staircase(board):
        steps = []
        for v in STEP_VOLTS:
            if stopping.is_set():
                break
            code = int(drive.volts_to_codes([v], args.vdd, args.vmax)[0])
            board.set_code(code)
            begin, readings = time.time(), []
            while time.time() < begin + args.step_s and not stopping.is_set():
                a0 = float(drive.adc_to_volts(board.query(4), args.vdd))
                if time.time() > begin + 0.3:
                    readings.append(a0)
                time.sleep(0.02)
            if readings:
                steps.append({"drive_v": float(drive.codes_to_volts(code, args.vdd)), "a0_v": float(np.mean(readings)),
                              "start": begin, "end": time.time()})
        return steps

    last_minute = [time.time()]

    def progress(decoder):
        if tail.problem:
            stop_now(tail.problem)
        if time.time() - last_minute[0] < args.report_s:
            return
        last_minute[0] = time.time()
        try:
            os.kill(info["pid"], 0)
        except OSError:
            stop_now("the modem stopped during the run")
            return
        print(minute_line(folder, decoder.credits * board_module.CHUNK, h.size, args.report_s, info), flush=True)

    stale = False
    raw = {"steps_before": [], "steps_after": [], "h": h, "target": target, "codes": codes}
    tail.start()
    report, monitor, started, ended, unexpected, failure = {}, np.empty(0), None, None, 0, None
    try:
        with cli.open_board(args) as board:
            try:
                print("Staircase before the trace…", flush=True)
                raw["steps_before"] = staircase(board)
                error = calibration_error_db(raw["steps_before"], calibration)
                raw["calibration_error_db"] = error
                if error is not None:
                    print(f"The calibration is off by {error:.2f} dB at the staircase levels", flush=True)
                    if error > MAX_CALIBRATION_ERROR_DB and not args.keep_calibration and not stopping.is_set():
                        stale = True
                        stop_now("calibration out of date")
                if not stopping.is_set():
                    board.set_code(int(codes[0]))
                    time.sleep(3.0)                      # let the modem lock again after the dark steps
                    print("Playing the trace…", flush=True)
                    last_minute[0] = time.time()
                    report, monitor, started, ended, unexpected = board.play(codes, progress=progress, stop=stopping.is_set)
                if not stopping.is_set():
                    print("Staircase after the trace…", flush=True)
                    raw["steps_after"] = staircase(board)
            finally:
                raw["credits"] = list(getattr(board, "credit_times", []))
                board.set_code(drive.code_limit(args.vdd, args.vmax))
                time.sleep(0.5)
    except Exception as e:                               # keep what was recorded; report it below
        failure = f"{type(e).__name__}: {e}"
    finally:
        time.sleep(1.0)
        tail.finish()
        if in_main:
            signal.signal(signal.SIGINT, previous)
    if tail.problem and tail.problem not in reasons:
        reasons.append(tail.problem)
    if failure:
        reasons.append(failure)
    if stale:
        shutil.rmtree(folder)                            # only a minute of staircase
        raise ValueError(f"The VOA no longer follows this calibration (off by {raw['calibration_error_db']:.2f} dB; the limit "
                         f"is {MAX_CALIBRATION_ERROR_DB} dB), so nothing was played. Calibrate again WITH THE MODEM "
                         "RUNNING (it changes the Arduino's supply), choose the new calibration and record. (--keep-calibration plays anyway.)")
    print("VOA left at 5 V. Saving and analysing…", flush=True)

    played = min(len(monitor), codes.size)
    if played < 5 * FS:
        raise SystemExit("Nothing useful was played (" + ("; ".join(reasons) or "no samples") + f"). Raw logs: {folder}")
    a0 = np.full(played, np.nan)
    a0[:-1] = drive.adc_to_volts(monitor[1:played], args.vdd)     # the board reads A0 just before each update
    for key in ("h", "target", "codes"):
        raw[key] = raw[key][:played]
    raw["monitor_v"] = a0
    problems = list(reasons)
    if played < codes.size:
        problems.append(f"played {played} of {codes.size} samples")
    for key in ("underruns", "monitor_dropped", "i2c_errors"):
        if report.get(key):
            problems.append(f"{report[key]} {key.replace('_', ' ')}")
    save_run(args, folder, raw, info, calibration, stats, provenance, report, problems, started, ended, unexpected)
    if problems:
        raise SystemExit("CHECK THIS RUN: " + "; ".join(problems) + ". What was recorded is saved.")


def minute_line(folder, played, total, seconds, info) -> str:
    """One line on the last minute, from the copied logs."""
    text = f"  {played / FS / 60:5.1f} of {total / FS / 60:.0f} min"
    rows = int(seconds * info["frames_per_s"])
    path = folder / "frames.part"
    count = os.path.getsize(path) // FRAME_TYPE.itemsize
    frames = np.fromfile(path, FRAME_TYPE, count=min(rows, count), offset=max(0, count - rows) * FRAME_TYPE.itemsize)
    frames = frames[frames["epoch_us"] > (time.time() - seconds) * 1e6]
    if not frames.size:
        return text + "   no frames received in this period"
    good = frames["ber"] == 0
    quality = -20 * np.log10(np.maximum(np.median(frames["evm_pct"]), 1e-3) / 100)
    return text + (f"   quality {quality:.1f} dB   MCS {np.quantile(frames['mcs'], 0.1):.0f} to {np.quantile(frames['mcs'], 0.9):.0f}"
                   f"   good frames {100 * min(1.0, good.sum() / rows):.1f} %")


def save_run(args, folder, raw, info, calibration, stats, provenance, report, problems, started, ended, unexpected):
    raw["frames"] = np.fromfile(folder / "frames.part", FRAME_TYPE)
    raw["rf"] = np.fromfile(folder / "rf.part", POWER_TYPE)
    raw["overruns"] = np.fromfile(RESULTS / "overruns.bin", OVERRUN_TYPE)
    channel = read_channel(folder / "channel.part")
    constellations = read_constellations(folder / "qam.part", info["data_symbols_per_frame"])
    dark = float(calibration.meta.get("monitor_dark_v") or 0.0)
    try:                                                  # the modem may have been moved to another TX gain since
        now = json.loads((RESULTS / "modem_info.json").read_text())
        if now.get("pid") == info["pid"]:
            info = now
    except (OSError, ValueError):
        pass
    changed = [t for t, _ in info["tx_gain_history"] if t / 1e6 > started.timestamp()]
    if changed:
        problems.append("the TX gain was changed during the run")
    series, results = assemble(raw, info, dark)
    results["calibration_error_db"] = raw.get("calibration_error_db")
    if results["samples_lost_by_pc"]["total_ms"] > 1e-3 * played_ms(raw):
        problems.append("the PC lost %(events)d stretches of B210 samples, %(total_ms).0f ms in all" % results["samples_lost_by_pc"])
    usable = np.isfinite(raw["monitor_v"])
    results["playback_check"] = {k: v for k, v in analysis.compare(raw["target"][usable], series["light"][usable]).items()}
    from . import cli
    summary = {
        "tool": f"oclab_voa {__version__}", "accepted": not problems, "problems": problems, "note": args.note,
        "started_utc": started.isoformat(timespec="milliseconds"), "ended_utc": ended.isoformat(timespec="milliseconds"),
        "bench": bench_description(), "modem": info,
        "mcs_table": [{"mcs": i, "name": name, "bits_per_symbol": b, "code_rate": k / 2048,
                       "rate_mbps": float(payload_bits([i], info["data_symbols_per_frame"])[0] * info["frames_per_s"] / 1e6)}
                      for i, (b, k, name) in enumerate(MCS)],
        "results": results, "board_report": report, "unexpected_bytes": unexpected, "drive": stats,
        "settings": {"vdd": args.vdd, "vmax": args.vmax, "step_s": args.step_s},
        "trace": {"path": str(args.trace), "sha256": cli.sha256(args.trace), "provenance": provenance},
        "calibration": {"path": str(args.cal), "sha256": cli.sha256(args.cal), "meta": calibration.meta, "unit": calibration.unit,
                        "voltage_v": calibration.voltage.tolist(), "power": calibration.power.tolist()},
    }
    write_h5(folder / "run.h5", raw, series, channel, constellations, summary)
    (folder / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    title = f"{Path(args.trace).stem} · {started:%d %b %Y %H:%M} UTC · TX {info['tx_gain_db']:g} dB · MCS {info['mcs']}"
    plot_summary(folder / "summary.png", raw, series, results, info, title)
    import h5py
    with h5py.File(folder / "run.h5", "r") as f:          # only drop the raw copies once the file reads back whole
        whole = (np.array_equal(f["frames/evm_percent"][...], raw["frames"]["evm_pct"], )
                 and np.array_equal(f["rf/power"][...], raw["rf"]["power"])
                 and f["drive/dac_code"].shape[0] == raw["codes"].size)
    if whole:
        for path in folder.glob("*.part"):
            path.unlink()
    print_results(folder, results)


def played_ms(raw) -> int:
    return raw["codes"].size


def bench_description() -> dict:
    try:
        return json.loads((PLAYBACK / "lab_defaults.json").read_text()).get("bench", {})
    except (OSError, ValueError):
        return {}


def print_results(folder, results):
    link, check = results["link"], results["playback_check"]
    si = check["scintillation_index"]
    print(f"Fading: scintillation index {si['target']:.4f} asked for, {si['monitor']:.4f} on the photodetector, "
          f"correlation {check['correlation']:.4f}")
    if link["quality_db"]:
        print(f"Link: goodput {link['goodput_mbps']:.1f} Mbit/s, frame error rate {link['frame_error_rate']:.2e}, "
              f"quality {link['quality_db']['median']:.1f} dB (1 % of frames below {link['quality_db']['p01']:.1f} dB)")
    out = link["outages"]
    print(f"Outages: {out['count']}, {100 * out['fraction_of_time']:.2f} % of the time, longest {out['longest_ms']:.0f} ms")
    loss = results["samples_lost_by_pc"]
    print(f"Samples lost by the PC: {loss['events']} times, {loss['total_ms']:.1f} ms in all (left out of the link's figures)")
    d = results["delays_behind_photodetector"]["frames"]
    if d["applied"]:
        print(f"Frame times corrected by {1e3 * d['delay_s']:.0f} ms (correlation {d['correlation']:.2f})")
    rx = results.get("rx2_power_dbm_estimate")
    if rx:
        print(f"Most power at RX2: about {rx['maximum_1ms']:.0f} dBm (limit -15 dBm)")
    print(f"Saved {folder / 'run.h5'} ({os.path.getsize(folder / 'run.h5') / 1e6:.0f} MB), summary.json and summary.png")
