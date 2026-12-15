#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
readout.py - read the flash of your own Ioniq 28 kWh CCM over CAN.

Uses the resident bootloader's ReadMemoryByAddress (service 0x23). No JTAG, no security
access: the bootloader answers 0x23 without a seed/key. The application itself does NOT
support 0x23, so the tool first switches the CCM into the bootloader (10 03, 10 02, like a
software update) and resets it back to the application (11 01) at the end. Nothing is written.

You need this file to build your patch: patch.py takes YOUR read-out as input, so the
vendor's firmware is never shipped in this repository (only your own unit provides it).

  23 14 <addr u32> <n> -> 63 <n bytes>     n <= 6 (the answer must fit one CAN frame)

Speed: ~4.7 KB/s on the CCM's own bus, ~2.3 KB/s at the car's OBD connector (through the
gateway). Code flash (768 KiB): ~3 min on the bench, ~6 min at the OBD connector.

Two ways to store the result:
  --folder my_ccm   (recommended, used by gui.py) reads code flash, data flash and shadow flash
                    into a new folder my_ccm/<date>_<MAC>/ with SHA256SUMS.txt and info.txt.
                    The MAC is taken from the unit's ID record in the data flash.
  --out FILE        code flash only, into FILE.

DEFAULT IS A DRY RUN. Add --execute. Use a bench setup, or a car that is NOT charging.

  python readout.py --folder my_ccm --execute
  python readout.py --out my_ccm.bin --execute
  python readout.py --out my_ccm.bin --execute --ref my_ccm.bin   # compare a second read-out
