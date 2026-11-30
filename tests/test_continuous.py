"""Continuous recording: the stream is filtered and cut into back-to-back blocks with no gaps."""
import threading
import time

import numpy as np
import pytest
from hantek6254bc.device import StreamChunk, wire_to_volts

from oclab.acquisition import BlockAssembler, HardwareSource
from oclab.config import Settings
from oclab.decimation import StreamDecimator, any_in_window, decimate, stream_plan, to_codes
from oclab.service import Recorder

RATE = 25_000


def settings(**scope):
    s = Settings(mode="demo")
    for key, value in scope.items():
        setattr(s.scope, key, value)
    s.validate()
    return s


def stream_raw(frames, seed=0):
    """A noisy multi-tone test signal as (4, frames) wire codes."""
    rng = np.random.default_rng(seed)
    t = np.arange(frames) / RATE
    volts = np.stack([0.5 * np.sin(2 * np.pi * 3 * t), 0.3 * np.cos(2 * np.pi * 180 * t),
                      2 + 0.4 * np.sin(2 * np.pi * 37 * t), np.zeros(frames)]) + rng.normal(0, 0.05, (4, frames))
    return np.clip(np.rint((volts * 31 + 128) * 200 / 256 + 28), 28, 228).astype(np.uint8)


def chunks_of(raw, rng, start_ns=1_800_000_000_000_000_000, first=0):
    """Split a stream into driver-like chunks of random size with consistent host timing."""
    edges = [0]
    while edges[-1] < raw.shape[1]:
        edges.append(min(raw.shape[1], edges[-1] + 128 * int(rng.integers(1, 12))))
    for a, b in zip(edges, edges[1:]):
        latency = int(rng.uniform(0.2e6, 3e6))  # USB latency only ever makes host_ns late
        yield StreamChunk(raw=raw[:, a:b], first_frame=first + a, lost_frames=0,
                          host_ns=start_ns + round((first + b) * 1e9 / RATE) + latency,
                          host_frame=first + b, backlog_bytes=0, sample_rate=RATE)


@pytest.mark.parametrize("factor", [1, 10, 25])
def test_stream_decimator_matches_filtering_the_whole_stream(factor):
    rng = np.random.default_rng(factor)
    values = rng.normal(size=(4, 20_000))
    flags = rng.random((2, 20_000)) < 0.001
    d = StreamDecimator(factor)
    parts, part_flags, at = [], [], 0
    while at < values.shape[1]:
        n = int(rng.integers(1, 900))
        out, f = d.push(values[:, at:at + n], flags[:, at:at + n])
        parts.append(out); part_flags.append(f); at += n
    whole = decimate(values, factor)
    assert np.allclose(np.concatenate(parts, axis=1), whole, rtol=0, atol=1e-12)
    expected_flags = np.stack([any_in_window(row, factor) for row in flags])
    assert np.array_equal(np.concatenate(part_flags, axis=1), expected_flags)


def test_blocks_tile_the_stream_exactly():
    s = settings(store_rate_hz=1000, block_s=1.0)
    p = stream_plan(RATE, 1000, 1.0)
    raw = stream_raw(RATE * 7 + 3000)
    assembler = BlockAssembler(s)
    blocks = [b for chunk in chunks_of(raw, np.random.default_rng(1)) for b in assembler.push(chunk, epoch=1)]
    # 7.12 s of stream holds 7 whole blocks after the 18 ms filter delay.
    assert len(blocks) == 7
    assert [b.extra["block_index"] for b in blocks] == list(range(7))
    assert [b.extra["contiguous"] for b in blocks] == [False] + [True] * 6
    assert {b.extra["segment"] for b in blocks} == {1} and blocks[0].extra["gap_before_s"] is None
    # Full-rate statistics windows are exactly consecutive: every scope sample used once.
    for k, b in enumerate(blocks):
        lo = p["delay_samples"] + k * p["block_frames"]
        assert b.extra["first_scope_frame"] == lo
        assert np.array_equal(b.capture.raw, raw[:, lo:lo + p["block_frames"]])
        assert b.stored["codes"].shape == (4, 1000) and b.stored["t0_s"] == 0.0
    # The stored series, block after block, is the whole stream filtered in one go.
    joined = np.concatenate([b.stored["codes"] for b in blocks], axis=1)
    whole = to_codes(decimate(wire_to_volts(raw, s.scope.volts_per_div), p["factor"]), s.scope.volts_per_div)
    assert np.array_equal(joined, whole[:, :joined.shape[1]])
    # Each block starts where the previous one ended. The samples are exactly back to back;
    # the host-clock label can shift by the USB latency spread as the clock estimate improves.
    for a, b in zip(blocks, blocks[1:]):
        assert b.started_ns - a.received_ns == pytest.approx(0, abs=1e6)
        assert b.started_ns - a.started_ns == pytest.approx(1e9, abs=1e6)
    assert blocks[0].received_ns - blocks[0].started_ns == pytest.approx(1e9, abs=1)


