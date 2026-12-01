from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
import logging
import queue
import threading
import time
import uuid

import numpy as np
from hantek6254bc import Capture, Hantek6254BC, StreamChunk, wire_to_volts

from .config import Settings
from .decimation import any_in_window, decimate, plan, stream_plan, to_codes

logger = logging.getLogger(__name__)
CALIBRATION_ATTEMPTS = 5
STREAM_QUEUE_BLOCKS = 600   # Seconds of finished blocks held in PC memory if analysis or saving stalls
STREAM_TIMEOUT_S = 10.0     # No block for this long means the stream has stalled


class CalibrationUnavailable(RuntimeError):
    pass


def calibrated(scope, volts_per_div) -> bool:
    """True when the unit's zero-level table loaded and gives a value for every channel's range."""
    if getattr(scope, "_position_calibration", None) is None:
        return False
    per_channel = getattr(scope, "_position_pwm", None)  # None per channel means the driver used its fallback
    return per_channel is None or all(per_channel(ch, vdiv) is not None for ch, vdiv in enumerate(volts_per_div))


class HardwareSource:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.scope = None

    def open(self):
        """Open the scope, insisting that its own zero-level calibration loaded.

        The driver reads per-unit zero-level (position) and gain tables from the
        scope's EEPROM over USB. If that read fails it silently uses generic
        values, which on this unit shifts every channel by about +40 ADC codes
        (+1.2 V at 1 V/div) and puts a centred beam in the top-right corner.
        Reopen until the table loads; never record with the fallback.
        """
        s = self.settings.scope
        for attempt in range(1, CALIBRATION_ATTEMPTS + 1):
            scope = Hantek6254BC.open(s.driver_config(), bus=s.bus, address=s.address)
            if calibrated(scope, s.volts_per_div):
                if getattr(scope, "_scale_calibration", None) is None:
                    logger.warning("Scope gain calibration table did not load; voltages use nominal gain")
                if attempt > 1:
                    logger.info("Scope zero-level calibration loaded on attempt %d", attempt)
                return scope
            logger.warning("Scope zero-level calibration did not load (attempt %d of %d); reopening",
                           attempt, CALIBRATION_ATTEMPTS)
            scope.close()
            time.sleep(0.5)
        raise CalibrationUnavailable("The oscilloscope's zero-level calibration could not be read, "
                                     "so readings would carry a false offset")

    def capture(self) -> Capture:
        if self.scope is None:
            self.scope = self.open()
        return self.scope.capture()

    def close(self):
        if self.scope is not None:
            try:
                self.scope.close()
            finally:
                self.scope = None


class DemoSource:
    """Synthetic waveforms; never selected automatically on hardware errors."""

    TRANSFER_S = 0.03  # Simulated USB transfer and re-arm gap between bursts

    def __init__(self, settings: Settings):
        self.settings = settings
        self.rng = np.random.default_rng()
        self.started = time.monotonic()

    def capture(self) -> Capture:
        s = self.settings.scope
        # Take as long as a real scope: record the burst, then transfer it.
        time.sleep(s.depth / s.sample_rate + self.TRANSFER_S)
        t = np.arange(s.depth, dtype=float) / s.sample_rate
        raw = demo_raw(time.monotonic() - self.started + t, s, self.rng)
        # Use the same quantisation as the real driver's voltage conversion.
        volts = wire_to_volts(raw, s.volts_per_div)
        return Capture(time_s=t, volts=volts, raw=raw, sample_rate=s.sample_rate)

    def close(self):
        pass


def demo_raw(phase, scope, rng) -> np.ndarray:
    """Synthetic (4, n) wire codes of a wandering, fading beam at the given times (s)."""
    n = len(phase)
    total = 1.7 + 0.16 * np.sin(phase * 0.63) + rng.normal(0, 0.018, n)
    x = total * (0.09 * np.sin(phase * 0.7) + 0.025 * np.sin(phase * 2.6))
    y = total * (0.065 * np.cos(phase * 0.93) + 0.02 * np.sin(phase * 3.2))
    volts = rng.normal(0, 0.008, (4, n))
    for channel, values in ((scope.x_channel, x), (scope.y_channel, y), (scope.sum_channel, total)):
        volts[channel - 1] += values
    scale = np.array(scope.volts_per_div)[:, None]
    return np.clip(np.rint((volts / scale * 31 + 128) * 200 / 256 + 28), 28, 228).astype(np.uint8)


