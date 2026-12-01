"""Continuous (ROLL-mode) acquisition: 1 s blocks must join into one gapless, correctly filtered series."""
import json
import threading

import numpy as np
import pytest
from hantek6254bc import StreamChunk, wire_to_volts

from oclab.acquisition import BlockAssembler, StreamingSource, analyse, decimate_block
from oclab.config import Settings, load_settings
from oclab.decimation import decimate, stream_plan, to_codes
from oclab.service import Recorder
from oclab.storage import Store

from test_recording import wait_for

RATE = 25_000


def stream_settings(tmp_path=None, **overrides):
    s = Settings(mode="demo", data_dir=str(tmp_path or "."), capture_interval_s=0.5, retry_interval_s=0.1,
                 minimum_free_disk_mb=0, **overrides)
    s.scope.acquisition = "stream"
    s.scope.store_rate_hz = 1000
    s.validate()
    return s


def signal(frames):
    """Continuous test waveform (wire codes): tones at 37, 120 and 300 Hz plus fixed pseudo-noise per sample."""
    t = frames / RATE
    noise = ((frames * 2654435761) % 1000) / 1000 - 0.5
    base = 128 + 40 * np.sin(2 * np.pi * 37 * t) + 20 * np.sin(2 * np.pi * 120 * t) + 10 * np.sin(2 * np.pi * 300 * t)
    raw = np.stack([base + noise, base * 0.5 + 64 + noise, 160 + 30 * np.sin(2 * np.pi * 37 * t + 1) + noise,
                    np.full(frames.shape, 128.0)])
    return np.clip(np.rint(raw), 28, 228).astype(np.uint8)


def chunks(total_frames, sizes=(128, 384, 512, 1024, 2048), lose=None):
    """Driver-like chunks of a continuous stream; lose=(at_frame, frames) drops a stretch."""
    rng = np.random.default_rng(3)
    first = 0
    while first < total_frames:
        n = int(rng.choice(sizes))
        lost = 0
        if lose and first >= lose[0] and lose[1]:
            lost, lose = lose[1], None
            first += lost
        frames = first + np.arange(n)
        yield StreamChunk(raw=signal(frames), first_frame=first, lost_frames=lost, host_ns=10**18 + first * 40_000,
                          host_frame=first + n, backlog_bytes=4 * n, sample_rate=RATE)
        first += n


def test_stream_plan_for_1khz():
    p = stream_plan(25_000, 1000)
    assert p["factor"] == 25 and p["stored"] == 1000 and p["t0_s"] == 0.0
    assert p["context"] == (p["taps"] - 1) // 2 and p["bandwidth_hz"] == 400


def test_blocks_are_whole_contiguous_and_exact():
    context = stream_plan(RATE, 1000)["context"]
    assembler = BlockAssembler(RATE, context, (1.0,) * 4)
    blocks = [b for c in chunks(6 * RATE) for b in assembler.add(c)]
    assert [b.index for b in blocks] == list(range(1, 1 + len(blocks)))  # Block 0 lacks filter context
    assert len(blocks) >= 4
    for b in blocks:
        frames = b.index * RATE - context + np.arange(RATE + 2 * context)
        assert np.array_equal(b.raw_ext, signal(frames))
        assert b.raw.shape == (4, RATE) and b.lost_frames == 0
        assert b.started_ns == blocks[0].started_ns + (b.index - blocks[0].index) * 1_000_000_000


def test_lost_samples_drop_whole_blocks_and_are_reported():
    context = stream_plan(RATE, 1000)["context"]
    assembler = BlockAssembler(RATE, context, (1.0,) * 4)
    blocks = [b for c in chunks(8 * RATE, lose=(int(3.5 * RATE), 3000)) for b in assembler.add(c)]
    indices = [b.index for b in blocks]
    assert 3 not in indices and 4 in indices  # The block holding the gap is never saved, so never joined
    after = blocks[indices.index(4)]
    assert after.lost_frames == 3000
    for b in blocks:
        frames = b.index * RATE - context + np.arange(RATE + 2 * context)
        assert np.array_equal(b.raw_ext, signal(frames))


def test_blocks_decimate_to_one_seamless_1khz_series():
    settings = stream_settings()
    context = stream_plan(RATE, 1000)["context"]
    assembler = BlockAssembler(RATE, context, settings.scope.volts_per_div)
    blocks = [b for c in chunks(6 * RATE) for b in assembler.add(c)]
    series = np.concatenate([decimate_block(b, settings)[0]["codes"] for b in blocks], axis=1)
    assert series.shape == (4, 1000 * len(blocks))
    # Same as filtering the whole recording at once: outputs centred on every 25th scope sample.
    first = blocks[0].index * RATE
    whole = np.arange(first - context, first + len(blocks) * RATE + context)
    reference = to_codes(decimate(wire_to_volts(signal(whole), settings.scope.volts_per_div), 25),
                         settings.scope.volts_per_div)
    assert np.abs(series.astype(int) - reference.astype(int)).max() <= 1
    # A 37 Hz tone keeps its phase across every block boundary.
    t = (first + np.arange(series.shape[1]) * 25) / RATE
    fit = np.linalg.lstsq(np.column_stack([np.sin(2 * np.pi * 37 * t), np.cos(2 * np.pi * 37 * t), np.ones_like(t)]),
                          series[2].astype(float), rcond=None)
    residual = series[2] - np.column_stack([np.sin(2 * np.pi * 37 * t), np.cos(2 * np.pi * 37 * t), np.ones_like(t)]) @ fit[0]
    assert np.abs(residual).max() < 64  # Within one scope code (x64): no jumps at the joins


