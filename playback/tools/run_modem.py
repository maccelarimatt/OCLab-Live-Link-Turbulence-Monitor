#!/usr/bin/python3
"""Run the Inatel 5G SISO modem flowgraph with the TX gain capped, the RX gain limit set, and extra logs.

    python3 playback/tools/run_modem.py --flowgraph PATH/modem_5g_siso_pp.py --tx-gain 65 --rx-gain 45

The flowgraph file is not changed. It is loaded from its own folder (it imports
helper blocks from there), then:
  * its TX gain slider is limited to --max-tx-gain (70 dB, the most this link
    needs) and starts at --tx-gain;
  * its receive AGC, which sets the RX gain while the modem runs and is limited
    to 31.5 dB in the file, gets --rx-gain as its limit instead. On this link
    (TX gain 70, VOA at 0 V, 40 dB before RX2, 15 Dec 2026) a limit of 31.5
    gave 19.8 dB of constellation quality and 16-QAM; 45 gave 32.1 dB and
    256-QAM. Above 40 the quality hardly improves. RX gain changes only the
    level inside the B210, not the power at the RX2 input;
  * --mcs 0..13 holds one modulation and coding scheme, for comparison with the
    modem's own link adaptation (--mcs auto, the default).

The modem itself writes evm_log.bin (every frame) and qam_log.bin (a constellation
every 1000 frames) in ~/Results, and empties them at each start. This script adds,
in the same folder and also emptied at each start:
  modem_info.json   settings, frame format and process number of this run
  rf_power.bin      mean received power of every millisecond, with the RX gain
  overruns.bin      every time samples were lost between the B210 and the PC, and how much
  channel_log.bin   the equaliser's channel estimate, at most every 2 s
'oclab-voa record' copies the parts that belong to a playback into its run folder.

Use the system Python (GNU Radio 3.8). Ctrl+C or closing the window stops it.
"""
import argparse
import importlib.util
import json
import os
import struct
import sys
import threading
import time

HARD_MAX_TX_GAIN = 70.0
RESULTS = os.path.expanduser("~/Results")      # where the modem itself writes evm_log.bin
CHANNEL_INTERVAL_S = 2.0


def add_telemetry(tb, agc, info):
    """Attach the received-power and channel-estimate loggers to the flowgraph."""
    import numpy as np
    import pmt
    from gnuradio import blocks, gr

    per_ms = int(round(tb.samp_rate / 1000))
    power_type = np.dtype([("index", "<u4"), ("epoch_us", "<i8"), ("power", "<f4"), ("gain_db", "<f4")])

    def gain_now():
        if agc is None:
            return info["rx_gain_limit_db"]
        # The AGC sends its gain in 0.5 dB steps, and only when it has moved by more than 0.5 dB.
        return int((agc.lastctrl or agc.ctrl) * 2) / 2.0

    class PowerLog(gr.sync_block):
        def __init__(self):
            gr.sync_block.__init__(self, name="RF power log", in_sig=[np.float32], out_sig=[])
            self.file = open(os.path.join(RESULTS, "rf_power.bin"), "wb")
            self.overruns = open(os.path.join(RESULTS, "overruns.bin"), "wb")
            self.first = None
            self.count = 0

        def work(self, input_items, output_items):
            x = input_items[0]
            # The USRP source tags the stream with the B210's own time at the start and after every overrun.
            for tag in self.get_tags_in_window(0, 0, len(x), pmt.intern("rx_time")):
                stamp = pmt.to_uint64(pmt.tuple_ref(tag.value, 0)) + pmt.to_double(pmt.tuple_ref(tag.value, 1))
                if self.first is None:
                    self.first = (stamp, tag.offset)
                lost = stamp - self.first[0] - (tag.offset - self.first[1]) / 1000.0
                # Record: index of the 1 ms row, PC time, time lost so far in seconds.
                self.overruns.write(struct.pack("<Iqd", tag.offset, int(time.time() * 1e6), lost))
                self.overruns.flush()
            rows = np.empty(len(x), dtype=power_type)
            rows["index"] = np.arange(self.count, self.count + len(x))
            rows["epoch_us"] = int(time.time() * 1e6)
            rows["power"] = x / per_ms          # mean |sample|^2, 1 = full scale
            rows["gain_db"] = gain_now()
            self.file.write(rows.tobytes())
            self.file.flush()
            self.count += len(x)
            return len(x)

    class ChannelLog(gr.basic_block):
        def __init__(self):
            gr.basic_block.__init__(self, name="Channel log", in_sig=None, out_sig=None)
            self.file = open(os.path.join(RESULTS, "channel_log.bin"), "wb")
            self.next = 0.0
            self.message_port_register_in(pmt.intern("in"))
            self.set_msg_handler(pmt.intern("in"), self.handle)

        def handle(self, msg):
            if time.time() < self.next:
                return
            self.next = time.time() + CHANNEL_INTERVAL_S
            h = np.array(pmt.f32vector_elements(pmt.cdr(msg)), dtype="<f4")
            # Record: epoch_us, RX gain, number of points, then 10 log10 |H|^2 from the lowest subcarrier up.
            self.file.write(struct.pack("<qfI", int(time.time() * 1e6), gain_now(), h.size) + h.tobytes())
            self.file.flush()

    tb.power_mag2 = blocks.complex_to_mag_squared(1)
    tb.power_sum = blocks.integrate_ff(per_ms, 1)
    tb.power_log = PowerLog()
    tb.connect(tb.uhd_usrp_source_0, tb.power_mag2, tb.power_sum, tb.power_log)
    tb.channel_log = ChannelLog()
    tb.msg_connect((tb.inatel5g_c_equalizer_0, "channel_est"), (tb.channel_log, "in"))


