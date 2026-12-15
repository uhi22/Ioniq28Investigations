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
with a stable supply. Works on the CCM's own bus and at the car's OBD connector.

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
BLOCK_TRIES = 5                # sends per block before giving up (lost frames at the OBD connector)
MAX_CF_GAP = 0.020             # s, upper limit of the consecutive-frame spacing after lost frames
LONG_P2 = 30.0                 # erase / finalize may answer only at the end, without NRC 0x78


class _SafeOut:
    """stdout that never raises: if the window/pipe showing the output goes away, the flash
    continues instead of stopping half way (which would leave the CCM in its bootloader)."""

    def __init__(self, out):
        self.out = out

    def write(self, s):
        try:
            return self.out.write(s)
        except (OSError, ValueError):
            return len(s)

    def flush(self):
        try:
            self.out.flush()
        except (OSError, ValueError):
            pass


def phase(a, name):
    """--progress: one line per step, for gui.py."""
    if a.progress:
        print(f"@phase {name}", flush=True)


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
        phase(a, "bootloader entry")
        ccmcan.enter_bootloader(uds, bus)
        resp = uds.request([0x10, 0x02], expect_sid=0x50, label="programming session")
        if bytes(resp[2:6]) != bytes([0x00, 0x32, 0x13, 0x88]):
            raise RuntimeError(f"not the bootloader (session answer {resp.hex(' ')})")
        phase(a, "security access")
        seed = int.from_bytes(uds.request([0x27, 0x01], expect_sid=0x67, label="requestSeed")[2:6], "big")
        key = ccmcan.key_from_seed(seed)
        print(f"     seed=0x{seed:08X}  key=0x{key:08X}")
        uds.request([0x27, 0x02] + list(key.to_bytes(4, "big")), expect_sid=0x67, label="sendKey")
        print("     key accepted")

        phase(a, "erase")
        t0 = time.time()
        uds.p2, p2 = LONG_P2, uds.p2
        uds.request([0x31, 0x01, 0xFF, 0x00, 0x01], expect_sid=0x71, label="eraseMemory")
        uds.p2 = p2
        print(f"     erase answered after {time.time() - t0:.1f}s")

        uds.request([0x34, 0x00, 0x44] + list(base.to_bytes(4, "big")) + list(size.to_bytes(4, "big")),
                    expect_sid=0x74, label="RequestDownload")
        phase(a, "transfer")
        bsc, off, t0, resent = 1, 0, time.time(), 0
        uds.verbose = not a.progress            # 2 lines per block would flood the GUI log
        while off < size:
            chunk = data[off:off + MAX_BLOCK]
            blk = off // MAX_BLOCK + 1
            echo = None
            for attempt in range(BLOCK_TRIES):
                try:
                    resp = uds.request([0x36, bsc] + list(chunk), expect_sid=0x76,
                                       label=f"TransferData {blk}/{nblocks}")
                    echo = resp[1]
                    break
                except ccmcan.NegativeResponse as e:
                    # Bootloader logic (0x309C/0x3066): it answers 76 <its expected counter> and
                    # then counts on; a block sent again whose answer was lost is answered with
                    # counter+1 and NOT written again. If that answer is lost too, the counter is
                    # 2 ahead and the next send gets NRC 0x73: the block is written, carry on.
                    if e.nrc == 0x73 and attempt:
                        echo = (bsc + 1) & 0xFF
                        break
                    raise
                except TimeoutError as e:
                    if attempt == BLOCK_TRIES - 1:
                        raise
                    # A frame got lost (seen at the car's OBD connector behind the gateway): send
                    # the block again, with wider spacing of its consecutive frames from now on.
                    uds.tp.min_gap = min(max(2 * uds.tp.min_gap, 0.004), MAX_CF_GAP)
                    resent += 1
                    print(f"     block {blk}: {e}; sending it again, consecutive-frame gap now "
                          f"{uds.tp.min_gap * 1000:.0f} ms", flush=True)
                    ccmcan.drain(bus, 0.3)
            if echo != bsc:
                if attempt and echo == (bsc + 1) & 0xFF:
                    print(f"     block {blk}: was already written (its first answer was lost)", flush=True)
                else:
                    raise RuntimeError(f"block {blk}: bootloader answered counter {echo:02X}, sent {bsc:02X}")
            off += len(chunk)
            bsc = (echo + 1) & 0xFF
            if a.progress and ((off // MAX_BLOCK) % 4 == 0 or off >= size):
                print(f"@progress {off} {size}", flush=True)
            if (off // MAX_BLOCK) % 50 == 0:
                print(f"     ... {off}/{size} ({100 * off // size}%)", flush=True)
        uds.verbose = True
        print(f"     transfer done in {time.time() - t0:.1f}s ({resent} blocks sent again)")
        uds.request([0x37], expect_sid=0x77, label="RequestTransferExit")

        phase(a, "finalize")
        t0 = time.time()
        uds.p2, p2 = LONG_P2, uds.p2
        uds.request([0x31, 0x01, 0xFF, 0x01, 0x01], expect_sid=0x71, label="finalize/validate")
        uds.p2 = p2
        print(f"     finalize answered after {time.time() - t0:.1f}s")
        phase(a, "reset")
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
    ap.add_argument("--progress", action="store_true", help="print @phase/@progress lines (for gui.py)")
    a = ap.parse_args()
    if a.seed is None and not a.file:
        ap.error("need --file or --seed")
    sys.stdout, sys.stderr = _SafeOut(sys.stdout), _SafeOut(sys.stderr)
    try:
        return flash(a)
    except Exception as e:
        print(f"\nFAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
