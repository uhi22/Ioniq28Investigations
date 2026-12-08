#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
flash.py - write a patched application image into the Ioniq 28 kWh CCM over CAN.

Drives the resident UDS bootloader: switch application -> bootloader (10 03, 10 02),
programming session, SecurityAccess (seed -> key), erase the application region, download,
transfer exit, finalize (writes the "valid" marker and re-checks header + CRC), reset.

The boot sector (0x0..0x7FFF) is never written, so an interrupted application flash is
recoverable by flashing again (the application is marked valid only at the very end). Keep an
unpatched read-out of your unit (readout.py) as your recovery image. See README.md section
"Recovery".

DEFAULT IS A DRY RUN. A real flash needs --execute --yes. BENCH, or a car that is NOT charging,
with a stable supply.

  python flash.py --file my_ccm_limiter.bin                 # dry run
  python flash.py --file my_ccm_limiter.bin --execute --yes # real flash (~3 min)
  python flash.py --seed 0x11223344                         # just print key=KDF(seed), no bus
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccmcan

MAX_BLOCK = 128                # TransferData payload per block
LONG_P2 = 30.0                 # erase / finalize may answer only at the end, without NRC 0x78


def flash(a):
    if a.seed is not None:
        print(f"seed=0x{a.seed & 0xFFFFFFFF:08X}  ->  key=0x{ccmcan.key_from_seed(a.seed):08X}")
        return 0

    img = ccmcan.load(a.file)
    probs = ccmcan.check(img)
    if probs and not a.force:
        print("image would be REJECTED by the bootloader:", file=sys.stderr)
        for p in probs:
            print(f"  - {p}", file=sys.stderr)
        print("Fix it with patch.py, or pass --force.", file=sys.stderr)
        return 2
    base, data = ccmcan.app_payload(img)
    size = len(data)
    if not (ccmcan.APP_BASE <= base and base + size - 1 <= ccmcan.APP_END):
        print("error: payload outside 0x8000..0xBFFFF", file=sys.stderr)
        return 2
    nblocks = (size + MAX_BLOCK - 1) // MAX_BLOCK
    print(f"image {a.file}: payload 0x{base:X}..0x{base + size - 1:X} ({size} bytes), "
          f"stored CRC 0x{ccmcan.u16(img, ccmcan.CRC_ADDR):04X}, {nblocks} download blocks")

    if not a.execute:
        print("\n*** DRY RUN (no bus). Re-run with --execute --yes to flash. ***")
        return 0
    if not a.yes:
        print("error: --execute needs --yes (backup in hand, bench or a car NOT charging).", file=sys.stderr)
        return 2

    bus = ccmcan.open_bus(a.interface, a.channel, a.bitrate)
    try:
        uds = ccmcan.Uds(ccmcan.IsoTp(bus, verbose=a.verbose), verbose=True)
        ccmcan.enter_bootloader(uds, bus)
        resp = uds.request([0x10, 0x02], expect_sid=0x50, label="programming session")
        if bytes(resp[2:6]) != bytes([0x00, 0x32, 0x13, 0x88]):
            raise RuntimeError(f"not the bootloader (session answer {resp.hex(' ')})")
        seed = int.from_bytes(uds.request([0x27, 0x01], expect_sid=0x67, label="requestSeed")[2:6], "big")
        key = ccmcan.key_from_seed(seed)
        print(f"     seed=0x{seed:08X}  key=0x{key:08X}")
        uds.request([0x27, 0x02] + list(key.to_bytes(4, "big")), expect_sid=0x67, label="sendKey")
        print("     key accepted")

        t0 = time.time()
        uds.p2, p2 = LONG_P2, uds.p2
        uds.request([0x31, 0x01, 0xFF, 0x00, 0x01], expect_sid=0x71, label="eraseMemory")
        uds.p2 = p2
        print(f"     erase answered after {time.time() - t0:.1f}s")

        uds.request([0x34, 0x00, 0x44] + list(base.to_bytes(4, "big")) + list(size.to_bytes(4, "big")),
                    expect_sid=0x74, label="RequestDownload")
        bsc, off, t0 = 1, 0, time.time()
        while off < size:
            chunk = data[off:off + MAX_BLOCK]
            uds.request([0x36, bsc] + list(chunk), expect_sid=0x76,
                        label=f"TransferData {off // MAX_BLOCK + 1}/{nblocks}")
            off += len(chunk)
            bsc = (bsc + 1) & 0xFF
            if (off // MAX_BLOCK) % 50 == 0:
                print(f"     ... {off}/{size} ({100 * off // size}%)")
        print(f"     transfer done in {time.time() - t0:.1f}s")
        uds.request([0x37], expect_sid=0x77, label="RequestTransferExit")

        t0 = time.time()
        uds.p2, p2 = LONG_P2, uds.p2
        uds.request([0x31, 0x01, 0xFF, 0x01, 0x01], expect_sid=0x71, label="finalize/validate")
        uds.p2 = p2
        print(f"     finalize answered after {time.time() - t0:.1f}s")
        if not a.no_reset:
            uds.request([0x11, 0x01], label="ECUReset", allow_nrc=(0x78,))
        print("\nDONE.")
        return 0
    finally:
        bus.shutdown()


def main():
    num = lambda s: int(s, 0)  # noqa: E731
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", help="patched application image (.bin or S-record)")
    ap.add_argument("--seed", type=num, default=None, help="just print key=KDF(seed) and exit")
    ap.add_argument("--interface", default="gs_usb", help="python-can interface (gs_usb=UCAN, socketcan, pcan, ...)")
    ap.add_argument("--channel", default="0")
    ap.add_argument("--bitrate", type=int, default=500000)
    ap.add_argument("--no-reset", action="store_true", help="skip the final ECUReset")
    ap.add_argument("--force", action="store_true", help="flash even if the image fails the checks")
    ap.add_argument("--execute", action="store_true", help="talk to the bus (default: dry-run)")
    ap.add_argument("--yes", action="store_true", help="confirm backup + bench; required with --execute")
    ap.add_argument("--verbose", action="store_true", help="log every CAN frame")
    a = ap.parse_args()
    if a.seed is None and not a.file:
        ap.error("need --file or --seed")
    try:
        return flash(a)
    except Exception as e:
        print(f"\nFAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