def write_info(info):
    path = os.path.join(RESULTS, "modem_info.json")
    with open(path + ".tmp", "w") as f:
        json.dump(info, f, indent=1)
    os.replace(path + ".tmp", path)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--flowgraph", required=True, help="path to modem_5g_siso_pp.py")
    p.add_argument("--tx-gain", type=float, default=65.0)
    p.add_argument("--rx-gain", type=float, default=45.0, help="limit of the modem's receive AGC, dB")
    p.add_argument("--mcs", default="auto", help="'auto' (the modem adapts) or 0 to 13 to hold one MCS")
    p.add_argument("--report", type=float, default=0, metavar="SECONDS",
                   help="print the actual RX gain and ADC peak this often (default: never)")
    p.add_argument("--usb-frames", type=int, default=512, help="USB receive buffers (0: UHD's default)")
    p.add_argument("--source-buffer-ms", type=float, default=100, help="samples GNU Radio may hold after the B210 (0: its default)")
    p.add_argument("--max-tx-gain", type=float, default=HARD_MAX_TX_GAIN)
    a = p.parse_args()

    cap = min(a.max_tx_gain, HARD_MAX_TX_GAIN)
    tx = min(a.tx_gain, cap)
    if not 0 <= a.rx_gain <= 76:
        sys.exit("--rx-gain must be 0 to 76 dB")
    fixed = None
    if a.mcs != "auto":
        if not a.mcs.isdigit() or not 0 <= int(a.mcs) <= 13:
            sys.exit("--mcs must be 'auto' or 0 to 13")
        fixed = int(a.mcs)

    path = os.path.abspath(a.flowgraph)
    folder, name = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
    os.chdir(folder)
    sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

    if a.usb_frames:
        # Larger USB buffers than UHD's default, so short delays on the PC do not lose samples.
        for maker in ("usrp_source", "usrp_sink"):
            def bigger(device, *args, _make=getattr(mod.uhd, maker), **kwargs):
                return _make("%s,num_recv_frames=%d,num_send_frames=%d" % (device, a.usb_frames, a.usb_frames // 2),
                             *args, **kwargs)
            setattr(mod.uhd, maker, bigger)

    original_range = mod.Range

    def capped_range(low, high, step, default, scale):
        # The flowgraph's only slider is the TX gain.
        return original_range(min(low, cap), min(high, cap), step, min(tx, cap), scale)

    mod.Range = capped_range
    base = getattr(mod, name)

    class Capped(base):
        def __init__(self):
            self.info = None
            base.__init__(self)
            self.set_txgain(tx)
            self.uhd_usrp_source_0.set_gain(a.rx_gain, 0)
            # The flowgraph's own AGC block drives the RX gain and is capped at 31.5 dB in the file, so it
            # overrides the line above as soon as samples arrive. Raise (or lower) its ceiling instead.
            agc = getattr(self, "epy_block_0", None)
            if agc is not None and hasattr(agc, "maxgain"):
                agc.maxgain = agc.ctrl = a.rx_gain
            else:
                agc = None
            if fixed is not None:
                self.inatel5g_variable_framer_bc_0.set_mcs_mode(0)
                self.inatel5g_variable_framer_bc_0.set_mcs(fixed)
            frame = self.frame_preambleLength + self.gfdm_symbolLen * self.frame_numSymbols
            data_symbols = int(self.scmux.dataLen) // 1024 * 1024     # the rest carries the control channel
            self.info = {
                "pid": os.getpid(), "started_epoch_us": int(time.time() * 1e6), "flowgraph": path,
                "tx_gain_db": tx, "tx_gain_history": [[int(time.time() * 1e6), tx]],
                "rx_gain_limit_db": a.rx_gain, "mcs": a.mcs,
                "samp_rate": self.samp_rate, "frequency_hz": self.uplink_freq,
                "frame_samples": frame, "frames_per_s": self.samp_rate / frame,
                "data_symbols_per_frame": data_symbols,
                "subcarriers": self.gfdm_K, "subsymbols": self.gfdm_M, "active_subcarriers": self.nactive,
            }
            if a.source_buffer_ms:
                # GNU Radio's default holds well under 1 ms of samples, so any brief stall (drawing a plot, say) loses some.
                self.uhd_usrp_source_0.set_min_output_buffer(int(a.source_buffer_ms / 1000 * self.samp_rate))
            add_telemetry(self, agc, self.info)
            write_info(self.info)
            if a.report:
                threading.Thread(target=self.report_gain, args=(agc,), daemon=True).start()
            print("Modem %s: TX gain %.1f dB (capped at %.0f), RX gain up to %.1f dB, MCS %s" % (
                name, tx, cap, a.rx_gain, a.mcs), flush=True)

        def report_gain(self, agc):
            while True:
                time.sleep(a.report)
                print("RX gain now %.1f dB, ADC peak %.3f of full scale" % (
                    self.uhd_usrp_source_0.get_gain(0), getattr(agc, "meas", float("nan"))), flush=True)

        def set_txgain(self, gain):
            gain = min(float(gain), cap)
            base.set_txgain(self, gain)
            if self.info is not None and gain != self.info["tx_gain_db"]:
                self.info["tx_gain_db"] = gain
                self.info["tx_gain_history"].append([int(time.time() * 1e6), gain])
                write_info(self.info)

    mod.main(top_block_cls=Capped)


if __name__ == "__main__":
    main()
