#!/usr/bin/python3
"""Step the B210's TX gain on a 70 MHz carrier and log the photodetector's MON level.

Run with the system Python (it needs GNU Radio 3.8's UHD bindings):

    sg dialout -c "python3 playback/tools/b210_tx_sweep.py --web 8000"

The B210 drives a constant carrier out of RF A "TX/RX" (the port the modem
uses) into the laser driver. Each step holds one TX gain; read the power meter
during it. The first step transmits nothing, for the meter's zero. Press Enter
to skip to the next step early; Ctrl+C stops the carrier at once.

The VOA Arduino (voa_player) holds the VOA at --voa-volts and A0 (MON) is
averaged over each step. If MON's average moves as the gain rises, the RF
drive is clipping the laser.

Every step is logged to a CSV with its start time, so power-meter readings
noted against the time or the gain can be matched afterwards.
"""
import argparse
import csv
import datetime
import http.server
import json
import os
import select
import sys
import threading
import time

PLAYBACK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(PLAYBACK, "runs")
sys.path.append(PLAYBACK)                                       # oclab_voa
sys.path.append(os.path.join(os.path.dirname(PLAYBACK), "src"))  # oclab (the recorder's storage module)

HARD_MAX_GAIN = 70.0  # the most this link needs; 14 Dec 2026

PAGE = """<!doctype html><meta charset=utf-8><title>B210 TX sweep</title>
<style>body{font-family:sans-serif;text-align:center;background:#111;color:#eee}
#g{font-size:22vw;font-weight:bold;margin:0}#s{font-size:5vw}#m{font-size:4vw;color:#9cf}</style>
<p id=s>-</p><p id=g>-</p><p id=m>-</p>
<script>
async function tick(){try{const r=await fetch('/state');const s=await r.json();
document.getElementById('g').textContent=s.label;
document.getElementById('s').textContent='Step '+s.step+' of '+s.steps+' \\u2014 next in '+s.left+' s';
document.getElementById('m').textContent=s.done?'Sweep finished, TX off':'MON '+s.mon.toFixed(3)+' V';}catch(e){}}
setInterval(tick,200);tick();
</script>"""


def parse_gains(text):
    out = []
    for item in text.split(","):
        item = item.strip().lower()
        out.append(None if item == "off" else float(item))
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--freq", type=float, default=70e6, help="carrier frequency in Hz (default 70e6, the modem's)")
    p.add_argument("--amp", type=float, default=0.5, help="baseband amplitude, 0 to 1 (default 0.5)")
    p.add_argument("--gains", default="off," + ",".join(str(g) for g in range(0, 75, 5)),
                   help="comma list of TX gains in dB; 'off' transmits nothing (default off,0,5,...,70)")
    p.add_argument("--hold", type=float, default=20.0, help="seconds per step (default 20)")
    p.add_argument("--max-gain", type=float, default=70.0, help="refuse gains above this (default and ceiling 70)")
    p.add_argument("--arduino", default="/dev/ttyUSB0", help="voa_player port; 'none' to skip the VOA and MON")
    p.add_argument("--vdd", type=float, default=5.0, help="measured Arduino 5V pin, volts")
    p.add_argument("--voa-volts", type=float, default=0.0, help="VOA drive held during the sweep (default 0 V, most light)")
    p.add_argument("--web", type=int, default=0, help="serve a large-digit page on this port")
    p.add_argument("--out", default=None, help="CSV log (default playback/runs/<date>_b210_tx_sweep.csv)")
    a = p.parse_args()

    gains = parse_gains(a.gains)
    top = max([g for g in gains if g is not None] or [0])
    if top > min(a.max_gain, HARD_MAX_GAIN):
        sys.exit("Gain %.1f is above the limit (%.1f; never above %.0f)." % (top, a.max_gain, HARD_MAX_GAIN))
    if not 0 < a.amp <= 1:
        sys.exit("--amp must be between 0 and 1")

    out = a.out or os.path.join(RUNS, "%s_b210_tx_sweep.csv" % datetime.date.today().isoformat())

    board = None
    if a.arduino != "none":
        from oclab_voa.board import Board
        from oclab_voa import drive
        lim = drive.code_limit(a.vdd, 5.0)
        board_limit = lim
        board = Board(a.arduino, lim)
        board.set_code(int(drive.volts_to_codes([a.voa_volts], a.vdd, 5.0)[0]))
        time.sleep(0.5)

    state = {"step": 0, "steps": len(gains), "label": "-", "left": 0, "mon": 0.0, "done": False}
    if a.web:
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(state) if self.path.startswith("/state") else PAGE
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if self.path.startswith("/state") else "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", a.web), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    from gnuradio import analog, gr, uhd
    tb = gr.top_block()
    rate = 1e6
    src = analog.sig_source_c(rate, analog.GR_CONST_WAVE, 0, a.amp, 0)
    sink = uhd.usrp_sink("", uhd.stream_args(cpu_format="fc32", channels=[0]))
    sink.set_samp_rate(rate)
    sink.set_center_freq(a.freq, 0)
    sink.set_antenna("TX/RX", 0)
    sink.set_gain(0, 0)
    tb.connect(src, sink)
    running = False

    new_file = not os.path.exists(out)
    fh = open(out, "a", newline="")
    log = csv.writer(fh)
    if new_file:
        log.writerow(["time", "step", "tx_gain_db", "freq_hz", "amp", "voa_v", "mon_mean_v", "mon_min_v", "mon_max_v"])

    def mon():
        return board.query(4) * a.vdd / 1023 if board else 0.0

    print("Carrier %.3f MHz, amplitude %.2f, VOA %.2f V. Log: %s" % (a.freq / 1e6, a.amp, a.voa_volts, out))
    if a.web:
        print("Web page: http://<this PC>:%d" % a.web)
    print("Enter skips to the next step; Ctrl+C stops the carrier.\n")
    try:
        for i, g in enumerate(gains, 1):
            if g is not None:
                sink.set_gain(g, 0)
                if not running:
                    tb.start()
                    running = True
            label = "TX OFF" if g is None else "%g dB" % g
            state.update(step=i, label=label)
            start = time.time()
            stamp = datetime.datetime.now().strftime("%H:%M:%S")
            print("\n==== Step %d of %d   %s   TX gain %s ====" % (i, len(gains), stamp, label))
            readings = []
            while True:
                left = a.hold - (time.time() - start)
                if left <= 0:
                    break
                m = mon()
                if time.time() - start > 1.0:  # let MON settle after a gain change
                    readings.append(m)
                state.update(left=int(left + 0.99), mon=m)
                sys.stdout.write("\r  %3d s left   MON %.3f V " % (int(left + 0.99), m))
                sys.stdout.flush()
                waits = [sys.stdin] if sys.stdin.isatty() else []
                r, _, _ = select.select(waits, [], [], 0 if board else 0.25)
                if r:
                    sys.stdin.readline()
                    break
            if readings:
                mean = sum(readings) / len(readings)
                log.writerow([stamp, i, "off" if g is None else g, a.freq, a.amp, a.voa_volts,
                              "%.4f" % mean, "%.4f" % min(readings), "%.4f" % max(readings)])
                fh.flush()
                print("\r  MON mean %.3f V (%.3f to %.3f)       " % (mean, min(readings), max(readings)))
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if running:
            sink.set_gain(0, 0)
            tb.stop()
            tb.wait()
        state.update(done=True, label="TX OFF")
        fh.close()
        if board:
            board.set_code(board_limit)  # back to 5 V, the least light
            board.close()
        print("Carrier off.")
        if a.web:
            time.sleep(1.0)


if __name__ == "__main__":
    main()