"""
import argparse
import datetime
import hashlib
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ccmcan

CHUNK = 6
RETRIES = 3
DATA_FLASH = (0x800000, 0x80FFFF)       # 64 KiB, unit data (EEPROM emulation)
SHADOW_FLASH = (0x200000, 0x203FFF)     # 16 KiB
# ID record in the data flash: "00", production date (BCD), MAC (6 bytes), "1104"
ID_RECORD = re.compile(rb"00([\x19\x20][\x00-\x99]{3})(.{6})1104", re.S)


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
        ccmcan.drain(bus)   # a response does not echo the address: never pair a late answer with a retry
    raise IOError(f"0x{addr:06X}: {last} after {RETRIES} tries")


class Progress:
    """--progress: '@progress <done> <total>' lines for gui.py."""

    def __init__(self, enabled, total):
        self.enabled, self.total, self.done, self.t = enabled, total, 0, 0.0

    def add(self, n):
        self.done += n
        if self.enabled and (time.time() - self.t > 0.25 or self.done >= self.total):
            self.t = time.time()
            print(f"@progress {self.done} {self.total}", flush=True)


def phase(a, name):
    if a.progress:
        print(f"@phase {name}", flush=True)


def read_range(tp, bus, start, end, label, prog):
    n = end - start + 1
    out = bytearray(n)
    t0 = time.time()
    mark = start + 0x10000
    for addr in range(start, end + 1, CHUNK):
        k = min(CHUNK, end + 1 - addr)
        out[addr - start:addr - start + k] = read_chunk(tp, bus, addr, k)
        prog.add(k)
        if addr + k >= mark:
            done = addr + k - start
            print(f"  {label} 0x{addr + k:06X}  {done * 100 // n:3d}%  {done / (time.time() - t0):.0f} B/s", flush=True)
            mark += 0x10000
    print(f"  {label} flash read in {time.time() - t0:.1f} s", flush=True)
    return out


def unit_id(dataflash):
    """(MAC 'xx-xx-xx-xx-xx-xx', production date) from the data flash, or (None, None)."""
    m = ID_RECORD.search(dataflash)
    if not m:
        return None, None
    d = m.group(1).hex()
    return "-".join(f"{b:02X}" for b in m.group(2)), f"{d[0:4]}-{d[4:6]}-{d[6:8]}"


def read_dids(uds):
    info = {}
    for did, name in ((0xF187, "part number"), (0xF195, "software version")):
        try:
            r = uds.request([0x22, did >> 8, did & 0xFF], expect_sid=0x62, label=name)
            info[name] = bytes(r[3:]).decode("ascii", "replace").strip()
            print(f"  {name} (DID {did:04X}): {info[name]}")
        except Exception as e:
            print(f"  {name} (DID {did:04X}): not read ({e})")
    return info


def write_folder(root, code, data, shadow, info):
    mac, prod = unit_id(data)
    tag = mac or "unknown-unit"
    now = datetime.datetime.now()
    folder = os.path.join(root, f"{now:%Y-%m-%d_%H%M}_{tag}")
    k = 2
    while os.path.exists(folder):
        folder = os.path.join(root, f"{now:%Y-%m-%d_%H%M}_{tag}_{k}")
        k += 1
    os.makedirs(folder)
    files = [(f"ccm_{tag}_codeflash.bin", code, "code flash 0x000000..0x0BFFFF"),
             (f"ccm_{tag}_dataflash.bin", data, "data flash 0x800000..0x80FFFF"),
             (f"ccm_{tag}_shadowflash.bin", shadow, "shadow flash 0x200000..0x203FFF")]
    sums = []
    for name, content, _ in files:
        with open(os.path.join(folder, name), "wb") as f:
            f.write(bytes(content))
        sums.append(f"{hashlib.sha256(bytes(content)).hexdigest()} *{name}")
    with open(os.path.join(folder, "SHA256SUMS.txt"), "w", newline="\n") as f:
        f.write("\n".join(sums) + "\n")
    app_sha = hashlib.sha256(bytes(code[ccmcan.APP_BASE:ccmcan.APP_END + 1])).hexdigest()
    lines = [f"CCM read-out {now:%Y-%m-%d %H:%M} with readout.py",
             f"MAC: {mac or 'not found'}   production date: {prod or '-'}",
             f"part number (F187): {info.get('part number', '-')}   software version (F195): "
             f"{info.get('software version', '-')}",
             f"application region 0x8000..0xBFFFF sha256: {app_sha}", ""]
    lines += [f"{name}: {what}" for name, _, what in files]
    try:
        import patch
        stock = app_sha == patch.STOCK_APP_SHA256
    except Exception:
        stock = False
    lines += ["", ("ORIGINAL firmware (the analysed version). Keep this folder: the code flash file is "
                   "your way back to the original firmware (flash.py --file <...>_codeflash.bin)."
                   if stock else
                   "NOT the original analysed firmware (already patched, or another version). For "
                   "patching and for going back to stock use your original read-out.")]
    with open(os.path.join(folder, "info.txt"), "w", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return folder, app_sha


def main():
    num = lambda s: int(s, 0)  # noqa: E731
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--folder", help="read code, data and shadow flash into a new folder <FOLDER>/<date>_<MAC>/")
    ap.add_argument("--out", help="code flash only: output .bin (full 768 KiB, base 0; unread = 0xFF)")
    ap.add_argument("--start", type=num, default=0x0, help="--out: first address (default 0x0)")
    ap.add_argument("--end", type=num, default=ccmcan.FLASH_SIZE - 1, help="--out: last address inclusive (default 0xBFFFF)")
    ap.add_argument("--ref", help="compare the code flash with this .bin")
    ap.add_argument("--interface", default="gs_usb", help="python-can interface (gs_usb=UCAN, socketcan, pcan, ...)")
    ap.add_argument("--channel", default="0")
    ap.add_argument("--bitrate", type=int, default=500000)
    ap.add_argument("--no-enter", action="store_true", help="the bootloader is already active")
    ap.add_argument("--no-reset", action="store_true", help="stay in the bootloader (no 11 01)")
    ap.add_argument("--progress", action="store_true", help="print @phase/@progress lines (for gui.py)")
    ap.add_argument("--execute", action="store_true", help="talk to the bus (default: dry-run)")
    a = ap.parse_args()

    if bool(a.folder) == bool(a.out):
        ap.error("give either --folder (recommended) or --out")
    if a.folder:
        a.start, a.end = 0, ccmcan.FLASH_SIZE - 1
    if not (0 <= a.start <= a.end < ccmcan.FLASH_SIZE):
        ap.error("need 0 <= start <= end <= 0xBFFFF")
    jobs = [("code", a.start, a.end)]
    if a.folder:
        jobs += [("data", *DATA_FLASH), ("shadow", *SHADOW_FLASH)]
    n = sum(e - s + 1 for _, s, e in jobs)
    print(f"plan: read {', '.join(f'{l} flash 0x{s:06X}..0x{e:06X}' for l, s, e in jobs)} ({n} bytes, "
          f"~{n / 4700 / 60:.0f} min on the bench, ~{n / 2300 / 60:.0f} min at the OBD connector); "
          f"write {'a new folder in ' + a.folder if a.folder else a.out}", flush=True)
    if not a.execute:
        print("dry-run: nothing sent. Add --execute (bench or a car that is NOT charging).")
        return 0

    res, info, rc = {}, {}, 0
    prog = Progress(a.progress, n)
    bus = ccmcan.open_bus(a.interface, a.channel, a.bitrate)
    try:
        tp = ccmcan.IsoTp(bus)
        uds = ccmcan.Uds(tp)
        if not a.no_enter:
            phase(a, "connect")
            if ccmcan.probe_state(tp, bus) == "app":
                info = read_dids(uds)
            phase(a, "bootloader entry")
            ccmcan.enter_bootloader(uds, bus)
        ccmcan.drain(bus)
        for label, s0, e0 in jobs:
            phase(a, f"read {label} flash")
            res[label] = read_range(tp, bus, s0, e0, label, prog)
    except Exception as e:
        print(f"\nFAILED: {e}", file=sys.stderr)
        rc = 1
    finally:
        if not a.no_reset:
            phase(a, "reset")
            try:
                ccmcan.Uds(ccmcan.IsoTp(bus)).request([0x11, 0x01], expect_sid=0x51, label="ECUReset")
                print("ECUReset sent: the CCM starts its application again")
            except Exception as e:
                print(f"ECUReset failed ({e}): switch the CCM off and on (ignition)", file=sys.stderr)
        bus.shutdown()
    if rc:
        return rc

    img = bytearray(b"\xff" * ccmcan.FLASH_SIZE)
    img[a.start:a.end + 1] = res["code"]
    if a.folder:
        folder, app = write_folder(a.folder, img, res["data"], res["shadow"], info)
        print(f"  application region 0x8000..0xBFFFF sha256: {app}")
        print(f"read-out folder: {os.path.abspath(folder)}")
    else:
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
