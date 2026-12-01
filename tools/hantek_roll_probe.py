"""Experimental probe: can the Hantek 6254BC stream gaplessly in ROLL mode?

Why this might work
-------------------
Hantek's HTHardDll SDK manual for the HT6000BC series documents a ROLL mode:

  dsoHTStartCollectData(nStartControl)  bit0 = AUTO trigger, bit1 = ROLL mode,
                                        bit2 = stop after this collect
  dsoHTSetSampleRate(..., nYTFormat)    0 = Normal, 1 = Scan, 2 = Roll
  dsoHTGetRollData(...)                 "Read the ROLL Mode data to PC buffer"

The driver's start command (0x03, 0, mode, 0) already carries nStartControl in its
third byte: the driver sends 0x01 for auto and 0x04 for single, which are bits 0 and 2
above. ROLL should therefore be 0x02. The manual does not give the USB bytes behind
dsoHTGetRollData, so this script measures, with the scope attached, whether in ROLL mode

  1. the FPGA keeps writing its 64 KB circular memory instead of stopping after one burst,
  2. a 16-bit field in the 0x06 (state) or 0x0D (trigger) response follows the write
     pointer, advancing at 4 bytes x sample rate, and
  3. memory can be read back (0x0E address, 0x05 read) while the FPGA is still writing,
     so that overlapping reads agree byte-for-byte and stitch into a gapless record.

Only commands the driver already sends are used (with a different start-mode bit);
nothing is written to the scope's EEPROM. Replugging the scope resets it completely.

Usage (on the acquisition PC, with the oclab service STOPPED - one process owns the scope):

    .venv/bin/python tools/hantek_roll_probe.py --seconds 10 --out roll_probe.npz

The data checks need a signal: with every input at 0 V all bytes read 128 and any
read-back "matches". Put a steady tone on at least one channel - a 20-90 Hz sine from a
function generator (slower tones are too coarse, faster ones can hide a 5 ms loss), or
simply 50 Hz mains hum: a BNC lead with its tip unconnected, at a
sensitive range such as --vdiv 0.05 1 1 1 - and ideally the live laser on the others.
The tone lets the phase check spot even one lost 512-byte packet (5 ms). Each value in
--margins (default 512 and 0) runs its own live test. Send the report and .npz back.
"""
from __future__ import annotations

import argparse
import sys
import time

import numpy as np

RAM_BYTES = 65536
PACKET = 512
CHANNELS = 4


# ---------------------------------------------------------------- scope access

class Probe:
    """Thin layer over the driver's private command helpers."""

    def __init__(self, scope):
        self.scope = scope
        self.t = scope.transport

    def query(self, command: bytes) -> bytes:
        self.scope._command(command)
        return self.t.read(PACKET)

    def state(self) -> bytes:
        return self.query(b"\x06\x00")

    def trigger(self) -> bytes:
        return self.query(b"\x0d\x00")

    def start(self, mode: int):
        self.scope._command(bytes((0x03, 0, mode, 0)))

    def read_ram(self, address: int, nbytes: int) -> bytes:
        """Read nbytes of capture memory starting at a byte address (wraps at 64 KB)."""
        packets = nbytes // PACKET
        if nbytes % PACKET or not 0 < packets <= 128:
            raise ValueError("read size must be 1-128 whole packets")
        address %= RAM_BYTES
        self.scope._command(bytes((0x0E, 0, address & 0xFF, address >> 8)))
        self.scope._command(bytes((0x05, 0, 0, packets)))
        return b"".join(self.t.read(PACKET, timeout_ms=5000) for _ in range(packets))


# ---------------------------------------------------------------- step 1: pointer trace

def trace(probe: Probe, mode: int, seconds: float, period: float = 0.01):
    """Start in `mode` and log the first 16 bytes of the 0x06 and 0x0D responses."""
    probe.start(mode)
    t0 = time.monotonic()
    rows = []
    while (now := time.monotonic() - t0) < seconds:
        rows.append((now, probe.state()[:16], probe.trigger()[:16]))
        time.sleep(period)
    return rows


