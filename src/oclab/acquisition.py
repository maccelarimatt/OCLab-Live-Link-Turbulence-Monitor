from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import time
import numpy as np
from hantek6254bc import Capture, Hantek6254BC
# Imported from the module: the driver's packaged __init__ may not re-export these.
from hantek6254bc.device import StreamChunk, wire_to_volts

from .config import Settings
from .decimation import StreamDecimator, any_in_window, decimate, plan, stream_plan, to_codes

logger = logging.getLogger(__name__)
CALIBRATION_ATTEMPTS = 5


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

    def stream(self):
        """Start continuous ROLL-mode acquisition; yields StreamChunks until closed.

        The scope keeps sampling while each chunk is read out, so there is no pause for
        transfer. The caller must keep reading (well within the scope's 0.655 s memory);
        anything it misses is reported in StreamChunk.lost_frames, never joined over.
        """
        if self.scope is None:
            self.scope = self.open()
        return self.scope.stream()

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

    POLL_S = 0.02     # Chunk interval of the simulated stream, as the real driver polls

    def _raw(self, phase: np.ndarray) -> np.ndarray:
        """Synthetic wire codes (4, n) for the given times in seconds."""
        s = self.settings.scope
        n = len(phase)
        total = 1.7 + 0.16 * np.sin(phase * 0.63) + self.rng.normal(0, 0.018, n)
        x = total * (0.09 * np.sin(phase * 0.7) + 0.025 * np.sin(phase * 2.6))
        y = total * (0.065 * np.cos(phase * 0.93) + 0.02 * np.sin(phase * 3.2))
        volts = self.rng.normal(0, 0.008, (4, n))
        for channel, values in ((s.x_channel, x), (s.y_channel, y), (s.sum_channel, total)):
            volts[channel - 1] += values
        scale = np.array(s.volts_per_div)[:, None]
        return np.clip(np.rint((volts / scale * 31 + 128) * 200 / 256 + 28), 28, 228).astype(np.uint8)

    def capture(self) -> Capture:
        s = self.settings.scope
        # Take as long as a real scope: record the burst, then transfer it.
        time.sleep(s.depth / s.sample_rate + self.TRANSFER_S)
        t = np.arange(s.depth, dtype=float) / s.sample_rate
        raw = self._raw(time.monotonic() - self.started + t)
        # Use the same quantisation as the real driver's voltage conversion.
        return Capture(time_s=t, volts=wire_to_volts(raw, s.volts_per_div), raw=raw, sample_rate=s.sample_rate)

    def stream(self):
        """Continuous synthetic stream paced in real time, in the driver's StreamChunk format."""
        rate = self.settings.scope.sample_rate
        started = time.monotonic()
        frame = 0
        while True:
            written = int((time.monotonic() - started) * rate) // 128 * 128
            if written > frame:
                phase = (frame + np.arange(written - frame)) / rate
                yield StreamChunk(raw=self._raw(phase), first_frame=frame, lost_frames=0, host_ns=time.time_ns(),
                                  host_frame=written, backlog_bytes=4 * (written - frame), sample_rate=rate)
                frame = written
            time.sleep(self.POLL_S)

    def close(self):
        pass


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


def decimate_capture(capture: Capture, settings: Settings) -> tuple[dict, dict]:
    """Anti-alias filter and decimate a burst to store_rate_hz.

    Returns the archived arrays and summary fields computed on the stored
    (band-limited) series, including the scintillation index of SUM.
    """
    s, c = settings.scope, settings.calibration
    p = plan(s.sample_rate, s.store_rate_hz, s.depth)
    volts = decimate(capture.volts, p["factor"])
    indices = np.array([s.x_channel, s.y_channel, s.sum_channel]) - 1
    rails = np.any((capture.raw[indices] <= 28) | (capture.raw[indices] >= 227), axis=0)
    clipped = any_in_window(rails, p["factor"])
    full = capture.volts[indices] * np.asarray(s.probe_factors)[indices, None]
    detector_limit = any_in_window(saturated(*full, c), p["factor"])
    return stored_series(volts, clipped, detector_limit, p["t0_s"], p["bandwidth_hz"], settings)