def demo_chunks(settings: Settings, poll_interval: float = 0.02):
    """Synthetic driver StreamChunks in real time: one continuous signal, like ROLL mode."""
    s = settings.scope
    rng = np.random.default_rng()
    started = time.monotonic()
    sent = 0
    while True:
        time.sleep(poll_interval)
        written = int((time.monotonic() - started) * s.sample_rate)
        n = (written - sent) // 128 * 128
        if n:
            raw = demo_raw((sent + np.arange(n)) / s.sample_rate, s, rng)
            yield StreamChunk(raw=raw, first_frame=sent, lost_frames=0, host_ns=time.time_ns(), host_frame=written,
                              backlog_bytes=(written - sent) * 4, sample_rate=s.sample_rate)
            sent += n


@dataclass
class StreamBlock:
    """One second of a continuous stream: scope samples [index x rate, (index + 1) x rate).

    raw_ext also holds `context` samples from each neighbouring block so the
    anti-alias filter needs no edge trimming; `raw`/`volts` are the block itself.
    """
    raw_ext: np.ndarray        # (4, rate + 2 x context) wire codes
    context: int
    sample_rate: int
    volts_per_div: tuple
    stream_id: str
    index: int                 # Block number on the scope clock since the stream started
    started_ns: int            # UTC of sample 0: stream start (host clock) + index seconds of scope clock
    host_offset_ns: int        # Host-clock time of sample 0 minus started_ns (scope vs host clock drift)
    received_ns: int           # Host UTC when the block was complete
    lost_frames: int           # Scope samples the driver reported lost since the previous block
    backlog_max: float         # Fullest the scope's memory got while this block arrived (1 = overflowing)
    queued: int = 0            # Finished blocks waiting in PC memory when this one was taken

    @cached_property
    def volts_ext(self) -> np.ndarray:
        return wire_to_volts(self.raw_ext, self.volts_per_div)

    @property
    def raw(self) -> np.ndarray:
        return self.raw_ext[:, self.context:self.context + self.sample_rate]

    @property
    def volts(self) -> np.ndarray:
        return self.volts_ext[:, self.context:self.context + self.sample_rate]

    @cached_property
    def time_s(self) -> np.ndarray:
        return np.arange(self.sample_rate) / self.sample_rate


