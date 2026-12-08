#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
readout.py - read the code flash of your own Ioniq 28 kWh CCM over CAN.

Uses the resident bootloader's ReadMemoryByAddress (service 0x23). No JTAG, no security
access: the bootloader answers 0x23 without a seed/key. The application itself does NOT
support 0x23, so the tool first switches the CCM into the bootloader (10 03, 10 02, like a
software update) and resets it back to the application (11 01) at the end. Nothing is written.

You need this file to build your patch: patch.py takes YOUR read-out as input, so the
vendor's firmware is never shipped in this repository (only your own unit provides it).

  23 14 <addr u32> <n> -> 63 <n bytes>     n <= 6 (the answer must fit one CAN frame)

~4.7 KB/s: the whole 768 KiB code flash takes about 3 minutes.

DEFAULT IS A DRY RUN. Add --execute. Use a bench setup, or a car that is NOT charging.

  python readout.py --out my_ccm.bin --execute
  python readout.py --out my_ccm.bin --execute --ref my_ccm.bin   # compare a second read-out
"""
import argparse
import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccmcan

CHUNK = 6
RETRIES = 3


def drain(bus, seconds=0.2):
    end = time.time() + seconds
    while time.time() < end:
        bus.recv(timeout=0.02)


def read_chunk(tp, bus, addr, n, timeout=0.3):
    req = bytes([0x23, 0x14]) + addr.to_bytes(4, "big") + bytes([n])
    last = "no answer"
    for _ in range(RETRIES):
        tp.send(req)
        end = time.time() + timeout
        while time.time() < end:
            r = tp.recv(timeout=max(0.01, end - time.time()))
            if r is None:
                break
            if len(r) >= 3 and r[0] == 0x7F and r[1] == 0x23:
                if r[2] == 0x78:
                    end = time.time() + 2.0
                    continue
                raise IOError(f"0x{addr:06X}: negative response NRC 0x{r[2]:02X}")
            if r[0] == 0x63 and len(r) == n + 1:
                return bytes(r[1:])
            last = f"unexpected {bytes(r).hex(' ')}"
        drain(bus)      # a response does not echo the address: never pair a late answer with a retry
    raise IOError(f"0x{addr:06X}: {last} after {RETRIES} tries")


def main():
    num = lambda s: int(s, 0)  # noqa: E731
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="output .bin (full 768 KiB, base 0; unread = 0xFF)")
    ap.add_argument("--start", type=num, default=0x0, help="first address (default 0x0)")
    ap.add_argument("--end", type=num, default=ccmcan.FLASH_SIZE - 1, help="last address inclusive (default 0xBFFFF)")
    ap.add_argument("--ref", help="compare the read range with this .bin")
    ap.add_argument("--interface", default="gs_usb", help="python-can interface (gs_usb=UCAN, socketcan, pcan, ...)")
    ap.add_argument("--channel", default="0")
    ap.add_argument("--bitrate", type=int, default=500000)
    ap.add_argument("--no-enter", action="store_true", help="the bootloader is already active")
    ap.add_argument("--no-reset", action="store_true", help="stay in the bootloader (no 11 01)")
    ap.add_argument("--execute", action="store_true", help="talk to the bus (default: dry-run)")
    a = ap.parse_args()

    if not (0 <= a.start <= a.end < ccmcan.FLASH_SIZE):
        ap.error("need 0 <= start <= end <= 0xBFFFF")
    n = a.end - a.start + 1
    nreq = (n + CHUNK - 1) // CHUNK
    print(f"plan: read 0x{a.start:06X}..0x{a.end:06X} ({n} bytes) in {nreq} requests of {CHUNK} B, "
          f"~{n / 4700:.0f} s; write {a.out}")
    if not a.execute:
        print("dry-run: nothing sent. Add --execute (bench or a car that is NOT charging).")
        return 0

    img = bytearray(b"\xff" * ccmcan.FLASH_SIZE)
    rc = 0
    bus = ccmcan.open_bus(a.interface, a.channel, a.bitrate)
    try:
        tp = ccmcan.IsoTp(bus)
        uds = ccmcan.Uds(tp)
        if not a.no_enter:
            ccmcan.enter_bootloader(uds, bus)
        drain(bus)
        t0 = time.time()
        mark = a.start + 0x10000
        for addr in range(a.start, a.end + 1, CHUNK):
            k = min(CHUNK, a.end + 1 - addr)
            img[addr:addr + k] = read_chunk(tp, bus, addr, k)
            if addr + k >= mark:
                done = addr + k - a.start
                print(f"  0x{addr + k:06X}  {done * 100 // n:3d}%  {done / (time.time() - t0):.0f} B/s")
                mark += 0x10000
        print(f"read done in {time.time() - t0:.1f} s")
    except Exception as e:
        print(f"\nFAILED: {e}", file=sys.stderr)
        rc = 1
    finally:
        if not a.no_reset:
            try:
                ccmcan.Uds(ccmcan.IsoTp(bus)).request([0x11, 0x01], expect_sid=0x51, label="ECUReset")
                print("ECUReset sent: the CCM starts its application again")
            except Exception as e:
                print(f"ECUReset failed ({e}): power-cycle the CCM", file=sys.stderr)
        bus.shutdown()
    if rc:
        return rc

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(bytes(img))
    part = bytes(img[a.start:a.end + 1])
    print(f"wrote {a.out}  ({len(part)} bytes, sha256 {hashlib.sha256(part).hexdigest()})")
    if a.start <= ccmcan.APP_BASE and a.end >= ccmcan.APP_END:
        app = hashlib.sha256(img[ccmcan.APP_BASE:ccmcan.APP_END + 1]).hexdigest()
        print(f"  application region 0x8000..0xBFFFF sha256: {app}")
    if a.ref:
        r = open(a.ref, "rb").read()
        d = [x for x in range(a.start, a.end + 1, 4) if img[x:x + 4] != r[x:x + 4]]
        print(f"  compare {a.ref}: {'identical' if not d else str(len(d)) + ' differing words, first 0x%06X' % d[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
