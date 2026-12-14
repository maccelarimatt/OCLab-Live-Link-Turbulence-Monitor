#!/usr/bin/python3
"""Run the Inatel 5G SISO modem flowgraph with the TX gain capped and the RX gain set.

    python3 playback/tools/run_modem.py --flowgraph PATH/modem_5g_siso_pp.py --tx-gain 60 --rx-gain 35

The flowgraph file is not changed. It is loaded from its own folder (it imports
helper blocks from there), then:
  * its TX gain slider is limited to --max-tx-gain (70 dB, the most this link
    needs) and starts at --tx-gain;
  * its RX gain, fixed at 0 in the file, is set to --rx-gain. At 70 MHz the
    B210's own noise limits the signal below about 30 dB of RX gain (measured
    14 Dec 2026); RX gain changes only the level inside the B210, not the
    power at the RX2 input, so it cannot harm the receiver.
Use the system Python (GNU Radio 3.8). Ctrl+C or closing the window stops it.
"""
import argparse
import importlib.util
import os
import sys

HARD_MAX_TX_GAIN = 70.0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--flowgraph", required=True, help="path to modem_5g_siso_pp.py")
    p.add_argument("--tx-gain", type=float, default=60.0)
    p.add_argument("--rx-gain", type=float, default=35.0)
    p.add_argument("--max-tx-gain", type=float, default=HARD_MAX_TX_GAIN)
    a = p.parse_args()

    cap = min(a.max_tx_gain, HARD_MAX_TX_GAIN)
    tx = min(a.tx_gain, cap)
    if not 0 <= a.rx_gain <= 76:
        sys.exit("--rx-gain must be 0 to 76 dB")

    path = os.path.abspath(a.flowgraph)
    folder, name = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
    os.chdir(folder)
    sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

    original_range = mod.Range

    def capped_range(low, high, step, default, scale):
        # The flowgraph's only slider is the TX gain.
        return original_range(min(low, cap), min(high, cap), step, min(tx, cap), scale)

    mod.Range = capped_range
    base = getattr(mod, name)

    class Capped(base):
        def __init__(self):
            base.__init__(self)
            self.set_txgain(tx)
            self.uhd_usrp_source_0.set_gain(a.rx_gain, 0)
            print("Modem %s: TX gain %.1f dB (capped at %.0f), RX gain %.1f dB" % (name, tx, cap, a.rx_gain), flush=True)

        def set_txgain(self, gain):
            base.set_txgain(self, min(float(gain), cap))

    mod.main(top_block_cls=Capped)


if __name__ == "__main__":
    main()