class BlockAssembler:
    """Cuts a stream of driver chunks into whole, contiguous 1 s blocks with filter context.

    A block is emitted only if every sample from `context` before it to `context`
    after it arrived without a break, so it never contains a joined gap. Lost
    samples therefore cost whole blocks, which the block numbers make visible.
    """

    def __init__(self, sample_rate: int, context: int, volts_per_div, stream_id: str | None = None):
        self.rate, self.context, self.volts_per_div = sample_rate, context, tuple(volts_per_div)
        self.stream_id = stream_id or uuid.uuid4().hex[:12]
        self.buffer = np.empty((4, 0), dtype=np.uint8)
        self.start = None           # Scope frame of buffer[:, 0]
        self.next_index = 0
        self.utc0_ns = None         # Host UTC of stream frame 0
        self.lost = 0
        self.backlog = 0

    def add(self, chunk: StreamChunk) -> list[StreamBlock]:
        if self.utc0_ns is None:
            self.utc0_ns = chunk.host_ns - round(chunk.host_frame * 1e9 / self.rate)
        anchor_ns, anchor_frame = chunk.host_ns, chunk.host_frame
        self.backlog = max(self.backlog, chunk.backlog_bytes)
        end = None if self.start is None else self.start + self.buffer.shape[1]
        if end is not None and chunk.first_frame == end and not chunk.lost_frames:
            self.buffer = np.concatenate([self.buffer, chunk.raw], axis=1)
        else:
            if end is not None:
                self.lost += max(chunk.lost_frames, chunk.first_frame - end)
                logger.error("Scope stream lost %d samples; the blocks around the gap are not saved",
                             max(chunk.lost_frames, chunk.first_frame - end))
            self.buffer, self.start = chunk.raw, chunk.first_frame
        end = self.start + self.buffer.shape[1]
        blocks = []
        b = max(self.next_index, -(-(self.start + self.context) // self.rate))
        while (b + 1) * self.rate + self.context <= end:
            first = b * self.rate - self.context - self.start
            started_ns = self.utc0_ns + b * 1_000_000_000
            host_ns = anchor_ns + round((b * self.rate - anchor_frame) * 1e9 / self.rate)
            blocks.append(StreamBlock(
                raw_ext=self.buffer[:, first:first + self.rate + 2 * self.context].copy(), context=self.context,
                sample_rate=self.rate, volts_per_div=self.volts_per_div, stream_id=self.stream_id, index=b,
                started_ns=started_ns, host_offset_ns=host_ns - started_ns, received_ns=time.time_ns(),
                lost_frames=self.lost, backlog_max=min(1.0, self.backlog / 65536)))
            self.lost, self.backlog = 0, chunk.backlog_bytes
            b += 1
        self.next_index = b
        keep = min(b * self.rate - self.context - self.start, self.buffer.shape[1])
        if keep > 0:
            self.buffer, self.start = self.buffer[:, keep:], self.start + keep
        return blocks


class StreamingSource:
    """Gapless acquisition: a reader thread follows the scope stream and queues 1 s blocks.

    The reader thread only does USB reads and block assembly, so the scope's
    0.655 s memory is emptied every ~20 ms whatever the recorder is doing;
    analysis and saving work through the queue, which holds up to
    STREAM_QUEUE_BLOCKS seconds in PC memory before anything is dropped.
    capture() returns the next block, so the recorder loop is the same as for bursts.
    """

    def __init__(self, settings: Settings, open_stream=None):
        self.settings = settings
        self.open_stream = open_stream or (
            (lambda: (demo_chunks(settings), lambda: None)) if settings.mode == "demo" else self._open_hardware)
        self.plan = stream_plan(settings.scope.sample_rate, settings.scope.store_rate_hz)
        self.thread = None
        self.queue = None
        self.stop = None
        self.error = None
        self.dropped = 0

    def _open_hardware(self):
        scope = HardwareSource(self.settings).open()
        chunks = scope.stream()

        def close():
            try:
                chunks.close()
            finally:
                scope.close()
        return chunks, close

    def _run(self, stop, blocks):
        try:
            chunks, close = self.open_stream()
            try:
                assembler = BlockAssembler(self.settings.scope.sample_rate, self.plan["context"],
                                           self.settings.scope.volts_per_div)
                for chunk in chunks:
                    if stop.is_set():
                        break
                    for block in assembler.add(chunk):
                        try:
                            blocks.put_nowait(block)
                        except queue.Full:
                            self.dropped += 1
                            logger.error("Recorder is %d s behind; dropped block %d", blocks.qsize(), block.index)
            finally:
                close()
        except BaseException as exc:  # Reported to the recorder by capture()
            if not stop.is_set():
                self.error = exc

    def capture(self) -> StreamBlock:
        if self.thread is None:
            self.error, self.stop = None, threading.Event()
            self.queue = queue.Queue(maxsize=STREAM_QUEUE_BLOCKS)
            self.thread = threading.Thread(target=self._run, args=(self.stop, self.queue),
                                           name="oclab-scope-stream", daemon=True)
            self.thread.start()
        deadline = time.monotonic() + STREAM_TIMEOUT_S
        while True:
            try:
                block = self.queue.get(timeout=0.25)
                block.queued = self.queue.qsize()
                return block
            except queue.Empty:
                if self.error is not None:  # Blocks already queued are delivered first
                    raise self.error
                if not self.thread.is_alive() or time.monotonic() > deadline:
                    raise TimeoutError(f"No data from the scope stream for {STREAM_TIMEOUT_S:.0f} s")

    def close(self):
        if self.thread is not None:
            self.stop.set()
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                logger.error("Scope stream thread did not stop within 10 s")
            self.thread = None


def make_source(settings: Settings):
    if settings.scope.acquisition == "stream":
        return StreamingSource(settings)
    return DemoSource(settings) if settings.mode == "demo" else HardwareSource(settings)


def positions(x, y, total, settings: Settings, valid):
    """Per-sample position from probe-corrected X/Y/SUM volts under the configured model."""
    c = settings.calibration
    n = x.shape[-1]
    corrected_sum = total - c.sum_offset_v
    px = x - c.x_offset_v
    py = y - c.y_offset_v
    if c.position_model == "difference_over_sum":
        px = np.divide(px, corrected_sum, out=np.zeros(n), where=valid)
        py = np.divide(py, corrected_sum, out=np.zeros(n), where=valid)
    unit = "ratio" if c.position_model == "difference_over_sum" else "V"
    if c.x_scale_mm is not None:
        px, py = px * c.x_scale_mm, py * c.y_scale_mm
        unit = "mm"
    return px, py, unit


def saturated(x, y, total, calibration):
    """Samples where the detector itself is at its output limit (not the scope's ADC rails)."""
    limit = calibration.saturation_v
    if limit is None:
        return np.zeros(x.shape, dtype=bool)
    return (total > limit) | (np.abs(x) > limit) | (np.abs(y) > limit)


def _decimate(scope_volts, raw, settings: Settings, p: dict) -> tuple[dict, dict]:
    """Anti-alias filter and decimate (4, n) scope samples with the given plan.

    Returns the archived arrays and summary fields computed on the stored
    (band-limited) series, including the scintillation index of SUM.
    """
    s, c = settings.scope, settings.calibration
    volts = decimate(scope_volts, p["factor"])
    indices = np.array([s.x_channel, s.y_channel, s.sum_channel]) - 1
    rails = np.any((raw[indices] <= 28) | (raw[indices] >= 227), axis=0)
    clipped = any_in_window(rails, p["factor"])
    full = scope_volts[indices] * np.asarray(s.probe_factors)[indices, None]
    detector_limit = any_in_window(saturated(*full, c), p["factor"])
    total = volts[indices[2]] * s.probe_factors[indices[2]] - c.sum_offset_v
    valid = (total >= c.minimum_sum_v) & ~clipped & ~detector_limit
    scint = None
    if valid.sum() >= 2 and total[valid].mean() > 0:
        scint = float(np.var(total[valid]) / total[valid].mean() ** 2)
    stored = {"codes": to_codes(volts, s.volts_per_div), "clipped": clipped,
              "store_rate_hz": s.store_rate_hz, "t0_s": p["t0_s"]}
    return stored, {"store_rate_hz": s.store_rate_hz, "stored_samples": int(volts.shape[1]),
                    "bandwidth_hz": p["bandwidth_hz"], "scintillation_index": scint,
                    "stored_valid_fraction": float(valid.mean())}


def decimate_capture(capture: Capture, settings: Settings) -> tuple[dict, dict]:
    """Filter and decimate a burst; (taps - 1) samples at its edges are not stored."""
    s = settings.scope
    return _decimate(capture.volts, capture.raw, settings, plan(s.sample_rate, s.store_rate_hz, s.depth))


def decimate_block(block: StreamBlock, settings: Settings) -> tuple[dict, dict]:
    """Filter and decimate a 1 s stream block to exactly store_rate_hz samples, using its context."""
    s = settings.scope
    p = stream_plan(s.sample_rate, s.store_rate_hz)
    if block.context != p["context"] or block.raw_ext.shape[1] != s.sample_rate + 2 * p["context"]:
        raise ValueError("Stream block does not match the configured filter")
    return _decimate(block.volts_ext, block.raw_ext, settings, p)


def analyse(capture: Capture | StreamBlock, settings: Settings) -> tuple[dict, dict]:
    s, c = settings.scope, settings.calibration
    n = s.sample_rate if isinstance(capture, StreamBlock) else s.depth
    if (capture.volts.shape != (4, n) or capture.raw.shape != (4, n)
            or capture.time_s.shape != (n,) or capture.sample_rate != s.sample_rate
            or not np.isfinite(capture.volts).all() or not np.isfinite(capture.time_s).all()
            or not np.allclose(capture.time_s, np.arange(n) / s.sample_rate, rtol=1e-8, atol=1e-12)):
        raise ValueError("Driver returned an invalid waveform")
    v = capture.volts * np.asarray(s.probe_factors)[:, None]
    indices = np.array([s.x_channel, s.y_channel, s.sum_channel]) - 1
    unused = ({0, 1, 2, 3} - set(indices.tolist())).pop()
    x, y, total = v[indices]
    corrected_sum = total - c.sum_offset_v
    # These are the upstream driver's wire-code rails (nominal codes 0/255).
    clipped = np.any((capture.raw[indices] <= 28) | (capture.raw[indices] >= 227), axis=0)
    over = saturated(x, y, total, c)
    valid = (corrected_sum >= c.minimum_sum_v) & ~clipped & ~over
    px, py, unit = positions(x, y, total, settings, valid)

    def mean(a):
        return float(np.mean(a[valid])) if valid.any() else None

    summary = {
        "sample_count": n, "sample_rate_hz": capture.sample_rate,
        "burst_duration_s": n / capture.sample_rate,
        "x_mean_v": float(x.mean()), "y_mean_v": float(y.mean()), "sum_mean_v": float(total.mean()),
        "x_std_v": float(x.std()), "y_std_v": float(y.std()), "sum_std_v": float(total.std()),
        "position_x": mean(px), "position_y": mean(py), "position_unit": unit,
        "wander_rms": float(np.sqrt(np.var(px[valid]) + np.var(py[valid]))) if valid.any() else None,
        "valid_fraction": float(valid.mean()), "clipped_fraction": float(clipped.mean()),
        "saturated_fraction": float(over.mean()),
        # The channel not mapped to X/Y/SUM; when left unconnected it should read 0 V, so a
        # non-zero mean reveals a scope zero-level offset shared by every channel.
        "unused_channel": unused + 1, "unused_channel_mean_v": float(v[unused].mean()),
        "low_sum_fraction": float((corrected_sum < c.minimum_sum_v).mean()),
    }
    # Only the browser preview is reduced. The archive retains every sample.
    step = max(1, int(np.ceil(n / 256)))
    pick = np.arange(0, n, step)
    preview = {
        "time_s": capture.time_s[pick].tolist(),
        "x_v": x[pick].tolist(), "y_v": y[pick].tolist(), "sum_v": total[pick].tolist(),
        "position_x": [float(px[i]) if valid[i] else None for i in pick],
        "position_y": [float(py[i]) if valid[i] else None for i in pick],
    }
    return summary, preview