def unwrap(words):
    """Forward-unwrap a mod-65536 counter; backward or huge jumps count as non-monotonic."""
    total, backwards, out = 0, 0, [0]
    for a, b in zip(words, words[1:]):
        step = (b - a) % RAM_BYTES
        if step >= RAM_BYTES // 2:
            backwards += 1
            step -= RAM_BYTES
        total += step
        out.append(total)
    return np.array(out), backwards


def pointer_candidates(rows, sample_rate):
    """16-bit LE fields that advance steadily at 4 x sample_rate (bytes) or sample_rate (frames)."""
    times = np.array([r[0] for r in rows])
    found = []
    for source, column in (("state 0x06", 1), ("trigger 0x0D", 2)):
        for offset in range(0, 15):
            words = [r[column][offset] | r[column][offset + 1] << 8 for r in rows]
            if len(set(words)) < 3:
                continue
            advance, backwards = unwrap(words)
            elapsed = times[-1] - times[0]
            rate = advance[-1] / elapsed if elapsed > 0 else 0.0
            # Did it keep moving to the end, or stop (as a normal single burst does)?
            tail = times >= times[-1] - 0.25
            still_moving = advance[tail][-1] > advance[tail][0]
            # unit = bytes per count: a byte address advances 4 x faster than a frame counter.
            for unit, expected in ((1, CHANNELS * sample_rate), (CHANNELS, sample_rate)):
                if expected and abs(rate / expected - 1) < 0.1 and backwards == 0:
                    found.append(dict(source=source, column=column, offset=offset, unit=unit,
                                      rate=rate, expected=expected, still_moving=still_moving))
    return found


def report_trace(name, rows, sample_rate):
    finished = [bool(r[1][0] & 0x02) for r in rows]
    first_done = next((r[0] for r, f in zip(rows, finished) if f), None)
    print(f"\n== {name}: {len(rows)} polls over {rows[-1][0]:.2f} s")
    print(f"   capture-complete flag: {'first set at %.3f s' % first_done if first_done is not None else 'never set'}")
    print("   first/last 0x06:", rows[0][1][:8].hex(" "), "|", rows[-1][1][:8].hex(" "))
    print("   first/last 0x0D:", rows[0][2][:8].hex(" "), "|", rows[-1][2][:8].hex(" "))
    candidates = pointer_candidates(rows, sample_rate)
    for c in candidates:
        print(f"   pointer candidate: {c['source']} bytes [{c['offset']}:{c['offset'] + 2}] "
              f"advances {c['rate']:.0f}/s (expected {c['expected']}/s, unit {c['unit']} B), "
              f"{'still moving at the end' if c['still_moving'] else 'stopped before the end'}")
    if not candidates:
        print("   no field advances at the sample rate")
    return candidates


# ---------------------------------------------------------------- step 2: live read-back

