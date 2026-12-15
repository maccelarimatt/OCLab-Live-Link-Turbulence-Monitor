"""Recording a run: clocks, delays, link figures, log copying, and a whole run against the simulated board."""
import json
import os
import struct
import threading
import time

import numpy as np
import pytest

from oclab_voa import cli, drive, record
from test_voa_firmware import sim, simulator  # noqa: F401  (fixtures)

INFO = {"frames_per_s": 909.0909, "data_symbols_per_frame": 21504, "subcarriers": 2048, "tx_gain_db": 65.0,
        "tx_gain_history": [[0, 65.0]], "rx_gain_limit_db": 45.0, "mcs": "auto"}


def test_mcs_rates_follow_the_modem_table():
    bits = record.payload_bits(range(14), 21504)
    assert bits[0] == 21504 * 2 // 2 - 16                         # QPSK 1/2
    assert bits[13] == (21504 * 8 * 1704 // 2048 // 8 - 2) * 8    # 256-QAM 5/6
    assert np.all(np.diff(bits[:4]) > 0) and len(record.MCS) == 14


def test_clock_map_follows_a_drifting_clock_through_late_reports():
    rng = np.random.default_rng(1)
    played = np.arange(64, 1_200_001, 64)
    true = 1e9 + played / 1000 * (1 + 800e-6) + 0.004 * np.sin(played / 2e5)
    at, ppm = record.clock_map(played, true + rng.exponential(0.003, played.size))
    assert ppm == pytest.approx(800, abs=10)
    assert np.abs(at(played) - true).max() < 0.002


def test_delay_is_found_under_slow_drift():
    rng = np.random.default_rng(2)
    t = np.arange(60_000) / 1000
    fade = np.convolve(rng.normal(size=t.size), np.ones(20) / 4, "same")
    later = np.interp(t - 0.037, t, fade) + 3 * np.sin(t / 20)
    delay, r = record.delay_behind(fade, t, later, t)
    assert delay == pytest.approx(0.037, abs=0.0011) and r > 0.95


def frames_at(times, mcs=10, ber=0.0):
    n = len(times)
    return {"time": np.asarray(times, float), "mcs": np.full(n, mcs, "u4"), "ber": np.full(n, ber, "f4"),
            "quality_db": np.full(n, 25.0)}


def test_link_statistics_count_loss_errors_and_outages():
    times = np.arange(0, 100, 1 / INFO["frames_per_s"])
    times = times[(times < 40) | (times >= 40.5)]                 # half a second without frames
    frames = frames_at(times)
    frames["ber"][:100] = np.nan                                  # undecodable headers count as bad frames
    s = record.link_statistics(frames, 0, 100, INFO)
    assert s["frames_lost_fraction"] == pytest.approx(0.005, abs=2e-4)
    assert s["frame_error_rate"] == pytest.approx(0.005 + 100 / 90909, abs=2e-4)
    assert s["outages"]["count"] == 2 and s["outages"]["longest_ms"] == pytest.approx(500, abs=2)
    rate = record.payload_bits([10], 21504)[0] * INFO["frames_per_s"] / 1e6
    assert s["goodput_mbps"] == pytest.approx(rate * (1 - s["frame_error_rate"]), rel=1e-3)


def test_samples_lost_by_the_pc_are_not_counted_against_the_link():
    times = np.arange(0, 100, 1 / INFO["frames_per_s"])
    times = times[(times < 40) | (times >= 40.03)]
    s = record.link_statistics(frames_at(times), 0, 100, INFO, overruns=[(40.0, 0.03)])
    assert s["outages"]["count"] == 0 and s["frame_error_rate"] < 1e-4
    assert record.link_statistics(frames_at(times), 0, 100, INFO)["outages"]["count"] == 1


def test_tail_copies_only_whole_new_records_and_notices_a_restart(tmp_path):
    source, target = tmp_path / "log.bin", tmp_path / "copy.bin"
    source.write_bytes(b"old!" * 5 + b"pa")                       # the sixth record is half written
    tail = record.Tail([(source, target, 4)])
    with open(source, "ab") as f:
        f.write(b"rtNEW1NE")
    tail.pump()
    target_now = target.read_bytes()
    with open(source, "ab") as f:
        f.write(b"W2")
    tail.pump()
    assert target_now == b"partNEW1" and target.read_bytes() == b"partNEW1NEW2"
    source.write_bytes(b"new")
    tail.pump()
    assert "restarted" in tail.problem


class FakeModem(threading.Thread):
    """Writes the modem's logs in real time: quality falls by 2 dB per dB of light, 30 ms after the light."""

    def __init__(self, folder, light):
        super().__init__(daemon=True)
        self.folder, self.light, self.halt = folder, light, threading.Event()
        (folder / "modem_info.json").write_text(json.dumps({**INFO, "pid": os.getpid()}))
        for name in ("evm_log.bin", "rf_power.bin", "qam_log.bin", "channel_log.bin", "overruns.bin"):
            (folder / name).write_bytes(b"")

    def run(self):
        logs = {n: open(self.folder / n, "ab", buffering=0) for n in ("evm_log.bin", "rf_power.bin", "qam_log.bin", "channel_log.bin")}
        start, sent, rows = time.time(), 0, 0
        while not self.halt.wait(0.01):
            now = time.time()
            due = int((now - start) * 909)
            for k in range(sent, due):
                level = max(self.light(), 1e-3)
                logs["evm_log.bin"].write(struct.pack("<QfIqf", k, 100 * 10 ** (-(25 + 20 * np.log10(level)) / 20), 8, int(now * 1e6), 0.0))
                if k % 1000 == 0:
                    logs["qam_log.bin"].write(struct.pack("<IQ", record.QAM_DELIMITER, k) + np.ones(21504, "<c8").tobytes())
                    logs["channel_log.bin"].write(struct.pack("<qfI", int(now * 1e6), 45.0, 2048) + np.zeros(2048, "<f4").tobytes())
            sent = due
            ms = int((now - start) * 1000)
            block = np.empty(ms - rows, record.POWER_TYPE)
            block["index"], block["epoch_us"], block["power"], block["gain_db"] = np.arange(rows, ms), now * 1e6, 1e-3 * self.light() ** 2, 45
            logs["rf_power.bin"].write(block.tobytes())
            rows = ms


def test_a_whole_run_is_played_recorded_and_saved(sim, tmp_path, monkeypatch, capsys):
    results, recordings = tmp_path / "Results", tmp_path / "recordings"
    results.mkdir()
    monkeypatch.setattr(record, "RESULTS", results)
    monkeypatch.setattr(record, "RECORDINGS", recordings)
    monkeypatch.setattr(record, "STEP_VOLTS", (0.0, 1.0, 2.0, 3.0, 4.0, 5.0))
    monkeypatch.setattr(record, "STEP_SETTLE_S", 0.2)
    n = 12_000
    h = 1 + 0.3 * np.sin(2 * np.pi * 1.5 * np.arange(n) / 1000)
    trace = tmp_path / "t.csv"
    trace.write_text("t_s,h,sum_v,flagged\n" + "".join(f"{i / 1000:.3f},{v:.6f},{v:.5f},0\n" for i, v in enumerate(h)))
    trace.with_suffix(".json").write_text("{}")
    cal = tmp_path / "cal.csv"
    volts = np.linspace(0, 5, 11)
    cal.write_text('# {"unit": "monitor_v", "monitor_dark_v": 0.0}\nvoltage_v,code,power,monitor_v\n'
                   + "".join(f"{v:.3f},0,{2 * 10 ** (-v / 3):.6f},\n" for v in volts))
    board = sim()
    modem = FakeModem(results, lambda: 1.0)
    modem.start()
    time.sleep(0.3)
    try:
        cli.main(["--port", board.port, "record", str(trace), "--cal", str(cal), "--mean-power", "0.5",
                  "--keep-calibration", "--step-s", "0.8", "--report-s", "5", "--note", "test"])
    finally:
        modem.halt.set()
        modem.join()
    (folder,) = recordings.iterdir()
    summary = json.loads((folder / "summary.json").read_text())
    assert summary["accepted"], summary["problems"]
    assert summary["note"] == "test" and summary["board_report"]["played"] == n
    assert summary["results"]["link"]["frame_error_rate"] < 0.05
    assert len(summary["results"]["steps_before"]) == len(summary["results"]["steps_after"]) == 6
    h5py = pytest.importorskip("h5py")
    with h5py.File(folder / "run.h5", "r") as f:
        assert f["drive/time"].shape == f["drive/dac_code"].shape == (n,)
        assert np.diff(f["drive/time"][...]).mean() == pytest.approx(1e-3, rel=1e-2)
        assert f["frames/mcs"].shape[0] > 10_000 and f["constellation/symbols"].shape[1] == record.KEEP_SYMBOLS
    assert (folder / "summary.png").exists() and not list(folder.glob("*.part"))


def test_calibration_error_is_measured_at_the_staircase():
    volts = np.linspace(0, 5, 11)
    cal = drive.Calibration(volts, 1.5 * 10 ** (-volts / 3), "monitor_v", {"monitor_dark_v": 0.01})
    steps = [{"drive_v": v, "a0_v": 0.01 + 1.5 * 10 ** (-v / 3)} for v in (0.0, 1.0, 2.0, 3.0, 4.0)]
    assert record.calibration_error_db(steps, cal) == pytest.approx(0, abs=1e-6)
    for s in steps:
        s["a0_v"] = 0.01 + (s["a0_v"] - 0.01) * 10 ** 0.1
    assert record.calibration_error_db(steps, cal) == pytest.approx(1.0, abs=1e-6)


def test_recording_refuses_without_a_running_modem(tmp_path, monkeypatch):
    monkeypatch.setattr(record, "RESULTS", tmp_path)
    with pytest.raises(ValueError, match="not running"):
        record.running_modem()
