from __future__ import annotations

from collections import deque
import fcntl
import logging
import queue
import shutil
import subprocess
import threading
import time

from .acquisition import BlockAssembler, CalibrationUnavailable, DemoSource, HardwareSource, analyse
from .config import Settings
from .storage import Store, ns_to_utc
from .weather import WeatherRecorder, unavailable

logger = logging.getLogger(__name__)


class SleepInhibitor:
    """Stop the PC suspending while the recorder runs (a systemd-logind "block" inhibitor).

    A suspend stops the scope stream: the samples during it are lost. The lock is held by a
    child `systemd-inhibit ... cat` that exits, releasing it, as soon as this process ends.
    """

    def __init__(self):
        self.process = None
        self.error = None

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self):
        exe = shutil.which("systemd-inhibit")
        if exe is None:
            self.error = "systemd-inhibit not found"
        else:
            try:
                self.process = subprocess.Popen(
                    [exe, "--what=sleep:idle", "--who=OC Lab recorder", "--why=Continuous laser-link recording",
                     "--mode=block", "cat"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                self.process.wait(timeout=1)  # Exits at once only if the lock was refused
                self.error = self.process.stderr.read().decode(errors="replace").strip() or "refused"
                self.process = None
            except subprocess.TimeoutExpired:
                logger.info("Holding a sleep inhibitor: the PC will not suspend while recording")
                return
            except OSError as exc:
                self.error = str(exc)
        logger.warning("Could not stop the PC from sleeping (%s). Disable automatic suspend in the power "
                       "settings, or a suspend will interrupt the recording.", self.error)

    def stop(self):
        if self.process is not None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=5)
            except Exception:
                self.process.kill()
            self.process = None


class StreamReader:
    """Owns the scope and reads its continuous stream on a dedicated thread.

    It does nothing else: chunks go straight onto a queue, so filtering, statistics and disk
    writes can never delay reading the scope. The scope's memory holds 0.655 s; this thread
    asks for data every 20 ms. If the device fails it reopens it after retry_interval_s and
    starts a new epoch; the gap is recorded by the block assembler, never joined over.
    """
    QUEUE_CHUNKS = 30_000  # About 10 minutes at 50 chunks/s, if processing ever stalls

    def __init__(self, source, stop_event: threading.Event, retry_interval_s: float):
        self.source, self.stop_event, self.retry_interval_s = source, stop_event, retry_interval_s
        self.queue: queue.Queue = queue.Queue(maxsize=self.QUEUE_CHUNKS)
        self.epoch = 0
        self.dropped_frames = 0
        self.thread = threading.Thread(target=self.read, name="oclab-scope-reader", daemon=True)

    def _report(self, kind, message):
        try:
            self.queue.put(("error", kind, message), timeout=1)
        except queue.Full:
            pass

    def read(self):
        try:
            while not self.stop_event.is_set():
                stream = None
                try:
                    stream = self.source.stream()
                    self.epoch += 1
                    for chunk in stream:
                        if self.stop_event.is_set():
                            break
                        # The boot clock keeps counting through a suspend; the driver's monotonic clock does not.
                        boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                        try:
                            self.queue.put_nowait(("chunk", self.epoch, chunk, boot_ns))
                        except queue.Full:
                            # Processing has stalled for minutes. The next queued chunk's frame
                            # number shows the gap, so it is recorded, never hidden.
                            self.dropped_frames += chunk.raw.shape[1]
                    else:
                        raise RuntimeError("Scope stream ended unexpectedly")
                    continue  # Stopping
                except CalibrationUnavailable as exc:
                    logger.error("Scope zero-level calibration unavailable; not recording. Retrying.")
                    self._report("calibration", str(exc))
                except Exception as exc:
                    logger.exception("Scope stream failed; reconnecting")
                    self._report("device", str(exc))
                finally:
                    if stream is not None and hasattr(stream, "close"):
                        try:
                            stream.close()
                        except Exception:
                            logger.exception("Error closing scope stream")
                self.close_source()
                self.stop_event.wait(self.retry_interval_s)
        finally:
            self.close_source()

    def close_source(self):
        try:
            self.source.close()
        except Exception:
            logger.exception("Error closing acquisition source")


class Recorder:
    def __init__(self, settings: Settings, source=None, weather_source=None):
        self.settings = settings
        self.store = Store(settings.data_dir)
        self.source = source or (DemoSource(settings) if settings.mode == "demo" else HardwareSource(settings))
        # Separate thread and state; shares only the store and the process lock.
        self.weather = WeatherRecorder(settings, self.store, weather_source)
        # Whether captures (and weather) are saved; otherwise they are only shown live.
        self.logging = settings.record_on_start
        self.weather.logging = self.logging
        self.seq = 0  # Increments for every published capture, saved or not (live-stream replay)
        self.stop_event = threading.Event()
        self.mutex = threading.Lock()
        self.latest = None
        self.session_id = None
        self.state = "starting"
        self.message = "Connecting to acquisition source"
        self.last_success = None
        self.free_disk_mb = None
        self.thread = None
        self.reader = None
        self.inhibitor = SleepInhibitor()
        self.file_lock = None
        self.recent = deque(maxlen=600)

    def start(self):
        self.file_lock = (self.store.root / ".recorder.lock").open("a")
        try:
            fcntl.flock(self.file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file_lock.close()
            raise RuntimeError("Another recorder is using this data directory. Run exactly one worker.") from exc
        try:
            self.store.recover()
            if self.settings.mode == "hardware" and self.settings.prevent_sleep:
                self.inhibitor.start()
            self.weather.start()
            self.reader = StreamReader(self.source, self.stop_event, self.settings.retry_interval_s)
            self.thread = threading.Thread(target=self.run, name="oclab-recorder", daemon=True)
            self.reader.thread.start()
            self.thread.start()
        except Exception:
            self.stop_event.set()
            self.weather.stop()
            self.file_lock.close()
            raise

    def stop(self):
        self.stop_event.set()
        weather_stopped = self.weather.stop()
        for thread in (self.thread, self.reader.thread if self.reader else None):
            if thread:
                thread.join(timeout=30)
                if thread.is_alive():
                    # Keep the process lock held; systemd will kill a stuck USB operation.
                    logger.error("%s did not stop within 30 seconds", thread.name)
                    return
        self.inhibitor.stop()
        if not weather_stopped:
            return
        if self.file_lock:
            self.file_lock.close()

    def set_status(self, state, message):
        with self.mutex:
            self.state, self.message = state, message

    def set_logging(self, enabled: bool):
        """Switch saving on or off. The capture loop opens/closes the session on its next burst."""
        with self.mutex:
            self.logging = enabled
            if self.state in ("recording", "monitoring"):
                self.state = "recording" if enabled else "monitoring"
                self.message = self.status_message(enabled)
        self.weather.set_logging(enabled)
        logger.info("Data logging %s", "started" if enabled else "stopped")

    def status_message(self, logging):
        if not logging:
            return "Live view only: data logging is off"
        return "Synthetic data is being recorded" if self.settings.mode == "demo" else "Acquiring and saving to disk"

    def snapshot(self):
        with self.mutex:
            age = time.monotonic() - self.last_success if self.last_success is not None else None
            stale = age is None or age > max(5, self.settings.capture_interval_s * 3)
            acquiring = self.state in ("recording", "monitoring") and not stale
            return {"status": {
                "state": self.state, "message": self.message, "mode": self.settings.mode,
                "stale": stale, "last_capture_age_s": age, "session_id": self.session_id,
                "acquiring": acquiring, "logging": self.logging,
                "recording": self.state == "recording" and not stale,
                "free_disk_mb": self.free_disk_mb,
                "sleep_blocked": self.inhibitor.active,
            }, "latest": self.latest, "weather": self.weather.snapshot()}

    def captures_since(self, seq):
        with self.mutex:
            return [s for s in self.recent if s["seq"] > seq]

    def end_session(self, status="complete"):
        if self.session_id:
            with self.weather.mutex:
                header = self.weather.header
            self.store.finish_session(self.session_id, status, header)
            self.session_id = None

    def run(self):
        """Turn the queued stream into contiguous blocks, then save and publish each one."""
        assembler = BlockAssembler(self.settings)
        self.session_started_ns = None
        self.previous_started_ns = None
        self.save_retry_at = 0.0
        try:
            while not self.stop_event.is_set():
                try:
                    item = self.reader.queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if item[0] == "error":
                    if item[1] == "calibration":
                        self.set_status("disconnected", "Oscilloscope calibration could not be read, so readings would be offset. Not recording; retrying automatically. Replug the scope if this persists.")
                    else:
                        self.set_status("disconnected", "Oscilloscope unavailable or stream failed. Check USB, permissions and service logs; reconnecting automatically.")
                    try:
                        self.end_session("interrupted")
                    except Exception:
                        logger.exception("Unable to mark interrupted recording")
                    continue
                _, epoch, chunk, boot_ns = item
                try:
                    blocks = assembler.push(chunk, epoch, boot_ns)
                except Exception:
                    logger.exception("Could not process scope data")
                    continue
                for block in blocks:
                    self.handle_block(block)
        finally:
            try:
                self.end_session()
            except Exception:
                logger.exception("Could not finalise session")
            self.set_status("stopped", "Recorder stopped")

    def handle_block(self, block):
        with self.mutex:
            logging = self.logging
        if not logging:
            self.end_session()  # Logging switched off: close the session cleanly
        free = shutil.disk_usage(self.store.root).free / 1024**2
        with self.mutex:
            self.free_disk_mb = free
        if logging and free < self.settings.minimum_free_disk_mb:
            self.set_status("storage_error", "Recording paused: disk space is below the configured reserve")
            self.end_session("interrupted")
            return
        try:
            summary, preview = analyse(block.capture, self.settings)
        except Exception:
            logger.exception("Could not analyse a block")
            return
        summary.update(block.extra)
        previous = self.previous_started_ns
        summary.update(source=self.settings.mode, host_started_ns=block.started_ns,
                       host_received_ns=block.received_ns, host_started_utc=ns_to_utc(block.started_ns),
                       host_received_utc=ns_to_utc(block.received_ns),
                       # Seconds from the end of the block until it was processed (queue + filter latency).
                       acquisition_elapsed_s=(time.time_ns() - block.received_ns) / 1e9,
                       since_previous_start_s=None if previous is None else (block.started_ns - previous) / 1e9)
        try:
            summary.update(self.weather.associate(block.received_ns))
        except Exception:
            # Weather problems must never stop scope recording.
            logger.exception("Weather association failed")
            summary.update(unavailable("missing"))
        if logging:
            if time.monotonic() < self.save_retry_at:
                return  # Storage failed moments ago; wait before trying again
            try:
                if (self.session_id is None or block.started_ns - self.session_started_ns
                        >= self.settings.session_duration_s * 1e9):
                    self.end_session()
                    self.session_id = self.store.start_session(self.settings, self.weather.metadata())
                    self.session_started_ns = block.started_ns
                saved = self.store.save(self.session_id, block.stored, summary)
            except Exception:
                logger.exception("Persistence failed; block not published")
                self.set_status("storage_error", "Recording paused: unable to save data. Check disk and service logs.")
                try:
                    self.end_session("interrupted")
                except Exception:
                    logger.exception("Unable to mark interrupted recording")
                self.save_retry_at = time.monotonic() + self.settings.retry_interval_s
                return
        else:
            saved = {**summary, "session_id": None, "capture_id": None}  # Shown live, never saved
        self.previous_started_ns = block.started_ns
        with self.mutex:
            self.seq += 1
            saved["seq"] = self.seq
            self.latest = {"summary": saved, "preview": preview}
            self.recent.append(saved)
            self.last_success = time.monotonic()
            # The toggle may have changed during this block; report what was actually done.
            self.state = "recording" if logging else "monitoring"
            self.message = self.status_message(logging)