def stream_test(probe: Probe, mode: int, pointer, sample_rate, seconds, window, margin):
    """Follow the pointer, reading overlapping windows behind it, and stitch by address."""
    column, offset, unit = pointer["column"], pointer["offset"], pointer["unit"]

    def read_pointer():
        response = probe.state() if column == 1 else probe.trigger()
        return response[offset] | response[offset + 1] << 8

    probe.start(mode)
    time.sleep(0.05)
    last_word = read_pointer()
    absolute = 0                     # Unwrapped pointer, in bytes, since the first read
    stream = bytearray()             # Stitched memory contents, absolute bytes [base, base+len)
    base = None
    gaps, compared, mismatched = 0, 0, 0
    mismatch_depth = np.zeros(window // CHANNELS, dtype=np.int64)  # Mismatches by frames behind the previous read's end
    boundaries, poll_times, intervals = [], [], []
    t0 = previous = time.monotonic()
    while (now := time.monotonic()) - t0 < seconds:
        word = read_pointer()
        absolute += ((word - last_word) % RAM_BYTES) * unit
        last_word = word
        end = absolute - margin
        start = end - window
        data = probe.read_ram(start + (word * unit - absolute), window)  # Same residue mod 4 as the pointer
        intervals.append(now - previous)
        previous = now
        poll_times.append(now - t0)
        if base is None:
            base = start
            stream += data
            continue
        hi = base + len(stream)
        if start > hi:               # The pointer moved more than one window since the last read
            gaps += 1
            base, stream = start, bytearray(data)  # Restart the record after a gap
            continue
        overlap = min(hi - start, window)
        old = np.frombuffer(bytes(stream[start - base:start - base + overlap]), np.uint8)
        new = np.frombuffer(data[:overlap], np.uint8)
        bad = old != new
        compared += overlap
        mismatched += int(bad.sum())
        if bad.any():
            # Bytes the previous read took closest to the write pointer are the likeliest to change.
            depth = (overlap - np.nonzero(bad)[0] - 1) // CHANNELS
            np.add.at(mismatch_depth, depth, 1)
        if overlap < window:
            boundaries.append(len(stream) // CHANNELS)
            stream += data[overlap:]
    elapsed = time.monotonic() - t0
    # The first read reaches back one window, partly into memory from before ROLL started.
    skip = window // CHANNELS
    frames = len(stream) // CHANNELS
    raw = np.frombuffer(bytes(stream[:frames * CHANNELS]), np.uint8).reshape(-1, CHANNELS).T[:, skip:]
    boundaries = [b - skip for b in boundaries if b > skip]
    return dict(raw=raw, boundaries=np.array(boundaries, dtype=np.int64), elapsed=elapsed,
                gaps=gaps, compared=compared, mismatched=mismatched,
                mismatch_depth=mismatch_depth, poll_times=np.array(poll_times),
                max_interval=max(intervals[1:], default=0.0))


def phase_continuity(x, sample_rate, block_s=0.1):
    """Detect dropped or repeated samples using a steady tone (e.g. a generator or 50 Hz mains hum).

    Demodulates the record at its strongest frequency in short blocks. In an unbroken
    record the block phases follow a smooth curve; a missing or duplicated stretch of
    samples shifts every later phase by 360 x f x (lost time). Returns None if no tone.
    """
    x = x.astype(float) - x.mean()
    n = x.size
    block = int(block_s * sample_rate)
    if n < 20 * block:
        return None
    spectrum = np.abs(np.fft.rfft(x * np.hanning(n)))
    freqs = np.fft.rfftfreq(n, 1 / sample_rate)
    usable = freqs > 2.0
    k = np.argmax(np.where(usable, spectrum, 0))
    if spectrum[k] < 30 * np.median(spectrum[usable]):
        return None
    f0 = freqs[k]
    # Whole cycles per block, so the tone's negative-frequency image cancels in each sum.
    cycles = max(3, int(np.ceil(block_s * f0)))
    block = int(round(cycles * sample_rate / f0))
    if n < 10 * block:
        return None
    block_s = block / sample_rate
    blocks = n // block
    t = np.arange(blocks * block) / sample_rate
    z = (x[:blocks * block] * np.exp(-2j * np.pi * f0 * t)).reshape(blocks, block).sum(axis=1)
    phase = np.degrees(np.unwrap(np.angle(z)))
    # A frequency offset or slow drift (mains wanders) gives a steady block-to-block phase
    # change; a lost or repeated stretch of samples is a one-off spike on top of it.
    steps = np.diff(phase)
    jumps = np.abs(steps - np.median(steps))
    worst = int(np.argmax(jumps))
    to_ms = 1000 / 360 / f0
    return dict(f0=f0, blocks=blocks, max_jump_deg=float(jumps[worst]), max_jump_ms=float(jumps[worst] * to_ms),
                median_jump_ms=float(np.median(jumps) * to_ms), at_s=(worst + 1) * block_s)


def signal_report(raw, boundaries, sample_rate):
    """Per-channel stitch and phase checks.

    Returns (lines, any channel had signal, all checks passed, a tone phase check ran)."""
    lines, signal, passed, toned = [], False, True, False
    steps = np.abs(np.diff(raw.astype(np.int16), axis=1))
    inside = boundaries[(boundaries > 0) & (boundaries < raw.shape[1])] - 1
    for ch in range(CHANNELS):
        span = int(raw[ch].max()) - int(raw[ch].min())
        line = f"   CH{ch + 1}: range {raw[ch].min()}-{raw[ch].max()} codes"
        if span < 10:
            lines.append(line + " - flat, cannot test")
            continue
        signal = True
        if inside.size:
            at, elsewhere = steps[ch, inside].mean(), steps[ch].mean()
            line += f"; mean |step| at stitches {at:.2f}, elsewhere {elsewhere:.2f}"
            if at > 3 * elsewhere + 1:
                line += " <- STITCH STEPS TOO LARGE"
                passed = False
        tone = phase_continuity(raw[ch], sample_rate)
        if tone is None:
            line += "; no steady tone for the phase check"
        elif not 15 <= tone["f0"] <= 95:
            line += f"; {tone['f0']:.1f} Hz tone is outside 15-95 Hz, phase check skipped"
        else:
            toned = True
            line += (f"; {tone['f0']:.2f} Hz tone, largest phase jump {tone['max_jump_deg']:.1f} deg "
                     f"= {tone['max_jump_ms']:.3f} ms at {tone['at_s']:.1f} s (typical {tone['median_jump_ms']:.3f} ms)")
            # One lost 512-byte packet is 128 frames = 5.1 ms at 25 kS/s.
            if tone["max_jump_ms"] > max(0.5, 10 * tone["median_jump_ms"]):
                line += " <- POSSIBLE DROPPED/REPEATED SAMPLES"
                passed = False
        lines.append(line)
    return lines, signal, passed, toned


# ---------------------------------------------------------------- main

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sample-rate", type=int, default=25000)
    parser.add_argument("--vdiv", type=float, nargs=4, default=(1.0, 1.0, 1.0, 1.0))
    parser.add_argument("--trace-seconds", type=float, default=2.0)
    parser.add_argument("--seconds", type=float, default=10.0, help="Duration of the live read-back test")
    parser.add_argument("--window", type=int, default=8192, help="Bytes per read (multiple of 512)")
    parser.add_argument("--margins", type=int, nargs="+", default=(512, 0),
                        help="Bytes left unread behind the pointer; one live test per value")
    parser.add_argument("--out", default="roll_probe.npz")
    parser.add_argument("--bus", type=int)
    parser.add_argument("--address", type=int)
    args = parser.parse_args(argv)

    from hantek6254bc import Hantek6254BC, ScopeConfig

    config = ScopeConfig(sample_rate=args.sample_rate, depth=16384, volts_per_div=tuple(args.vdiv),
                         trigger_sweep="auto")
    scope = Hantek6254BC.open(config, bus=args.bus, address=args.address)
    probe = Probe(scope)
    try:
        print(f"Scope open, FPGA version 0x{scope.fpga_version:04X}, {args.sample_rate} S/s per channel; "
              f"expected write rate {CHANNELS * args.sample_rate} B/s, "
              f"64 KB memory = {RAM_BYTES / CHANNELS / args.sample_rate:.3f} s")
        baseline = scope.capture()
        print("Baseline normal capture OK; per-channel mean wire code:",
              np.round(baseline.raw.mean(axis=1), 1).tolist())

        traces = {}
        for name, mode in (("normal auto (0x01)", 0x01), ("roll (0x02)", 0x02), ("roll + auto (0x03)", 0x03)):
            rows = trace(probe, mode, args.trace_seconds)
            traces[name] = (mode, rows, report_trace(name, rows, args.sample_rate))

        chosen = None
        for name in ("roll (0x02)", "roll + auto (0x03)"):
            mode, _, candidates = traces[name]
            moving = [c for c in candidates if c["still_moving"]]
            if moving:
                chosen = (name, mode, moving[0])
                break
        save = {f"trace_{mode:02x}_{part}": np.array([np.frombuffer(r[i], np.uint8) for r in rows])
                for mode, rows, _ in traces.values() for i, part in ((1, "state"), (2, "trigger"))}
        save.update({f"trace_{mode:02x}_t": np.array([r[0] for r in rows]) for mode, rows, _ in traces.values()})

        if chosen is None:
            print("\nVERDICT: no free-running write pointer found in ROLL mode with the normal-mode setup.\n"
                  "The SDK's dsoHTSetSampleRate(nYTFormat=2) probably sends a different timing/RAM command\n"
                  "before ROLL starts. Next step: record the vendor Windows software in Roll mode with\n"
                  "USBPcap + Wireshark and compare its command bytes with this driver's.")
            np.savez_compressed(args.out, **save)
            return 1

        name, mode, pointer = chosen
        save["baseline_raw"] = baseline.raw
        results = []
        for margin in args.margins:
            print(f"\n== live read-back in {name} for {args.seconds:.0f} s using {pointer['source']} "
                  f"bytes [{pointer['offset']}:{pointer['offset'] + 2}], window {args.window} B, margin {margin} B")
            r = stream_test(probe, mode, pointer, args.sample_rate, args.seconds, args.window, margin)
            frames = r["raw"].shape[1]
            expected = r["elapsed"] * args.sample_rate
            print(f"   stitched {frames} frames after the first read; {frames / r['elapsed']:.0f} frames/s "
                  f"({100 * frames / expected:.1f}% of the sample rate)")
            print(f"   gaps: {r['gaps']}, slowest poll interval {1e3 * r['max_interval']:.1f} ms "
                  f"(one window covers {1e3 * args.window / CHANNELS / args.sample_rate:.0f} ms)")
            print(f"   overlap check: {r['mismatched']} of {r['compared']} re-read bytes differed")
            if r["mismatched"]:
                depth = np.nonzero(r["mismatch_depth"])[0]
                print(f"   mismatches lie {depth.min()}-{depth.max()} frames behind the previous read's end "
                      f"(near 0 means the newest bytes were not yet written when read)")
            print("   per-channel mean wire code:", np.round(r["raw"].mean(axis=1), 1).tolist(),
                  "| baseline:", np.round(baseline.raw.mean(axis=1), 1).tolist())
            lines, signal, passed, toned = signal_report(r["raw"], r["boundaries"], args.sample_rate)
            for line in lines:
                print(line)
            clean = r["gaps"] == 0 and r["mismatched"] == 0 and frames >= 0.98 * expected and passed
            results.append((margin, signal, clean, toned))
            save.update({f"raw_m{margin}": r["raw"], f"boundaries_m{margin}": r["boundaries"],
                         f"poll_times_m{margin}": r["poll_times"], f"mismatch_depth_m{margin}": r["mismatch_depth"]})
        np.savez_compressed(args.out, **save)

        print("\nVERDICT:")
        status = 0
        for margin, signal, clean, toned in results:
            if not signal:
                verdict, status = "INCONCLUSIVE - every channel was flat, so the data could not be checked", 3
            elif clean:
                verdict = ("gapless: pointer, overlaps, stitches and tone phase all consistent" if toned else
                           "no read-back errors, but no 15-95 Hz tone was present, so lost samples were "
                           "not checked - rerun with mains hum or a generator")
                status = status if toned else max(status, 3)
            else:
                verdict, status = "NOT clean - see the flagged lines above", max(status, 2)
            print(f"   margin {margin} B: {verdict}")
        print(f"Saved {args.out} - send the report and this file back.")
        return status
    finally:
        scope.close()


if __name__ == "__main__":
    sys.exit(main())
