#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
patch.py - add the pedal-controlled charge-current limiter to YOUR CCM firmware read-out.

Input:  a full code-flash image of the analysed software version, read from your own unit
        with readout.py.
Output: the same image with the limiter patch applied and the application CRC recomputed,
        ready for flash.py.

What this script adds is ONLY our own code:
  * at 0x9A3E a 4-byte jump (e_b 0x60000) into our hook,
  * at 0x60000 our hook (hook/hook_limiter.bin), which is unused (0xFF) flash in the stock image.
The one original instruction that the jump overwrites (a single register load at 0x9A3E) is NOT
contained in this repository. The hook has to re-run it, so this script copies those 4 bytes
out of YOUR image into the hook before writing it. Nothing of the vendor's firmware is shipped
here; the patch is our bytes plus a 4-byte quote taken from your own unit at patch time.

The script refuses any image whose application region is not the exact analysed version
(identified by a SHA-256, not by shipping its code), so it never patches an unknown or an
already-patched image. See docs/software_architecture.md and README.md.

  python patch.py --in my_ccm.bin --out my_ccm_limiter.bin
"""
import argparse
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccmcan

# Identity of the analysed software version: SHA-256 of the application region 0x8000..0xBFFFF.
# A hash, not the code itself. Two different physical units from two cars share it.
STOCK_APP_SHA256 = "e7bfc504a2ffce31c752e2d4fbc86d131c72ee6be7c1afdd0e7a76a2af48796d"

PATCH_ADDR = 0x9A3E            # first instruction of the DIN 70121 FSM body; replaced by the jump
RETURN_ADDR = 0x9A42           # the hook jumps back here
HOOK_ADDR = 0x60000            # our hook lives here (unused flash, outside the CRC segments)
DISP_OFF = 0x1D4               # offset in the hook of the 4-byte "original instruction" slot
DISP_LEN = 4
HOOK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook", "hook_limiter.bin")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inp", required=True, help="your read-out (.bin from readout.py)")
    ap.add_argument("--out", required=True, help="patched image to write (.bin)")
    a = ap.parse_args()

    img = ccmcan.load(a.inp)
    app_sha = hashlib.sha256(img[ccmcan.APP_BASE:ccmcan.APP_END + 1]).hexdigest()
    if app_sha != STOCK_APP_SHA256:
        print(f"error: {a.inp} is not the analysed stock version.\n"
              f"  application sha256 = {app_sha}\n"
              f"  expected           = {STOCK_APP_SHA256}\n"
              "  Either it is a different software version, or it is already patched. Patch only a\n"
              "  fresh, unpatched read-out of your own unit (readout.py).", file=sys.stderr)
        return 2

    hook = bytearray(open(HOOK_FILE, "rb").read())
    if hook[DISP_OFF:DISP_OFF + DISP_LEN] != b"\x00" * DISP_LEN:
        print("error: the shipped hook slot for the original instruction is not blank", file=sys.stderr)
        return 2
    end = HOOK_ADDR + len(hook)
    if img[HOOK_ADDR:end] != b"\xff" * len(hook):
        print(f"error: 0x{HOOK_ADDR:X}..0x{end - 1:X} is not free (0xFF) in the image", file=sys.stderr)
        return 2

    # copy the single displaced instruction from the user's own image into the hook
    hook[DISP_OFF:DISP_OFF + DISP_LEN] = img[PATCH_ADDR:PATCH_ADDR + DISP_LEN]

    # write the jump and the hook, then recompute the application CRC
    tramp = (0x78000000 | ((HOOK_ADDR - PATCH_ADDR) & 0x1FFFFFE)).to_bytes(4, "big")  # e_b 0x60000
    img[PATCH_ADDR:PATCH_ADDR + 4] = tramp
    img[HOOK_ADDR:end] = hook
    crc = ccmcan.fix_crc(img)

    probs = ccmcan.check(img)
    if probs:
        print("error: patched image fails the bootloader checks: " + "; ".join(probs), file=sys.stderr)
        return 2

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    open(a.out, "wb").write(bytes(img))
    print(f"patched {a.inp} -> {a.out}")
    print(f"  jump @0x{PATCH_ADDR:X} = {tramp.hex()} (e_b 0x{HOOK_ADDR:X}); hook {len(hook)} bytes @0x{HOOK_ADDR:X}")
    print(f"  recomputed application CRC @0x{ccmcan.CRC_ADDR:X} = 0x{crc:04X}")
    print("  image passes the bootloader acceptance checks. Flash it with flash.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
