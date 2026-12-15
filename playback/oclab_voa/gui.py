"""Simple control window for the lab PC: VOA playback, VOA sweeps, the 5G modem and the B210 link check.

Start it with ``playback/voa.sh gui`` (or the desktop shortcut). One window, four tabs:

* Playback: pick a prepared trace and a calibration, dry-run or play it, and see
  the validation; prepare new traces from the datasets; calibrate.
* VOA sweep: step the VOA through a voltage range with large digits and A0, or
  hold one voltage.
* 5G modem: start and stop the Inatel 5G SISO modem flowgraph with the TX gain
  capped at 70 dB and a chosen RX gain limit, adapting or at one fixed MCS.
* Link check: the B210 TX/RX sweep that stops itself before RX2 gets too much.

The Arduino and the B210 can each be used by one task at a time; buttons that
would clash are refused while the other task runs. Playback (Arduino) and the
modem (B210) can run together, and "Play and record" saves what both did.
"""
from __future__ import annotations

import csv
import datetime
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from argparse import Namespace
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from . import board as board_module, cli, drive

PLAYBACK = Path(__file__).resolve().parents[1]
REPO = PLAYBACK.parent
RUNS = PLAYBACK / "runs"
RECORDINGS = PLAYBACK / "recordings"
DATASETS = REPO / "datasets"
TOOLS = PLAYBACK / "tools"
SETTINGS = PLAYBACK / ".gui_settings.json"
SYSTEM_PYTHON = "/usr/bin/python3"
MAX_TX_GAIN = 70.0


def load_lab_defaults() -> dict:
    try:
        return json.loads((PLAYBACK / "lab_defaults.json").read_text())
    except (OSError, ValueError):
        return {}


LAB = load_lab_defaults()
PORT = LAB.get("arduino_port", cli.DEFAULT_PORT)

_MODEMS = [
    (Path.home() / "Desktop/Maccers USRP Inatel Code/gr-inatel5g/examples/modem_5g_siso_pp.py",
     "Maccers copy: 30.72 MS/s, MCS 13, external 10 MHz reference"),
    (Path.home() / "Documents/gr-inatelB210ModifiedLog/examples/modem_5g_siso_pp.py",
     "Documents copy: 15.36 MS/s, MCS 6, internal clock"),
]

_lab_modem = Path(os.path.expanduser(LAB.get("modem", {}).get("flowgraph", "")))
MODEMS = sorted(_MODEMS, key=lambda m: m[0] != _lab_modem)

BIG = ("DejaVu Sans", 64, "bold")
MID = ("DejaVu Sans", 18)


def now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def modem_noise(line: str) -> bool:
    """The modem prints a timestamp for every burst and a message for every MCS change; keep those out of the log."""
    t = line.strip()
    if "SDR RX timestamp" in t or "SDR samplerate" in t or t.startswith(("(MCS", "****")):
        return True
    try:
        float(t)
        return True
    except ValueError:
        return False