def test_analyse_accepts_one_second_blocks():
    settings = stream_settings()
    assembler = BlockAssembler(RATE, stream_plan(RATE, 1000)["context"], settings.scope.volts_per_div)
    block = next(b for c in chunks(3 * RATE) for b in assembler.add(c))
    summary, preview = analyse(block, settings)
    assert summary["sample_count"] == RATE and summary["burst_duration_s"] == 1.0
    assert len(preview["time_s"]) <= 256


def test_stream_errors_reach_the_recorder():
    def broken():
        raise OSError("scope unplugged")
    source = StreamingSource(stream_settings(), open_stream=broken)
    with pytest.raises(OSError, match="unplugged"):
        source.capture()
    source.close()


def test_slow_recorder_is_buffered_not_lost():
    gate = threading.Event()

    def fast_stream():
        return chunks(5 * RATE), gate.set
    source = StreamingSource(stream_settings(), open_stream=fast_stream)
    blocks = [source.capture() for _ in range(3)]
    assert [b.index for b in blocks] == [1, 2, 3]
    source.close()


def test_config_selects_streaming(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[scope]\nacquisition = "stream"\nstore_rate_hz = 1000\n')
    assert load_settings(str(path)).scope.acquisition == "stream"
    assert load_settings(None, acquisition="stream", store_rate=1000).scope.store_rate_hz == 1000
    with pytest.raises(ValueError, match="stream"):
        load_settings(None, acquisition="ring")
    with pytest.raises(ValueError, match="up to"):
        load_settings(None, acquisition="stream", scope_rate=125_000, store_rate=1000)


def test_demo_recording_is_continuous_at_1khz(tmp_path):
    settings = stream_settings(tmp_path, session_duration_s=3)
    recorder = Recorder(settings)
    recorder.start()
    try:
        wait_for(lambda: sum(s["capture_count"] for s in recorder.store.sessions()["items"]) >= 5, timeout=20)
    finally:
        recorder.stop()
    store = Store(settings.data_dir)
    rows = []
    for item in reversed(store.sessions()["items"]):
        session = store.session(item["id"])
        assert session["metadata"]["schema_version"] == 4 and session["metadata"]["acquisition"] == "stream"
        for row in store.export_rows(item["id"], session["export_through_capture_id"], raw=True):
            summary = json.loads(row["summary"])
            t, volts, clipped, _ = Store.decode(row["waveform"], session["metadata"]["settings"]["scope"])
            assert volts.shape == (4, 1000) and t[0] == 0 and t[1] == pytest.approx(1e-3)
            rows.append(summary)
    blocks = [r["stream_block"] for r in rows]
    assert blocks == list(range(blocks[0], blocks[0] + len(blocks)))  # Gapless across session rotation
    assert len({r["stream_id"] for r in rows}) == 1
    assert all(r["since_previous_start_s"] == 1.0 for r in rows[1:])
    assert all(r["lost_frames"] == 0 and r["stored_samples"] == 1000 for r in rows)
    assert sum(1 for s in store.sessions()["items"]) >= 2


def test_hdf5_export_of_a_stream_is_one_continuous_series(tmp_path):
    h5py = pytest.importorskip("h5py")
    from test_export_dataset import load_tool
    settings = stream_settings(tmp_path / "data", session_duration_s=3)
    recorder = Recorder(settings)
    recorder.start()
    try:
        wait_for(lambda: sum(s["capture_count"] for s in recorder.store.sessions()["items"]) >= 5, timeout=20)
    finally:
        recorder.stop()
    load_tool().export(tmp_path / "data", tmp_path / "dataset", "2000-01-01", "2100-01-01", "demo")
    store = Store(settings.data_dir)
    for item in store.sessions()["items"]:
        with h5py.File(tmp_path / "dataset" / "waveforms" / f"{item['id']}.h5") as f:
            assert f.attrs["acquisition"] == "stream" and f.attrs["store_rate_hz"] == 1000
            assert list(f["run_captures"][...]) == [item["capture_count"]]  # One gapless run
            assert np.all(np.diff(f["stream_block"][...]) == 1)
            series = f["codes"][...].transpose(1, 0, 2).reshape(4, -1)
            assert series.shape == (4, 1000 * item["capture_count"])
            assert f["codes"].compression == "gzip"