def stored_series(volts, clipped, detector_limit, t0_s, bandwidth_hz, settings: Settings) -> tuple[dict, dict]:
    """Archive arrays and summary fields for a decimated (band-limited) series."""
    s, c = settings.scope, settings.calibration
    sum_index = s.sum_channel - 1
    total = volts[sum_index] * s.probe_factors[sum_index] - c.sum_offset_v
    valid = (total >= c.minimum_sum_v) & ~clipped & ~detector_limit
    scint = None
    if valid.sum() >= 2 and total[valid].mean() > 0:
        scint = float(np.var(total[valid]) / total[valid].mean() ** 2)
    stored = {"codes": to_codes(volts, s.volts_per_div), "clipped": clipped,
              "store_rate_hz": s.store_rate_hz, "t0_s": t0_s}
    return stored, {"store_rate_hz": s.store_rate_hz, "stored_samples": int(volts.shape[1]),
                    "bandwidth_hz": bandwidth_hz, "scintillation_index": scint,
                    "stored_valid_fraction": float(valid.mean())}


@dataclass
class Block:
    """One saved record of the continuous stream: block_s seconds, back to back with its neighbours."""
    capture: Capture     # The scope samples of this block at the full scope rate (for statistics)
    stored: dict         # Decimated archive arrays (codes, clipped, store_rate_hz, t0_s=0)
    extra: dict          # Summary fields from the stored series and the stream bookkeeping
    started_ns: int      # Host UTC of stored sample 0 (scope sample clock mapped to the host clock)
    received_ns: int     # Host UTC of the end of the block (= start of the next contiguous block)