def test_lost_frames_start_a_new_segment_and_record_the_gap():
    s = settings(store_rate_hz=1000, block_s=0.5)
    raw = stream_raw(RATE * 6)
    rng = np.random.default_rng(2)
    assembler = BlockAssembler(s)
    first, second = raw[:, :RATE * 3], raw[:, RATE * 3:]
    lost = 16_384
    blocks = [b for c in chunks_of(first, rng) for b in assembler.push(c, 1)]
    after = [b for c in chunks_of(second[:, lost:], rng, first=RATE * 3 + lost) for b in assembler.push(c, 1)]
    assert all(b.extra["segment"] == 1 for b in blocks) and all(b.extra["segment"] == 2 for b in after)
    assert after[0].extra["block_index"] == 0 and not after[0].extra["contiguous"]
    # The gap is the lost scope time plus the parts of the two segments too close to the
    # break to be fully filtered: never zero, never hidden.
    assert after[0].extra["gap_before_s"] >= lost / RATE
    assert assembler.lost_frames == lost
    # A reopened scope (new epoch, frames counted from 0 again) is also a new segment.
    again = [b for c in chunks_of(raw[:, :RATE * 2], rng, start_ns=1_800_000_100_000_000_000) for b in assembler.push(c, 2)]
    assert again[0].extra["segment"] == 3 and again[0].extra["stream_epoch"] == 2
    assert again[0].extra["gap_before_s"] > 0


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for recorder")


def test_recorder_saves_back_to_back_blocks_and_rides_out_a_slow_disk(tmp_path, monkeypatch):
    s = Settings(mode="demo", data_dir=str(tmp_path), retry_interval_s=0.1, minimum_free_disk_mb=0)
    s.scope.block_s = 0.2
    recorder = Recorder(s)
    original = recorder.store.save
    stalled = threading.Event()

    def save(*args):
        if not stalled.is_set():
            stalled.set()
            time.sleep(1.5)  # A slow disk: the scope must keep being read meanwhile
        return original(*args)
    monkeypatch.setattr(recorder.store, "save", save)
    recorder.start()
    try:
        wait_for(lambda: recorder.session_id and recorder.store.session(recorder.session_id)["capture_count"] >= 15)
    finally:
        recorder.stop()
    rows = recorder.store.history(limit=1000)
    assert len({r["session_id"] for r in rows}) == 1
    assert [r["block_index"] for r in rows] == list(range(len(rows)))  # No gap, despite the stall
    assert all(r["segment"] == rows[0]["segment"] for r in rows)
    steps = np.diff([r["host_started_ns"] for r in rows]) / 1e9
    assert np.allclose(steps, 0.2, atol=0.002)
    assert all(r["stored_samples"] == 200 and r["sample_count"] == 5000 for r in rows)
    assert rows[-1]["since_previous_start_s"] == pytest.approx(0.2, abs=0.002)
    assert recorder.reader.dropped_frames == 0


