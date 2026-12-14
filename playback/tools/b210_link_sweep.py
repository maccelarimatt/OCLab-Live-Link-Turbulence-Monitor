#!/usr/bin/python3
"""Step the B210's TX gain and measure what comes back on RX2, stopping before RX2 gets too much power.

Run with the system Python (GNU Radio 3.8's UHD bindings):

    sg dialout -c "python3 playback/tools/b210_link_sweep.py"

Chain: B210 RF A TX/RX (channel 0) -> laser driver -> VOA -> optical attenuation ->
photodetector -> DC block -> 30 dB -> 10 dB -> B210 RF B RX2 (channel 1), the same
ports as the modem flowgraph (modem_5g_siso_pp.py).

TX sends a constant carrier at --freq (70 MHz, the modem's). RX is tuned 200 kHz
below it, so the carrier lands at +200 kHz in the received band, away from the
B210's own DC offset. Each step measures the carrier in dBFS (relative to the
ADC's full scale), the noise around it, and the ADC's peak sample.

The B210's RF inputs are damaged above -15 dBm. The sweep stops, with TX off at
once, if any of these happens:
  * the ADC peak goes above --max-peak of full scale (default 0.5). At RX gain
    20 that is tens of dB below the damage level, whatever the B210's exact
    calibration;
  * the carrier rises more than --max-jump dB (default 4) above the TX gain
    step, which a linear link never does;
  * the estimated power at RX2 goes above --max-rx-dbm (default -30 dBm),
    checked about 30 times a second. The estimate uses --cal-db, measured on
    14 Dec against the RF power meter, and is re-calibrated against the meter
    readings once the sweep passes gains 50 to 65;
  * more than --max-off-dbm (-60 dBm) is already arriving with TX off.

The VOA Arduino holds the VOA at --voa-volts (0 V, the most light, as in the
power-meter sweep), MON is logged, and the VOA goes back to 5 V at the end.
"""
import argparse
import csv
import datetime
import os
import sys
import threading
import time

import numpy as np

PLAYBACK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(PLAYBACK, "runs")
sys.path.append(PLAYBACK)                                       # oclab_voa
sys.path.append(os.path.join(os.path.dirname(PLAYBACK), "src"))  # oclab (the recorder's storage module)

HARD_MAX_GAIN = 70.0  # the most this link needs; 14 Dec 2026
RATE = 1e6
OFFSET = 200e3
NFFT = 8192


