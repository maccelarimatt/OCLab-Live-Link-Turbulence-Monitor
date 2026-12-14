"""Big on-screen display for firmware/voa_sweep: the voltage now on the VOA,
the step number and a countdown to the next step.

Runs on the lab PC's own Python 3.8 with pyserial (no other packages):

    sg dialout -c "python3 firmware/voa_sweep/sweep_display.py --vdd 4.97"

--vdd is the measured Arduino 5V pin; the volts shown are scaled by it.
Opening the port resets the Arduino, so the sweep restarts at 0 V.

While it runs, type p (pause/resume), r (restart at 0 V) or 0-100 (hold that
percentage) and press Enter. Ctrl+C to quit; the Arduino keeps sweeping.

--web 8000 also serves the same display at http://<this PC's address>:8000/
for a laptop on the same network. Every step change is logged with its time
to playback/runs/voa_sweep_log.csv (or --log), to match against power meter readings.
"""
import argparse
import csv
import http.server
import json
import os
import re
import sys
import threading
import time

import serial

HOLD_S = 10.0
STEPS = 21

FONT = {
    "0": [" ### ", "#   #", "#   #", "#   #", "#   #", "#   #", " ### "],
    "1": ["  #  ", " ##  ", "  #  ", "  #  ", "  #  ", "  #  ", " ### "],
    "2": [" ### ", "#   #", "    #", "   # ", "  #  ", " #   ", "#####"],
    "3": [" ### ", "#   #", "    #", "  ## ", "    #", "#   #", " ### "],
    "4": ["   # ", "  ## ", " # # ", "#  # ", "#####", "   # ", "   # "],
    "5": ["#####", "#    ", "#### ", "    #", "    #", "#   #", " ### "],
    "6": [" ### ", "#    ", "#    ", "#### ", "#   #", "#   #", " ### "],
    "7": ["#####", "    #", "   # ", "  #  ", " #   ", " #   ", " #   "],
    "8": [" ### ", "#   #", "#   #", " ### ", "#   #", "#   #", " ### "],
    "9": [" ### ", "#   #", "#   #", " ####", "    #", "    #", " ### "],
    ".": ["   ", "   ", "   ", "   ", "   ", " ##", " ##"],
    "V": ["#   #", "#   #", "#   #", "#   #", " # # ", " # # ", "  #  "],
    " ": ["  ", "  ", "  ", "  ", "  ", "  ", "  "],
}

STEP_RE = re.compile(r"Step (\d+) of (\d+): (\d+\.\d+) V")
HOLD_RE = re.compile(r"Holding (\d+) %")

state = {"volts": None, "step": None, "since": time.time(), "paused": False, "msg": "Waiting for the Arduino..."}
lock = threading.Lock()


def big(text):
    rows = [""] * 7
    for ch in text:
        glyph = FONT.get(ch, FONT[" "])
        for i in range(7):
            rows[i] += glyph[i].replace("#", "█") + "  "
    return "\n".join(rows)


def snapshot():
    with lock:
        s = dict(state)
    left = None
    if s["step"] is not None and not s["paused"]:
        left = max(0.0, HOLD_S - (time.time() - s["since"]))
    return s, left


def render():
    s, left = snapshot()
    out = ["\033[H\033[2J"]
    if s["volts"] is None:
        out.append(s["msg"] + "\n")
    else:
        out.append(big("%.2f V" % s["volts"]) + "\n\n")
        if s["paused"]:
            out.append("  HELD (sweep paused; type r to restart)\n")
        else:
            out.append("  Step %d of %d    next step in %4.1f s\n" % (s["step"], STEPS, left))
        out.append("\n  " + s["msg"] + "\n")
    out.append("\n  Type p, r or 0-100 then Enter.  Ctrl+C quits.\n")
    sys.stdout.write("".join(out))
    sys.stdout.flush()


def reader(port, vdd, log, logfile):
    buf = b""
    while True:
        buf += port.read(256)
        while b"\n" in buf:
            raw, buf = buf.split(b"\n", 1)
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            m = STEP_RE.search(line)
            h = HOLD_RE.search(line)
            with lock:
                if m:
                    state.update(step=int(m.group(1)), volts=float(m.group(3)) * vdd / 5.0,
                                 since=time.time(), paused=False, msg="Sweeping")
                elif h:
                    state.update(volts=int(h.group(1)) / 100.0 * vdd, paused=True, msg=line)
                elif line == "Paused":
                    state.update(paused=True, msg=line)
                elif line == "Resumed":
                    state.update(paused=False, since=time.time(), msg=line)
                else:
                    state["msg"] = line
                volts, step = state["volts"], state["step"]
            if m or h:
                log.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), step if m else "", "%.3f" % volts])
                logfile.flush()


def keyboard(port):
    for text in sys.stdin:
        port.write((text.strip() + "\n").encode())


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>VOA sweep</title><style>body{font-family:sans-serif;text-align:center;margin-top:10vh;background:#111;color:#eee}
#v{font-size:22vw;font-weight:700;font-variant-numeric:tabular-nums}#s{font-size:5vw;color:#aaa}</style></head>
<body><div id="v">--</div><div id="s"></div><script>
async function tick(){try{const r=await fetch('/state');const j=await r.json();
document.getElementById('v').textContent=j.volts===null?'--':j.volts.toFixed(2)+' V';
document.getElementById('s').textContent=j.paused?'Held':(j.step===null?j.msg:'Step '+j.step+' of 21 \\u00b7 next in '+j.left.toFixed(1)+' s');}catch(e){}}
setInterval(tick,200);tick();</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/state":
            s, left = snapshot()
            body = json.dumps({"volts": s["volts"], "step": s["step"], "paused": s["paused"],
                               "left": left or 0.0, "msg": s["msg"]}).encode()
            ctype = "application/json"
        else:
            body, ctype = PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", default="/dev/ttyUSB0")
    ap.add_argument("--vdd", type=float, default=5.0, help="measured Arduino 5V pin (default 5.0)")
    ap.add_argument("--web", type=int, metavar="PORT", help="also serve the display on this TCP port")
    ap.add_argument("--log", default=os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "runs", "voa_sweep_log.csv"))
    args = ap.parse_args()

    port = serial.Serial(args.port, 115200, timeout=0.1)
    logfile = open(args.log, "a", newline="")
    log = csv.writer(logfile)
    if logfile.tell() == 0:
        log.writerow(["time", "step", "volts"])
    threading.Thread(target=reader, args=(port, args.vdd, log, logfile), daemon=True).start()
    threading.Thread(target=keyboard, args=(port,), daemon=True).start()
    if args.web:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", args.web), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            render()
            time.sleep(0.2)
    except KeyboardInterrupt:
        sys.stdout.write("\nStopped. The Arduino keeps running its sweep.\n")


if __name__ == "__main__":
    main()