def test_hardware_source_streams_from_a_calibrated_scope(monkeypatch):
    opened = []

    class Scope:
        _position_calibration = (1,)
        _scale_calibration = (1,)

        @classmethod
        def open(cls, config, bus, address):
            opened.append(config)
            return cls()

        def stream(self):
            yield "chunk"

        def close(self):
            pass
    monkeypatch.setattr("oclab.acquisition.Hantek6254BC", Scope)
    source = HardwareSource(Settings())
    assert list(source.stream()) == ["chunk"] and len(opened) == 1


def test_settings_refuse_rates_that_cannot_stream():
    s = Settings()
    s.scope.sample_rate = 125_000
    with pytest.raises(ValueError, match="Continuous recording"):
        s.validate()
    s = Settings()
    s.scope.block_s = 0.0123
    with pytest.raises(ValueError, match="block_s"):
        s.validate()


def test_a_suspend_the_driver_cannot_see_is_never_joined_over():
    """The PC sleeps for 87 s; the driver's monotonic clock stops, so it hands over the next
    samples as if nothing happened. The boot clock and the wall clock both moved on."""
    s = settings(store_rate_hz=1000, block_s=1.0)
    raw = stream_raw(RATE * 6)
    rng = np.random.default_rng(3)
    assembler = BlockAssembler(s)
    boot0, wall0, sleep_s = 5_000_000_000_000, 1_800_000_000_000_000_000, 87
    blocks = []
    for c in chunks_of(raw, rng, start_ns=wall0):
        end = c.first_frame + c.raw.shape[1]
        asleep = sleep_s * 10**9 if end > RATE * 3 else 0
        c = StreamChunk(raw=c.raw, first_frame=c.first_frame, lost_frames=0, host_ns=c.host_ns + asleep,
                        host_frame=c.host_frame, backlog_bytes=0, sample_rate=RATE)
        blocks += assembler.push(c, 1, boot_ns=boot0 + round(end * 1e9 / RATE) + 2_000_000 + asleep)
    segments = [b.extra["segment"] for b in blocks]
    assert segments[0] == 1 and segments[-1] == 2
    resumed = blocks[segments.index(2)]
    assert resumed.extra["block_index"] == 0 and not resumed.extra["contiguous"]
    # Time not covered by saved blocks: the sleep, plus the unfinished block it interrupted.
    assert sleep_s <= resumed.extra["gap_before_s"] <= sleep_s + 1.05
    assert assembler.missing_time_s == pytest.approx(sleep_s, abs=0.01)


def test_jittery_arrival_alone_does_not_split_the_recording():
    s = settings(store_rate_hz=1000, block_s=1.0)
    raw = stream_raw(RATE * 6)
    rng = np.random.default_rng(4)
    assembler = BlockAssembler(s)
    blocks = []
    for c in chunks_of(raw, rng):
        end = c.first_frame + c.raw.shape[1]
        late = int(rng.uniform(0, 0.45e9))  # Reader delays up to the driver's 0.49 s limit
        blocks += assembler.push(c, 1, boot_ns=10**12 + round(end * 1e9 / RATE) + late)
    assert {b.extra["segment"] for b in blocks} == {1} and assembler.missing_time_s == 0


def test_sleep_inhibitor_is_held_while_recording(monkeypatch):
    from oclab.service import SleepInhibitor
    calls = []

    class Process:
        stdin = type("Pipe", (), {"close": lambda self: calls.append("released")})()

        def __init__(self, args, **kwargs):
            calls.append(args)
            self.returncode = None

        def wait(self, timeout=None):
            if "released" not in calls:
                raise __import__("subprocess").TimeoutExpired("systemd-inhibit", timeout)
            self.returncode = 0

        def poll(self):
            return self.returncode
    monkeypatch.setattr("oclab.service.shutil.which", lambda name: "/usr/bin/systemd-inhibit")
    monkeypatch.setattr("oclab.service.subprocess.Popen", Process)
    inhibitor = SleepInhibitor()
    inhibitor.start()
    assert inhibitor.active and "--what=sleep:idle" in calls[0] and "--mode=block" in calls[0]
    inhibitor.stop()
    assert not inhibitor.active and calls[-1] == "released"