def tone_power(x):
    """Carrier power at +OFFSET and median noise per bin, both in dBFS, plus the peak |sample|."""
    w = np.hanning(NFFT)
    segs = [x[i:i + NFFT] for i in range(0, len(x) - NFFT + 1, NFFT)]
    # Scaled so a pure tone of amplitude A sums to A**2 over its bins (Parseval with the window).
    spec = np.mean([np.abs(np.fft.fft(s * w)) ** 2 for s in segs], axis=0) / (NFFT * np.sum(w ** 2))
    k = int(round(OFFSET / RATE * NFFT))
    tone = np.sum(spec[k - 4:k + 5])
    noise = np.median(spec)
    return 10 * np.log10(tone + 1e-20), 10 * np.log10(noise + 1e-20), float(np.max(np.abs(x)))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--freq", type=float, default=70e6)
    p.add_argument("--amp", type=float, default=0.5)
    p.add_argument("--gains", default=",".join(str(g) for g in range(0, 75, 5)), help="TX gains in dB (default 0,5,...,70)")
    p.add_argument("--rx-gain", type=float, default=20.0)
    p.add_argument("--tx-channel", type=int, default=0, help="B210 channel for TX (modem: 0, RF A TX/RX)")
    p.add_argument("--rx-channel", type=int, default=1, help="B210 channel for RX (modem: 1, RF B RX2)")
    p.add_argument("--hold", type=float, default=3.0, help="seconds per step")
    p.add_argument("--max-peak", type=float, default=0.5)
    p.add_argument("--max-jump", type=float, default=4.0, help="dB the carrier may rise above the TX gain step")
    p.add_argument("--max-rx-dbm", type=float, default=-30.0)
    p.add_argument("--cal-db", type=float, default=6.2,
                   help="RX2 dBm = carrier dBFS + cal-db - RX gain (RF B RX2 at 70 MHz, against the RF power meter, 14 Dec 2026)")
    p.add_argument("--max-off-dbm", type=float, default=-60.0, help="stop if this much arrives with TX off")
    p.add_argument("--rx-atten-db", type=float, default=40.0, help="attenuation between detector and RX2")
    p.add_argument("--meter-csv", default=os.path.join(RUNS, "2026-12-14_b210_tx_rf_power.csv"))
    p.add_argument("--arduino", default="/dev/ttyUSB0")
    p.add_argument("--vdd", type=float, default=5.0)
    p.add_argument("--voa-volts", type=float, default=0.0)
    p.add_argument("--voa-list", default=None,
                   help="instead of a gain sweep: hold the first --gains value and step the VOA through these volts")
    p.add_argument("--out", default=None)
    a = p.parse_args()

    gains = [float(g) for g in a.gains.split(",")]
    if max(gains) > HARD_MAX_GAIN:
        sys.exit("Never above TX gain %.0f." % HARD_MAX_GAIN)
    out = a.out or os.path.join(RUNS, "%s_b210_link_sweep.csv" % datetime.date.today().isoformat())

    meter = {}
    if os.path.exists(a.meter_csv):
        for r in csv.DictReader(open(a.meter_csv)):
            meter[float(r["tx_gain_db"])] = float(r["rf_power_dbm"])

    board = None
    if a.arduino != "none":
        from oclab_voa.board import Board
        from oclab_voa import drive
        five = drive.code_limit(a.vdd, 5.0)
        board = Board(a.arduino, five)
        board.set_code(int(drive.volts_to_codes([a.voa_volts], a.vdd, 5.0)[0]))
        time.sleep(0.5)

    def mon():
        return board.query(4) * a.vdd / 1023 if board else float("nan")

    from gnuradio import analog, gr, uhd

    class Grab(gr.sync_block):
        def __init__(self, n):
            gr.sync_block.__init__(self, "grab", [np.complex64], [])
            self.buf = np.zeros(n, np.complex64)
            self.lock = threading.Lock()
            self.count = 0

        def work(self, input_items, output_items):
            x = input_items[0]
            n = min(len(x), len(self.buf))
            with self.lock:
                self.buf = np.roll(self.buf, -n)
                self.buf[-n:] = x[-n:]
                self.count += len(x)
            return len(x)

        def fresh(self, n):
            """Wait for n new samples and return the latest 4 FFTs' worth."""
            with self.lock:
                start = self.count
            while True:
                time.sleep(0.02)
                with self.lock:
                    if self.count - start >= n:
                        return self.buf.copy()

    tb = gr.top_block()
    src = analog.sig_source_c(RATE, analog.GR_CONST_WAVE, 0, 0, 0)  # silent until the first TX step
    tx = uhd.usrp_sink("", uhd.stream_args(cpu_format="fc32", channels=[a.tx_channel]))
    tx.set_samp_rate(RATE)
    tx.set_center_freq(a.freq, 0)
    tx.set_antenna("TX/RX", 0)
    tx.set_gain(0, 0)
    rx = uhd.usrp_source("", uhd.stream_args(cpu_format="fc32", channels=[a.rx_channel]))
    rx.set_samp_rate(RATE)
    rx.set_center_freq(a.freq - OFFSET, 0)
    rx.set_antenna("RX2", 0)
    rx.set_gain(a.rx_gain, 0)
    grab = Grab(4 * NFFT)
    tb.connect(src, tx)
    tb.connect(rx, grab)

    new_file = not os.path.exists(out)
    fh = open(out, "a", newline="")
    log = csv.writer(fh)
    if new_file:
        log.writerow(["time", "tx_gain_db", "rx_gain_db", "carrier_dbfs", "noise_dbfs_per_bin", "adc_peak",
                      "est_rx2_dbm", "meter_dbm", "mon_v", "voa_v", "note"])

    calib = []  # carrier_dbfs - (meter - atten) at well-measured gains
    stopped = None
    prev = None
    print("TX on channel %d (%s TX/RX), RX on channel %d (%s RX2)." % (
        a.tx_channel, "RF A" if a.tx_channel == 0 else "RF B", a.rx_channel, "RF A" if a.rx_channel == 0 else "RF B"))
    print("TX %.3f MHz amp %.2f, RX gain %g, VOA %.2f V. Limits: ADC peak %.2f, jump %g dB, RX2 %g dBm."
          % (a.freq / 1e6, a.amp, a.rx_gain, a.voa_volts, a.max_peak, a.max_jump, a.max_rx_dbm))
    print("%5s %10s %10s %7s %9s %9s %6s" % ("TX dB", "carrier", "noise", "peak", "est RX2", "meter-40", "MON"))
    tb.start()
    try:
        time.sleep(1.0)
        if a.voa_list:
            if board is None:
                sys.exit("--voa-list needs the Arduino")
            steps = [("off", None, a.voa_volts)] + [("tx", gains[0], float(v)) for v in a.voa_list.split(",")]
        else:
            steps = [("off", None, a.voa_volts)] + [("tx", g, a.voa_volts) for g in gains]
        for kind, g, v in steps:
            if board:
                board.set_code(int(drive.volts_to_codes([v], a.vdd, 5.0)[0]))
            if kind == "tx":
                tx.set_gain(g, 0)
                src.set_amplitude(a.amp)
            time.sleep(0.5)
            rows = []
            t_end = time.time() + a.hold
            while True:
                x = grab.fresh(4 * NFFT)
                c, n, pk = tone_power(x)
                rows.append((c, n, pk))
                if pk > a.max_peak:
                    stopped = "ADC peak %.2f above %.2f" % (pk, a.max_peak)
                    break
                quick = c + a.cal_db - a.rx_gain
                if quick > a.max_rx_dbm:
                    stopped = "estimated RX2 power %.1f dBm above %.1f" % (quick, a.max_rx_dbm)
                    break
                if time.time() > t_end:
                    break
            c = float(np.median([r[0] for r in rows]))
            n = float(np.median([r[1] for r in rows]))
            pk = max(r[2] for r in rows)
            est = c - np.median(calib) if len(calib) >= 3 else c + a.cal_db - a.rx_gain
            m = meter.get(g) if g is not None and not a.voa_list else None
            mv = mon()
            label = "off" if g is None else ("%.2fV" % v if a.voa_list else "%g" % g)
            print("%5s %8.1f   %8.1f   %6.3f %8s %9s %6.3f" % (
                label, c, n, pk, "-" if np.isnan(est) else "%.1f" % est,
                "-" if m is None else "%.1f" % (m - a.rx_atten_db), mv))
            if stopped is None:
                if kind == "off" and est > a.max_off_dbm:
                    stopped = "%.1f dBm already arriving with TX off" % est
                elif not a.voa_list and prev is not None and c - n > 10 and c - prev[0] > (g - prev[1]) + a.max_jump:
                    stopped = "carrier rose %.1f dB for a %.0f dB gain step" % (c - prev[0], g - prev[1])
                elif not np.isnan(est) and est > a.max_rx_dbm:
                    stopped = "estimated RX2 power %.1f dBm above %.1f" % (est, a.max_rx_dbm)
            if kind == "tx" and not a.voa_list and m is not None and 50 <= g <= 65 and c - n > 20:
                calib.append(c - (m - a.rx_atten_db))
            log.writerow([datetime.datetime.now().strftime("%H:%M:%S"), label, a.rx_gain, "%.2f" % c, "%.2f" % n,
                          "%.4f" % pk, "" if np.isnan(est) else "%.2f" % est,
                          "" if m is None else "%.2f" % (m - a.rx_atten_db), "%.4f" % mv, v, stopped or ""])
            fh.flush()
            if kind == "tx":
                prev = (c, g)
            if stopped:
                print("\nSTOPPED: %s. TX off." % stopped)
                break
    except KeyboardInterrupt:
        print("\nStopped by Ctrl+C.")
    finally:
        tx.set_gain(0, 0)
        src.set_amplitude(0)
        time.sleep(0.2)
        tb.stop()
        tb.wait()
        fh.close()
        if board:
            board.set_code(five)
            board.close()
        print("Carrier off%s. Log: %s" % (", VOA back to 5 V" if board else "", out))
        if calib:
            print("RX calibration: carrier dBFS - RX2 dBm = %.1f dB (from %d points)" % (np.median(calib), len(calib)))


if __name__ == "__main__":
    main()