class BlockAssembler:
    """Turns StreamChunks into contiguous blocks of exactly block_s seconds.

    The anti-alias filter runs continuously across chunks and blocks, so block k+1's first
    stored sample follows block k's last by exactly one stored-sample interval. A new
    *segment* starts only at a real discontinuity: the scope was reopened (new epoch) or
    frames were lost; the first block of a segment carries gap_before_s.
    """
    ANCHORS = 3000  # About 60 s of driver clock anchors
    MISSING_TIME_S = 1.0  # More host time than scope samples by this much means samples are missing

    def __init__(self, settings: Settings):
        self.settings = settings
        s = settings.scope
        self.plan = stream_plan(s.sample_rate, s.store_rate_hz, s.block_s)
        self.indices = np.array([s.x_channel, s.y_channel, s.sum_channel]) - 1
        self.probe = np.asarray(s.probe_factors, dtype=float)
        self.epoch = None
        self.segment = 0
        self.last_end_ns = None
        self.lost_frames = 0       # Total frames lost at discontinuities within an epoch
        self.anchors = deque(maxlen=self.ANCHORS)
        self.boot_base = None      # Smallest (boot-clock arrival - scope time) seen; see push()
        self.missing_time_s = 0.0  # Host time with no scope samples (PC suspended), detected via the boot clock
        self._new_segment(None)

    def _new_segment(self, first_frame):
        self.decimator = StreamDecimator(self.plan["factor"])
        self.raw = np.zeros((4, 0), dtype=np.uint8)
        self.raw_start = first_frame      # Stream frame of self.raw[:, 0]
        self.segment_start = first_frame  # Stream frame that is decimator input 0
        self.out = np.zeros((4, 0))
        self.out_flags = np.zeros((2, 0), dtype=bool)
        self.out_start = 0                # Segment output index of self.out[:, 0]
        self.block_index = 0
        self.expected_frame = first_frame

    def frame_ns(self, frame: int) -> int:
        """Host UTC (ns) of a stream frame: the scope's sample clock tied to the host clock.

        Each chunk gives (host_ns, host_frame); USB latency only ever makes host_ns late, so
        the smallest offset over the last minute is the best estimate and drifts with the clock.
        """
        offset = min(self.anchors)
        return int(round(offset + frame * 1e9 / self.settings.scope.sample_rate))

    def push(self, chunk: StreamChunk, epoch: int, boot_ns: int | None = None) -> list[Block]:
        """Add one chunk. boot_ns is CLOCK_BOOTTIME when the reader received it: unlike the
        monotonic clock the driver uses, it keeps counting while the PC is suspended."""
        rate = self.settings.scope.sample_rate
        end_frame = chunk.first_frame + chunk.raw.shape[1]
        missing = 0.0
        if boot_ns is not None and epoch == self.epoch and self.boot_base is not None:
            # Arrival time minus scope time is constant plus a small reading latency. If it jumps,
            # time passed that the scope samples do not account for (e.g. the PC was suspended
            # and the driver could not tell): never join across that.
            missing = (boot_ns - end_frame * 1e9 / rate - self.boot_base) / 1e9
        if epoch != self.epoch:
            self.epoch = epoch
            self.anchors.clear()
            self.boot_base = None
            self.segment += 1
            self._new_segment(chunk.first_frame)
        elif missing > self.MISSING_TIME_S:
            logger.warning("Stream discontinuity: %.1f s passed without scope samples (PC suspended?)", missing)
            self.missing_time_s += missing
            self.anchors.clear()
            self.boot_base = None
            self.segment += 1
            self._new_segment(chunk.first_frame)
        elif chunk.first_frame != self.expected_frame:
            self.lost_frames += chunk.first_frame - self.expected_frame
            logger.warning("Stream discontinuity: %d scope samples lost before frame %d",
                           chunk.first_frame - self.expected_frame, chunk.first_frame)
            self.segment += 1
            self._new_segment(chunk.first_frame)
        self.anchors.append(chunk.host_ns - chunk.host_frame * 1e9 / rate)
        if boot_ns is not None:
            offset = boot_ns - end_frame * 1e9 / rate
            self.boot_base = offset if self.boot_base is None else min(self.boot_base, offset)
        raw = chunk.raw
        n = raw.shape[1]
        self.expected_frame = chunk.first_frame + n
        s, c = self.settings.scope, self.settings.calibration
        volts = wire_to_volts(raw, s.volts_per_div)
        rails = np.any((raw[self.indices] <= 28) | (raw[self.indices] >= 227), axis=0)
        over = saturated(*(volts[self.indices] * self.probe[self.indices, None]), c)
        out, flags = self.decimator.push(volts, np.stack([rails, over]))
        self.out = np.concatenate([self.out, out], axis=1)
        self.out_flags = np.concatenate([self.out_flags, flags], axis=1)
        self.raw = np.concatenate([self.raw, raw], axis=1)
        blocks = []
        p = self.plan
        size, frames = p["block_stored"], p["block_frames"]
        while True:
            k = self.block_index
            out_lo = k * size - self.out_start
            # Stored sample j of the segment is centred on scope frame segment_start + j*factor + delay.
            frame_lo = self.segment_start + p["delay_samples"] + k * frames
            raw_lo = frame_lo - self.raw_start
            if self.out.shape[1] - out_lo < size or self.raw.shape[1] - raw_lo < frames:
                break
            block_raw = self.raw[:, raw_lo:raw_lo + frames]
            series = self.out[:, out_lo:out_lo + size]
            series_flags = self.out_flags[:, out_lo:out_lo + size]
            started_ns, received_ns = self.frame_ns(frame_lo), self.frame_ns(frame_lo + frames)
            stored, extra = stored_series(series, series_flags[0], series_flags[1], 0.0, p["bandwidth_hz"], self.settings)
            gap = None
            if k == 0 and self.last_end_ns is not None:
                gap = (started_ns - self.last_end_ns) / 1e9
            extra.update(stream_epoch=self.epoch, segment=self.segment, block_index=k, contiguous=k > 0,
                         gap_before_s=gap, first_scope_frame=int(frame_lo))
            capture = Capture(time_s=np.arange(frames, dtype=float) / rate,
                              volts=wire_to_volts(block_raw, s.volts_per_div), raw=block_raw.copy(), sample_rate=rate)
            blocks.append(Block(capture, stored, extra, started_ns, received_ns))
            self.last_end_ns = received_ns
            self.block_index += 1
            # Keep only what later blocks need.
            self.raw = self.raw[:, raw_lo + frames:]
            self.raw_start = frame_lo + frames
            self.out = self.out[:, out_lo + size:]
            self.out_flags = self.out_flags[:, out_lo + size:]
            self.out_start = (k + 1) * size
        return blocks


def analyse(capture: Capture, settings: Settings) -> tuple[dict, dict]:
    s, c = settings.scope, settings.calibration
    n = capture.raw.shape[1] if capture.raw.ndim == 2 else -1
    if (n < 2 or capture.volts.shape != (4, n) or capture.raw.shape != (4, n)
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