def module_env() -> dict:
    """Environment for oclab_voa subprocesses: same Python path as this window."""
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def system_env() -> dict:
    """Environment for GNU Radio programs: the system's own packages only."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONUNBUFFERED"] = "1"
    return env


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("OC Lab · VOA playback and 5G modem")
        root.geometry("1050x780")
        self.events: queue.Queue = queue.Queue()
        self.settings = self.load_settings()
        self.arduino_task = None      # name of the task using the Arduino
        self.b210_task = None         # name of the task using the B210
        self.procs: dict[str, subprocess.Popen] = {}
        self.sweep_stop = threading.Event()
        self.sweep_pause = threading.Event()
        self.sweep_state = {}

        self.build_top()
        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        self.build_playback(nb)
        self.build_sweep(nb)
        self.build_modem(nb)
        self.build_link(nb)
        self.build_log()
        self.refresh_files()
        self.update_status()
        root.after(100, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ settings
    def load_settings(self) -> dict:
        try:
            return json.loads(SETTINGS.read_text())
        except (OSError, ValueError):
            return {}

    def save_settings(self):
        # Only measured values are remembered; gains and the rest start at lab_defaults.json each time.
        s = {"vdd": self.vdd.get(), "cal": self.cal.get()}
        try:
            SETTINGS.write_text(json.dumps(s, indent=1))
        except OSError:
            pass

    def vdd_value(self) -> float:
        try:
            v = float(self.vdd.get())
        except ValueError:
            raise ValueError("The Arduino 5V pin value is not a number")
        if not 4.5 <= v <= 5.5:
            raise ValueError("The Arduino 5V pin should read 4.5 to 5.5 V")
        return v

    # ------------------------------------------------------------------ layout
    def build_top(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=6, pady=6)
        ttk.Label(top, text="Arduino 5V pin (V):").pack(side="left")
        self.vdd = tk.StringVar(value=self.settings.get("vdd", LAB.get("vdd", "5.00")))
        ttk.Entry(top, textvariable=self.vdd, width=6).pack(side="left", padx=(2, 12))
        self.status = ttk.Label(top, text="", font=("DejaVu Sans", 11, "bold"))
        self.status.pack(side="left")
        ttk.Button(top, text="Stop everything", command=self.stop_all).pack(side="right")
        ttk.Button(top, text="VOA to 5 V (least light)", command=lambda: self.set_voa(5.0)).pack(side="right", padx=6)

    def build_log(self):
        frame = ttk.LabelFrame(self.root, text="Log")
        frame.pack(fill="both", expand=False, padx=6, pady=(0, 6))
        self.log_text = tk.Text(frame, height=12, wrap="word", font=("DejaVu Sans Mono", 9))
        sb = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def build_playback(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Playback")
        cols = ("night", "start", "length", "si", "range")
        self.traces = ttk.Treeview(tab, columns=cols, show="tree headings", height=9, selectmode="browse")
        self.traces.heading("#0", text="Trace")
        for c, t, w in zip(cols, ("Recording", "Start (UTC)", "Length", "Scint. index", "Fading range"),
                           (140, 170, 70, 90, 150)):
            self.traces.heading(c, text=t)
            self.traces.column(c, width=w, anchor="center")
        self.traces.column("#0", width=260)
        self.traces.pack(fill="x", padx=6, pady=6)

        row = ttk.Frame(tab)
        row.pack(fill="x", padx=6)
        ttk.Label(row, text="Calibration:").pack(side="left")
        self.cal = tk.StringVar(value=self.settings.get("cal", ""))
        self.cal_box = ttk.Combobox(row, textvariable=self.cal, width=48, state="readonly")
        self.cal_box.pack(side="left", padx=4)
        ttk.Label(row, text="  Mean level:").pack(side="left")
        self.mean_mode = tk.StringVar(value=LAB.get("mean_mode", "largest without clipping"))
        ttk.Combobox(row, textvariable=self.mean_mode, width=24, state="readonly",
                     values=("largest without clipping", "mean in calibration units", "mean in dBm (µW cal.)")
                     ).pack(side="left", padx=4)
        self.mean_value = tk.StringVar(value=LAB.get("mean_value", ""))
        ttk.Entry(row, textvariable=self.mean_value, width=8).pack(side="left")
        ttk.Label(row, text="  Hold after (V):").pack(side="left")
        self.hold = tk.StringVar(value=LAB.get("hold_after_v", "5.0"))
        ttk.Entry(row, textvariable=self.hold, width=5).pack(side="left")

        row = ttk.Frame(tab)
        row.pack(fill="x", padx=6, pady=6)
        ttk.Button(row, text="Dry run", command=lambda: self.play(dry=True)).pack(side="left")
        ttk.Button(row, text="▶ Play", command=self.play).pack(side="left", padx=6)
        ttk.Button(row, text="■ Stop playback", command=lambda: self.stop_proc("playback")).pack(side="left")
        ttk.Button(row, text="Refresh lists", command=self.refresh_files).pack(side="left", padx=6)
        ttk.Button(row, text="Calibrate (A0 monitor)…", command=lambda: self.calibrate(monitor=True)).pack(side="right")
        ttk.Button(row, text="Calibrate (power meter)…", command=lambda: self.calibrate(monitor=False)).pack(side="right", padx=6)

        rec = ttk.LabelFrame(tab, text="Play and record (start the 5G modem first, and calibrate while it runs)")
        rec.pack(fill="x", padx=6, pady=(0, 2))
        ttk.Button(rec, text="● Play and record", command=self.record).pack(side="left", padx=6, pady=6)
        ttk.Button(rec, text="■ Stop and save", command=lambda: self.stop_proc("recording")).pack(side="left")
        ttk.Label(rec, text="  Only the first (s, empty = all):").pack(side="left")
        self.rec_limit = tk.StringVar(value="")
        ttk.Entry(rec, textvariable=self.rec_limit, width=6).pack(side="left", padx=4)
        ttk.Label(rec, text="  Note:").pack(side="left")
        self.rec_note_text = tk.StringVar(value="")
        ttk.Entry(rec, textvariable=self.rec_note_text, width=36).pack(side="left", padx=4)
        ttk.Button(rec, text="Open recordings", command=self.open_recordings).pack(side="right", padx=6)

        prep = ttk.LabelFrame(tab, text="Prepare a new trace from a recording")
        prep.pack(fill="x", padx=6, pady=6)
        self.dataset = tk.StringVar()
        self.dataset_box = ttk.Combobox(prep, textvariable=self.dataset, width=22, state="readonly")
        self.session = tk.StringVar()
        self.start = tk.StringVar()
        self.duration = tk.StringVar(value="60")
        self.dark = tk.StringVar(value="0")
        self.name = tk.StringVar()
        self.join = tk.BooleanVar(value=False)
        self.dataset_box.bind("<<ComboboxSelected>>", lambda e: self.fill_recording())
        items = [("Recording", self.dataset_box), ("Session", ttk.Entry(prep, textvariable=self.session, width=20)),
                 ("Start (s or UTC)", ttk.Entry(prep, textvariable=self.start, width=12)),
                 ("Length (s)", ttk.Entry(prep, textvariable=self.duration, width=6)),
                 ("Dark SUM (V)", ttk.Entry(prep, textvariable=self.dark, width=7)),
                 ("Name", ttk.Entry(prep, textvariable=self.name, width=18))]
        for i, (label, w) in enumerate(items):
            ttk.Label(prep, text=label).grid(row=0, column=i, sticky="w", padx=4)
            w.grid(row=1, column=i, sticky="w", padx=4, pady=(0, 6))
        ttk.Checkbutton(prep, text="Join bursts", variable=self.join).grid(
            row=1, column=6, sticky="w", padx=4)
        self.rec_note = ttk.Label(prep, foreground="#555", wraplength=980, justify="left")
        self.rec_note.grid(row=3, column=0, columnspan=8, sticky="w", padx=4, pady=(0, 4))
        buttons = ttk.Frame(prep)
        buttons.grid(row=2, column=0, columnspan=6, sticky="w", padx=4, pady=(0, 6))
        ttk.Button(buttons, text="Find good windows", command=self.inspect).pack(side="left")
        ttk.Button(buttons, text="Prepare", command=self.prepare).pack(side="left", padx=6)
        ttk.Label(buttons, text="'Find good windows' lists each session's clean stretches and the start to use.",
                  foreground="#555").pack(side="left", padx=8)

    def build_sweep(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="VOA sweep")
        form = ttk.Frame(tab)
        form.pack(fill="x", padx=6, pady=6)
        sw = LAB.get("sweep", {})
        self.sw_from, self.sw_to = tk.StringVar(value=sw.get("from_v", "0")), tk.StringVar(value=sw.get("to_v", "5"))
        self.sw_step, self.sw_hold = tk.StringVar(value=sw.get("step_v", "0.25")), tk.StringVar(value=sw.get("hold_s", "10"))
        for label, var in (("From (V)", self.sw_from), ("To (V)", self.sw_to), ("Step (V)", self.sw_step),
                           ("Hold (s)", self.sw_hold)):
            ttk.Label(form, text=label).pack(side="left")
            ttk.Entry(form, textvariable=var, width=6).pack(side="left", padx=(2, 10))
        ttk.Button(form, text="▶ Start sweep", command=self.start_sweep).pack(side="left", padx=4)
        ttk.Button(form, text="Pause / resume", command=self.toggle_pause).pack(side="left", padx=4)
        ttk.Button(form, text="Next step", command=lambda: self.sweep_state.update(skip=True)).pack(side="left", padx=4)
        ttk.Button(form, text="■ Stop", command=self.sweep_stop.set).pack(side="left", padx=4)

        self.big = ttk.Label(tab, text="– V", font=BIG, anchor="center")
        self.big.pack(fill="x", pady=(20, 0))
        self.big_info = ttk.Label(tab, text="", font=MID, anchor="center")
        self.big_info.pack(fill="x")
        self.big_a0 = ttk.Label(tab, text="", font=MID, anchor="center", foreground="#1f5fa8")
        self.big_a0.pack(fill="x", pady=(4, 20))

        hold = ttk.LabelFrame(tab, text="Hold one voltage")
        hold.pack(fill="x", padx=6, pady=6)
        self.hold_v = tk.StringVar(value="2.5")
        ttk.Entry(hold, textvariable=self.hold_v, width=6).pack(side="left", padx=6, pady=6)
        ttk.Button(hold, text="Set", command=lambda: self.set_voa(self.hold_v.get())).pack(side="left")
        ttk.Label(hold, text="0 V gives the most light, 5 V the least. Each sweep is logged in playback/runs/.",
                  foreground="#555").pack(side="left", padx=12)

    def build_modem(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="5G modem")
        box = ttk.Frame(tab)
        box.pack(fill="x", padx=6, pady=10)
        ttk.Label(box, text="Flowgraph:").grid(row=0, column=0, sticky="w")
        self.modem_paths = {desc: str(path) for path, desc in MODEMS if path.exists()}
        names = list(self.modem_paths)
        self.modem = tk.StringVar(value=names[0] if names else "")
        ttk.Combobox(box, textvariable=self.modem, values=names, width=60, state="readonly").grid(
            row=0, column=1, columnspan=4, sticky="w", padx=4)
        self.modem_path = ttk.Label(box, foreground="#555")
        self.modem_path.grid(row=2, column=0, columnspan=5, sticky="w")
        show = lambda *_: self.modem_path.configure(text=self.modem_paths.get(self.modem.get(), ""))
        self.modem.trace_add("write", show)
        show()
        md = LAB.get("modem", {})
        self.tx_gain = tk.StringVar(value=md.get("tx_gain", "65"))
        self.rx_gain = tk.StringVar(value=md.get("rx_gain", "45"))
        ttk.Label(box, text="TX gain (dB, max 70):").grid(row=1, column=0, sticky="w", pady=8)
        ttk.Spinbox(box, from_=0, to=MAX_TX_GAIN, increment=1, textvariable=self.tx_gain, width=6).grid(
            row=1, column=1, sticky="w")
        ttk.Label(box, text="RX gain limit (dB, 45 recommended):").grid(row=1, column=2, sticky="w", padx=(20, 0))
        ttk.Spinbox(box, from_=0, to=76, increment=1, textvariable=self.rx_gain, width=6).grid(
            row=1, column=3, sticky="w")
        ttk.Label(box, text="MCS:").grid(row=1, column=4, sticky="w", padx=(20, 4))
        self.mcs = tk.StringVar(value="auto")
        ttk.Combobox(box, textvariable=self.mcs, width=6, state="readonly",
                     values=["auto"] + [str(i) for i in range(14)]).grid(row=1, column=5, sticky="w")
        row = ttk.Frame(tab)
        row.pack(fill="x", padx=6)
        ttk.Button(row, text="▶ Start modem", command=self.start_modem).pack(side="left")
        ttk.Button(row, text="■ Stop modem", command=lambda: self.stop_proc("modem")).pack(side="left", padx=6)
        ttk.Label(tab, justify="left", foreground="#333", text=(
            "The modem opens in its own window. Its TX gain slider is limited to 70 dB here. The modem\n"
            "sets its own RX gain, up to the limit above (31.5 dB in its files, which held it to 16-QAM).\n"
            "The modem files themselves are not changed.\n"
            "Ports: TX on RF A TX/RX, RX on RF B RX2 (through the DC block and 40 dB).\n"
            "Playback can run at the same time from the Playback tab, to fade the link while the modem runs.\n"
            "MCS auto lets the modem adapt to the link. A number holds one scheme: 0-3 QPSK, 4-7 16-QAM, 8-10 64-QAM,\n"
            "11-13 256-QAM. Use it for runs to compare the adaptation with.\n"
            "The Maccers copy expects a 10 MHz reference on the B210's REF input.")).pack(anchor="w", padx=8, pady=12)

    def build_link(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Link check (B210)")
        row = ttk.Frame(tab)
        row.pack(fill="x", padx=6, pady=10)
        lk = LAB.get("link_check", {})
        self.lk_max = tk.StringVar(value=lk.get("max_tx_gain", "70"))
        self.lk_rx = tk.StringVar(value=lk.get("rx_gain", "20"))
        self.lk_voa = tk.StringVar(value=lk.get("voa_v", "0"))
        for label, var in (("Up to TX gain (max 70)", self.lk_max), ("RX gain", self.lk_rx), ("VOA held at (V)", self.lk_voa)):
            ttk.Label(row, text=label).pack(side="left")
            ttk.Entry(row, textvariable=var, width=6).pack(side="left", padx=(2, 12))
        ttk.Button(row, text="▶ Run TX gain sweep", command=self.run_link).pack(side="left")
        ttk.Button(row, text="■ Stop", command=lambda: self.stop_proc("link")).pack(side="left", padx=6)
        ttk.Label(tab, justify="left", foreground="#333", text=(
            "Sends a 70 MHz carrier from RF A TX/RX and measures it on RF B RX2 at each TX gain (5 dB steps).\n"
            "It turns TX off at once if RX2 would get more than -30 dBm, the ADC level gets high, or the carrier\n"
            "jumps unexpectedly. Needs the B210 (not while the modem runs) and the Arduino (for the VOA and A0).")
        ).pack(anchor="w", padx=8)

    # ------------------------------------------------------------------ helpers
    def log(self, text: str):
        self.log_text.insert("end", text if text.endswith("\n") else text + "\n")
        if int(self.log_text.index("end-1c").split(".")[0]) > 5000:
            self.log_text.delete("1.0", "1000.0")
        self.log_text.see("end")

    def update_status(self):
        a = self.arduino_task or "free"
        b = self.b210_task or "free"
        self.status.configure(text="Arduino: %s     B210: %s" % (a, b))

    def claim(self, arduino=None, b210=None) -> bool:
        if arduino and self.arduino_task:
            messagebox.showwarning("Busy", "The Arduino is in use (%s). Stop it first." % self.arduino_task)
            return False
        if b210 and self.b210_task:
            messagebox.showwarning("Busy", "The B210 is in use (%s). Stop it first." % self.b210_task)
            return False
        if arduino and not os.path.exists(PORT):
            messagebox.showerror("No Arduino", "The Arduino is not on %s. Is it plugged in?" % PORT)
            return False
        if arduino:
            self.arduino_task = arduino
        if b210:
            self.b210_task = b210
        self.update_status()
        return True

    def release(self, name):
        if self.arduino_task == name:
            self.arduino_task = None
        if self.b210_task == name:
            self.b210_task = None
        self.update_status()

    def run_proc(self, name, cmd, cwd=None, env=None, on_done=None, quiet=None):
        self.log("$ " + " ".join(str(c) for c in cmd))
        try:
            proc = subprocess.Popen([str(c) for c in cmd], cwd=cwd, env=env or module_env(),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                    start_new_session=True)
        except OSError as e:
            self.log("Could not start: %s" % e)
            self.release(name)
            return
        self.procs[name] = proc

        def reader():
            for line in proc.stdout:
                if quiet and quiet(line):
                    continue
                self.events.put(("log", line))
            rc = proc.wait()
            self.events.put(("done", name, rc, on_done))
        threading.Thread(target=reader, daemon=True).start()

    def stop_proc(self, name, ask=True):
        proc = self.procs.get(name)
        rec = self.procs.get("recording")
        if ask and name == "modem" and rec and rec.poll() is None and not messagebox.askyesno(
                "Stop modem", "A recording is using the modem. Stopping it ends the recording. Stop it?"):
            return
        if not proc or proc.poll() is not None:
            self.log("%s is not running." % name)
            return
        self.log("Stopping %s…" % name)
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except OSError:
            pass

        def escalate():
            if proc.poll() is None:
                self.log("%s did not stop; terminating." % name)
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                self.root.after(3000, lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        # A recording still has an hour of data to save after it is told to stop.
        self.root.after(300000 if name == "recording" else 5000, escalate)

    def stop_all(self):
        for name in sorted(self.procs, key=lambda n: n != "recording"):
            if self.procs[name].poll() is None:
                self.stop_proc(name, ask=False)
        self.sweep_stop.set()

    def poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == "log":
                    self.log(ev[1].rstrip("\n"))
                elif ev[0] == "done":
                    _, name, rc, on_done = ev
                    self.procs.pop(name, None)
                    self.release(name)
                    self.log("%s finished (exit %s)." % (name, rc))
                    if on_done:
                        on_done(rc)
                elif ev[0] == "ask":
                    _, prompt, kind, box = ev
                    if kind == "text":
                        answer = simpledialog.askstring("Calibration", prompt, parent=self.root)
                        # Cancel on a step reading stops early (as typing q does); on the dark reading it means 0.
                        box["answer"] = answer if answer is not None else ("q" if "=" in prompt else "")
                    else:
                        messagebox.showinfo("Calibration", prompt.replace(", then press Enter", ", then click OK"))
                        box["answer"] = ""
                    box["event"].set()
                elif ev[0] == "call":
                    ev[1]()
        except queue.Empty:
            pass
        s = self.sweep_state
        if s.get("active"):
            self.big.configure(text="%.2f V" % s["volts"])
            self.big_info.configure(text="Step %d of %d   ·   next in %d s%s" % (
                s["step"], s["steps"], s["left"], "   ·   PAUSED" if self.sweep_pause.is_set() else ""))
            self.big_a0.configure(text="A0 (light) %.3f V" % s["a0"])
        self.root.after(100, self.poll)

    def in_thread(self, name, work):
        """Run work() in a thread that owns the Arduino; release it afterwards."""
        def body():
            try:
                work()
            except SystemExit:
                print("Stopped.")
            except Exception as e:  # shown in the log, never silently dropped
                print("Error: %s" % e)
            finally:
                self.events.put(("call", lambda: self.release(name)))
        threading.Thread(target=body, daemon=True).start()

    # ------------------------------------------------------------------ files
    def refresh_files(self):
        self.traces.delete(*self.traces.get_children())
        for csv_path in sorted(RUNS.glob("*.csv")):
            meta_path = csv_path.with_suffix(".json")
            if "-run" in csv_path.stem or not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text())
                if "trace_file" not in meta:
                    continue
                stats, window = meta.get("statistics", {}), meta.get("window", {})
                night = Path(meta["source"]["path"]).parts
                night = next((p for p in night if p.endswith("_night")), meta["source"].get("session_id", "?"))
                start = (window.get("first_burst_started_utc") or "")[:19].replace("T", " ")
                lo, hi = stats.get("h_min"), stats.get("h_max")
                rng = ("%.1f to %+.1f dB" % (10 * __import__("math").log10(lo), 10 * __import__("math").log10(hi))
                       if lo and hi and lo > 0 else "")
                self.traces.insert("", "end", iid=str(csv_path), text=csv_path.name, values=(
                    night, start, "%.0f s" % window.get("duration_s", 0), "%.4f" % stats.get("scintillation_index", 0), rng))
            except (ValueError, KeyError, OSError):
                continue
        cals = sorted((p.name for p in RUNS.glob("*cal*.csv")), reverse=True)
        self.cal_box.configure(values=cals)
        if self.cal.get() not in cals:
            self.cal.set(cals[0] if cals else "")
        sets = sorted(p.name for p in DATASETS.iterdir() if p.is_dir()) if DATASETS.exists() else []
        self.dataset_box.configure(values=sets)
        if not self.dataset.get() and sets:
            first = LAB.get("default_recording")
            self.dataset.set(first if first in sets else sets[-1])
            self.fill_recording()

    # ------------------------------------------------------------------ playback
    def base_cmd(self):
        return [sys.executable, "-m", "oclab_voa", "--port", PORT, "--vdd", "%.3f" % self.vdd_value()]

    def play(self, dry=False):
        sel = self.traces.selection()
        if not sel:
            messagebox.showinfo("Playback", "Select a trace first.")
            return
        if not self.cal.get():
            messagebox.showinfo("Playback", "No calibration yet: run a calibration first.")
            return
        try:
            cmd = self.base_cmd()
        except ValueError as e:
            messagebox.showerror("Playback", str(e))
            return
        trace = Path(sel[0])
        cmd += ["play", trace, "--cal", RUNS / self.cal.get()]
        cmd += self.mean_args() or ["--fit-mean"]
        if self.hold.get().strip():
            cmd += ["--hold", self.hold.get().strip()]
        if dry:
            cmd.append("--dry-run")
            self.run_proc("dry run", cmd, cwd=REPO)
            return
        if not self.claim(arduino="playback"):
            return
        log = RUNS / ("%s-run-%s.csv" % (trace.stem, now_utc()))
        cmd += ["--log", log]
        self.save_settings()

        def after(rc):
            if rc == 0 and log.exists():
                self.run_proc("validate", [sys.executable, "-m", "oclab_voa", "validate", log,
                                           "--out", log.with_name(log.stem + "-validate.json")], cwd=REPO)
            elif rc != 0:
                self.log("Playback stopped early; setting the VOA to 5 V.")
                self.set_voa(5.0)
        self.run_proc("playback", cmd, cwd=REPO, on_done=after)

    def mean_args(self):
        """Command-line arguments for the chosen mean level; none for the largest without clipping."""
        mode, value = self.mean_mode.get(), self.mean_value.get().strip()
        if mode.startswith("largest"):
            return []
        return ["--mean-dbm" if mode.startswith("mean in dBm") else "--mean-power", value]

    def record(self):
        sel = self.traces.selection()
        if not sel or not self.cal.get():
            messagebox.showinfo("Record", "Select a trace and a calibration first.")
            return
        if self.b210_task != "modem" and not messagebox.askyesno(
                "Record", "The 5G modem was not started from this window. Is it running already?"):
            return
        try:
            cmd = self.base_cmd()
            limit = self.rec_limit.get().strip()
            if limit and float(limit) < 10:
                raise ValueError("Record at least 10 s")
        except ValueError as e:
            messagebox.showerror("Record", str(e))
            return
        cmd += ["record", sel[0], "--cal", RUNS / self.cal.get()] + self.mean_args()
        if limit:
            cmd += ["--limit", limit]
        if self.rec_note_text.get().strip():
            cmd += ["--note", self.rec_note_text.get().strip()]
        if not self.claim(arduino="recording"):
            return
        self.save_settings()
        self.run_proc("recording", cmd, cwd=REPO)

    def open_recordings(self):
        RECORDINGS.mkdir(exist_ok=True)
        subprocess.Popen(["xdg-open", str(RECORDINGS)], env=system_env())

    def inspect(self):
        if not self.dataset.get():
            return
        self.run_proc("inspect", [sys.executable, "-m", "oclab_voa", "inspect", DATASETS / self.dataset.get()]
                      + (["--session", self.session.get().strip()] if self.session.get().strip() else []), cwd=REPO)

    def fill_recording(self):
        """Fill session, start, length, dark and bursts from lab_defaults.json, or find the best window."""
        night = self.dataset.get()
        rec = LAB.get("recordings", {}).get(night)
        if rec:
            self.session.set(rec.get("session", ""))
            self.start.set(rec.get("start", ""))
            self.duration.set(rec.get("duration", "60"))
            self.dark.set(rec.get("dark", "0"))
            self.join.set(bool(rec.get("join_bursts")))
            self.name.set("%s_%s_%ss" % (night.replace("_night", ""), rec.get("start_utc", "").replace(":", "")[:4],
                                         rec.get("duration", "60")))
            self.rec_note.configure(text=rec.get("note", ""))
            return
        self.session.set(""); self.start.set(""); self.name.set("")
        self.rec_note.configure(text="Looking for the longest clean window in %s…" % night)

        def find():
            try:
                out = subprocess.run([sys.executable, "-m", "oclab_voa", "inspect", str(DATASETS / night), "--json"],
                                     cwd=str(REPO), env=module_env(), capture_output=True, text=True, timeout=900)
                sessions = json.loads(out.stdout)
                best = None
                for ses in sessions:
                    for w in ses.get("windows", []):
                        if w["flagged_fraction"] <= 0.01 and (best is None or w["joined_s"] > best[1]["joined_s"]):
                            best = (ses, w)
                joined = any(ses.get("gaps", 0) for ses in sessions)

                def apply():
                    if self.dataset.get() != night:
                        return
                    if not best:
                        self.rec_note.configure(text="No clean window in %s." % night)
                        return
                    ses, w = best
                    self.session.set(ses["session_id"].split("-")[0])
                    self.start.set("%.1f" % w["start_s"])
                    self.duration.set(str(int(min(60, w["joined_s"]))))
                    self.join.set(joined)
                    self.name.set("%s_%s_%ss" % (night.replace("_night", ""), w["start_utc"][11:16].replace(":", ""),
                                                 self.duration.get()))
                    self.rec_note.configure(text="Longest clean window: %.0f s from %s UTC. Dark not known: 0 V assumed "
                                                 "unless you enter it." % (w["joined_s"], w["start_utc"][11:19]))
                self.events.put(("call", apply))
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                self.events.put(("log", "Could not survey %s: %s" % (night, e)))
        threading.Thread(target=find, daemon=True).start()

    def prepare(self):
        if not (self.dataset.get() and self.session.get().strip() and self.start.get().strip()):
            messagebox.showinfo("Prepare", "Give the recording, the session and the start "
                                           "(use 'Find good windows' to choose them).")
            return
        name = self.name.get().strip() or "%s_%s_%ss" % (self.dataset.get().replace("_night", ""),
                                                          self.start.get().strip().replace(":", ""),
                                                          self.duration.get().strip())
        out = RUNS / (name if name.endswith(".csv") else name + ".csv")
        if out.exists() and not messagebox.askyesno("Prepare", "%s exists. Replace it?" % out.name):
            return
        cmd = [sys.executable, "-m", "oclab_voa", "prepare", DATASETS / self.dataset.get(),
               "--session", self.session.get().strip(), "--start", self.start.get().strip(),
               "--duration", self.duration.get().strip(), "--dark", self.dark.get().strip() or "0", "--out", out]
        if self.join.get():
            cmd.append("--join-bursts")
        self.run_proc("prepare", cmd, cwd=REPO, on_done=lambda rc: self.refresh_files())

    def calibrate(self, monitor: bool):
        try:
            vdd = self.vdd_value()
        except ValueError as e:
            messagebox.showerror("Calibrate", str(e))
            return
        name = "%s_voa_cal_%s.csv" % (datetime.date.today().isoformat(), "monitor" if monitor else "meter")
        out = RUNS / name
        if out.exists() and not messagebox.askyesno("Calibrate", "%s exists. Replace it?" % name):
            return
        if not messagebox.askokcancel("Calibrate", (
                "The VOA will step from 0 V to 5 V (26 steps, about 20 s).\n\n"
                "You will be asked to block the light first, for the dark level."
                + ("" if monitor else "\nThen type the power meter reading (µW) at each step."))):
            return
        if not self.claim(arduino="calibration"):
            return

        def ask(prompt):
            box = {"event": threading.Event()}
            kind = "text" if ("µW" in prompt or "=" in prompt) else "info"
            self.events.put(("ask", prompt, kind, box))
            box["event"].wait()
            return box["answer"]

        def work():
            args = Namespace(port=PORT, vdd=vdd, vmax=drive.MAX_DRIVE_V, steps=26, settle=0.5,
                             monitor=monitor, out=str(out))
            cli.command_calibrate(args, ask=ask)
            self.events.put(("call", self.refresh_files))
            self.events.put(("call", lambda: self.cal.set(name)))
        self.in_thread("calibration", work)

    # ------------------------------------------------------------------ VOA
    def set_voa(self, volts):
        try:
            v = float(volts)
            vdd = self.vdd_value()
        except ValueError as e:
            messagebox.showerror("VOA", str(e))
            return
        if not 0 <= v <= drive.MAX_DRIVE_V:
            messagebox.showerror("VOA", "0 to %.1f V only." % drive.MAX_DRIVE_V)
            return
        if not self.claim(arduino="set VOA"):
            return

        def work():
            cli.command_set(Namespace(port=PORT, vdd=vdd, vmax=drive.MAX_DRIVE_V, volts=v))
        self.in_thread("set VOA", work)

    def start_sweep(self):
        try:
            vdd = self.vdd_value()
            a, b, step, hold = (float(x.get()) for x in (self.sw_from, self.sw_to, self.sw_step, self.sw_hold))
        except ValueError as e:
            messagebox.showerror("Sweep", "Check the numbers: %s" % e)
            return
        if not (0 <= a <= drive.MAX_DRIVE_V and 0 <= b <= drive.MAX_DRIVE_V and step > 0 and hold > 0):
            messagebox.showerror("Sweep", "Voltages 0 to 5 V, step and hold above 0.")
            return
        n = int(round(abs(b - a) / step)) + 1
        volts = [a + (step if b >= a else -step) * i for i in range(n)]
        if not self.claim(arduino="sweep"):
            return
        self.sweep_stop.clear()
        self.sweep_pause.clear()
        path = RUNS / ("%s_voa_sweep_gui.csv" % datetime.date.today().isoformat())

        def work():
            new = not path.exists()
            with open(path, "a", newline="") as fh, board_module.Board(PORT, drive.code_limit(vdd, drive.MAX_DRIVE_V)) as board:
                w = csv.writer(fh)
                if new:
                    w.writerow(["time_utc", "step", "set_v", "a0_mean_v", "a0_min_v", "a0_max_v"])
                print("Sweep %.2f to %.2f V in %d steps of %.0f s; log %s" % (volts[0], volts[-1], n, hold, path))
                for i, v in enumerate(volts, 1):
                    code = int(drive.volts_to_codes([v], vdd, drive.MAX_DRIVE_V)[0])
                    board.set_code(code)
                    applied = float(drive.codes_to_volts(code, vdd))
                    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
                    readings, end, settle = [], time.time() + hold, time.time() + 0.5
                    self.sweep_state.update(active=True, volts=applied, step=i, steps=n, left=int(hold), a0=0.0, skip=False)
                    while time.time() < end or self.sweep_pause.is_set():
                        if self.sweep_stop.is_set():
                            break
                        if self.sweep_state.get("skip"):
                            break
                        if self.sweep_pause.is_set():
                            end = time.time() + max(1.0, self.sweep_state["left"])
                        a0 = float(drive.adc_to_volts(board.query(4), vdd))
                        if time.time() > settle:  # the VOA takes a moment to settle after each change
                            readings.append(a0)
                        self.sweep_state.update(a0=a0, left=max(0, int(end - time.time() + 0.99)))
                        time.sleep(0.2)
                    if readings:
                        w.writerow([stamp, i, "%.3f" % applied, "%.4f" % (sum(readings) / len(readings)),
                                    "%.4f" % min(readings), "%.4f" % max(readings)])
                        fh.flush()
                        print("  step %d: %.2f V, A0 %.4f V" % (i, applied, sum(readings) / len(readings)))
                    if self.sweep_stop.is_set():
                        print("Sweep stopped.")
                        break
                board.set_code(drive.code_limit(vdd, drive.MAX_DRIVE_V))
                print("VOA left at 5 V (least light).")
            self.sweep_state["active"] = False
            self.events.put(("call", lambda: self.big_info.configure(text="Finished · VOA at 5 V")))
        self.in_thread("sweep", work)

    def toggle_pause(self):
        if self.sweep_pause.is_set():
            self.sweep_pause.clear()
        else:
            self.sweep_pause.set()

    # ------------------------------------------------------------------ modem and link
    def start_modem(self):
        if not self.modem.get():
            messagebox.showerror("Modem", "No modem flowgraph found.")
            return
        try:
            tx, rx = float(self.tx_gain.get()), float(self.rx_gain.get())
        except ValueError:
            messagebox.showerror("Modem", "Gains must be numbers.")
            return
        if not 0 <= tx <= MAX_TX_GAIN:
            messagebox.showerror("Modem", "TX gain 0 to %.0f dB." % MAX_TX_GAIN)
            return
        if not 0 <= rx <= 76:
            messagebox.showerror("Modem", "RX gain 0 to 76 dB.")
            return
        if not self.claim(b210="modem"):
            return
        self.save_settings()
        path = self.modem_paths[self.modem.get()]
        self.run_proc("modem", [SYSTEM_PYTHON, TOOLS / "run_modem.py", "--flowgraph", path,
                                "--tx-gain", tx, "--rx-gain", rx, "--mcs", self.mcs.get()], cwd=str(Path(path).parent), env=system_env(),
                      quiet=modem_noise)

    def run_link(self):
        try:
            top, rx, voa = float(self.lk_max.get()), float(self.lk_rx.get()), float(self.lk_voa.get())
            vdd = self.vdd_value()
        except ValueError as e:
            messagebox.showerror("Link check", str(e))
            return
        if not 0 <= top <= MAX_TX_GAIN:
            messagebox.showerror("Link check", "TX gain up to %.0f dB." % MAX_TX_GAIN)
            return
        if self.b210_task or self.arduino_task:
            messagebox.showwarning("Busy", "Needs both the B210 and the Arduino; stop the other task first.")
            return
        self.claim(arduino="link", b210="link")
        gains = ",".join(str(g) for g in range(0, int(top) + 1, 5))
        self.run_proc("link", [SYSTEM_PYTHON, TOOLS / "b210_link_sweep.py", "--gains", gains, "--rx-gain", rx,
                               "--voa-volts", voa, "--vdd", vdd], cwd=REPO, env=system_env())

    # ------------------------------------------------------------------ close
    def on_close(self):
        running = [n for n, p in self.procs.items() if p.poll() is None]
        if running or self.arduino_task:
            if "recording" in running:
                messagebox.showwarning("Quit", "A recording is running. Press 'Stop and save' and wait for "
                                               "'recording finished' first.")
                return
            if not messagebox.askyesno("Quit", "Still running: %s. Stop them and quit?" %
                                       ", ".join(running + ([self.arduino_task] if self.arduino_task else []))):
                return
            self.stop_all()
            self.root.after(1500, self.root.destroy)
            return
        self.save_settings()
        self.root.destroy()


class _LogWriter:
    """Send print() output from worker threads to the window's log as well as the terminal."""

    def __init__(self, events, original):
        self.events, self.original = events, original

    def write(self, text):
        if self.original:
            self.original.write(text)
        if text.strip():
            self.events.put(("log", text))

    def flush(self):
        if self.original:
            self.original.flush()


def main():
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("clam")
    except tk.TclError:
        pass
    app = App(root)
    sys.stdout = _LogWriter(app.events, sys.__stdout__)
    root.mainloop()


if __name__ == "__main__":
    main()
