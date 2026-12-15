#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
ping.py - is the CCM reachable over CAN? Read-only, takes a second.

Asks which software answers (application or bootloader), sends TesterPresent and, in the
application, reads the part number (DID F187) and the software version (DID F195).
Changes nothing. Works on the CCM's own bus and at the car's OBD connector.

  python ping.py
  python ping.py --interface pcan --channel PCAN_USBBUS1
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccmcan


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interface", default="gs_usb", help="python-can interface (gs_usb=UCAN, socketcan, pcan, ...)")
    ap.add_argument("--channel", default="0")
    ap.add_argument("--bitrate", type=int, default=500000)
    a = ap.parse_args()

    print(f"CAN: {a.interface} {a.channel}, {a.bitrate} bit/s")
    bus = ccmcan.open_bus(a.interface, a.channel, a.bitrate)
    try:
        tp = ccmcan.IsoTp(bus)
        uds = ccmcan.Uds(tp)
        st = ccmcan.probe_state(tp, bus)
        if st is None:
            print("NO ANSWER from the CCM. Check: adapter connected to CAN-H/CAN-L (OBD pins 6/14) "
                  "and ground (pin 5), car switched on (ignition on or READY), bit rate 500 kbit/s.")
            return 1
        print("CCM answers: " + ("APPLICATION running (normal operation)" if st == "app"
                                 else "BOOTLOADER active (flash an image, or switch the car off and on)"))
        if st == "app":
            for did, name in ((0xF187, "part number"), (0xF195, "software version")):
                try:
                    r = uds.request([0x22, did >> 8, did & 0xFF], expect_sid=0x62, label=name)
                    print(f"{name} (DID {did:04X}): {bytes(r[3:]).decode('ascii', 'replace').strip()}")
                except Exception as e:
                    print(f"{name} (DID {did:04X}): {e}")
    finally:
        bus.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
