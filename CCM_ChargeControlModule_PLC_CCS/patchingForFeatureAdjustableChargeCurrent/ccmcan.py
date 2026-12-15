# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
#
# Shared helpers for the Ioniq 28 kWh CCM charge-current patch tools:
#   * a minimal ISO-TP (ISO 15765-2, 11-bit normal addressing) transport over python-can,
#   * a small UDS client,
#   * the CCM bootloader's SecurityAccess seed->key algorithm,
#   * code-flash image helpers (CRC-16, segment table, bootloader acceptance check).
#
# Reconstructed from analysis of the resident bootloader of the Ioniq 28 kWh CCM
# (NXP MPC5605B). Needs python-can; for the FYSETC UCAN (gs_usb) also gs_usb + libusb-package:
#   python -m pip install python-can gs_usb libusb-package
"""No warranty. See README.md and LICENSE. Bench equipment / a car that is NOT charging only."""

from __future__ import annotations

import os
import struct
import time

# ------------------------------------------------------------------ CAN bus
def open_bus(interface, channel, bitrate):
    """Open a python-can bus. For gs_usb (UCAN) put the libusb DLL on the search path first."""
    import can
    if interface == "gs_usb":
        try:
            import libusb_package
        except ImportError as e:
            raise SystemExit("gs_usb needs: python -m pip install gs_usb libusb-package") from e
        p = libusb_package.get_library_path()
        if p is not None:
            d = os.path.dirname(str(p))
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(d)
        return can.Bus(interface="gs_usb", channel=int(channel or 0), bitrate=bitrate)
    return can.Bus(interface=interface, channel=channel, bitrate=bitrate)


# ------------------------------------------------------------------ ISO-TP
class IsoTp:
    """ISO-TP (11-bit normal addressing) over a python-can Bus."""

    def __init__(self, bus, tx_id=0x733, rx_id=0x73B, pad=0x00, use_padding=True, verbose=False):
        self.bus = bus
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.pad = pad
        self.use_padding = use_padding
        self.verbose = verbose
        self.min_gap = 0.0      # s, lower bound for the consecutive-frame spacing (raised by flash.py
                                # when the car's gateway loses frames at the CCM's STmin of 2 ms)

    def _tx(self, data):
        import can
        d = bytearray(data)
        if self.use_padding:
            d += bytes([self.pad]) * (8 - len(d))
        if self.verbose:
            print(f"      CAN TX {self.tx_id:03X}  {d.hex(' ')}")
        self.bus.send(can.Message(arbitration_id=self.tx_id, data=bytes(d), is_extended_id=False))

    def _rx(self, timeout):
        end = time.time() + timeout
        while time.time() < end:
            m = self.bus.recv(timeout=max(0.0, end - time.time()))
            if m is None or m.is_extended_id or m.arbitration_id != self.rx_id:
                continue
            if self.verbose:
                print(f"      CAN RX {m.arbitration_id:03X}  {bytes(m.data).hex(' ')}")
            return bytes(m.data)
        return None

    def send(self, payload, timeout=1.0):
        n = len(payload)
        if n <= 7:
            self._tx(bytes([n]) + payload)
            return
        self._tx(bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF]) + payload[:6])
        bs, stmin = self._wait_fc(timeout)
        idx, sn, sent = 6, 1, 0
        while idx < n:
            self._tx(bytes([0x20 | (sn & 0x0F)]) + payload[idx:idx + 7])
            idx += 7
            sn = (sn + 1) & 0x0F
            sent += 1
            self._sleep_stmin(stmin)
            if bs and sent >= bs and idx < n:
                bs, stmin = self._wait_fc(timeout)
                sent = 0

    def _wait_fc(self, timeout):
        while True:
            f = self._rx(timeout)
            if f is None:
                raise TimeoutError("no flow-control frame from ECU")
            if (f[0] & 0xF0) == 0x30:
                fs = f[0] & 0x0F
                if fs == 1:
                    continue
                if fs == 2:
                    raise IOError("ECU flow control: overflow/abort")
                return f[1], f[2]

    def _sleep_stmin(self, stmin):
        s = 0.0
        if 0 < stmin <= 0x7F:
            s = stmin / 1000.0
        elif 0xF1 <= stmin <= 0xF9:
            s = (stmin - 0xF0) / 1_000_000.0
        s = max(s, self.min_gap)
        if s:
            time.sleep(s)

    def recv(self, timeout=2.0):
        f = self._rx(timeout)
        if f is None:
            return None
        pci = f[0] & 0xF0
        if pci == 0x00:
            return f[1:1 + (f[0] & 0x0F)]
        if pci == 0x10:
            total = ((f[0] & 0x0F) << 8) | f[1]
            data = bytearray(f[2:8])
            self._tx(bytes([0x30, 0x00, 0x00]))
            while len(data) < total:
                cf = self._rx(timeout)
                if cf is None:
                    raise TimeoutError("timeout during multi-frame receive")
                if (cf[0] & 0xF0) == 0x20:
                    data.extend(cf[1:8])
            return bytes(data[:total])
        return f


# ------------------------------------------------------------------ UDS
NRC = {0x11: "serviceNotSupported", 0x12: "subFunctionNotSupported",
       0x13: "incorrectMessageLengthOrInvalidFormat", 0x22: "conditionsNotCorrect",
       0x24: "requestSequenceError", 0x31: "requestOutOfRange", 0x33: "securityAccessDenied",
       0x35: "invalidKey", 0x36: "exceededNumberOfAttempts", 0x72: "generalProgrammingFailure",
       0x73: "wrongBlockSequenceCounter", 0x78: "responsePending"}


class NegativeResponse(Exception):
    def __init__(self, sid, nrc):
        self.sid, self.nrc = sid, nrc
        super().__init__(f"negative response to 0x{sid:02X}: NRC 0x{nrc:02X} ({NRC.get(nrc, '?')})")


class Uds:
    def __init__(self, isotp, p2=1.0, p2_star=50.0, verbose=False):
        self.tp = isotp
        self.p2 = p2
        self.p2_star = p2_star
        self.verbose = verbose

    def request(self, data, allow_nrc=(), expect_sid=None, label=""):
        data = bytes(data)
        if self.verbose:
            print(f"   -> {label or ('%02X' % data[0])}: {data.hex(' ')}")
        self.tp.send(data, timeout=self.p2_star)
        deadline = time.time() + self.p2
        while True:
            resp = self.tp.recv(timeout=max(self.p2, 0.3))
            if resp is None:
                if time.time() > deadline:
                    raise TimeoutError(f"no response to {label or ('%02X' % data[0])}")
                continue
            if resp and resp[0] == 0x7F:
                nrc = resp[2] if len(resp) > 2 else 0
                if nrc == 0x78:
                    deadline = time.time() + self.p2_star
                    continue
                if nrc in allow_nrc or "all" in allow_nrc:
                    return resp
                raise NegativeResponse(resp[1] if len(resp) > 1 else 0, nrc)
            if expect_sid is not None and resp and resp[0] != expect_sid:
                raise IOError(f"unexpected response 0x{resp[0]:02X}: {resp.hex(' ')}")
            if self.verbose:
                print(f"      <- {resp.hex(' ')}")
            return resp


CYCLIC_IDS = (0x5E5, 0x5E6, 0x5E8, 0x5E9)   # the CCM's 100 ms frames while the application runs


def app_running(bus, seconds=0.4):
    end = time.time() + seconds
    while time.time() < end:
        m = bus.recv(timeout=0.05)
        if m is not None and m.is_rx and not m.is_error_frame and m.arbitration_id in CYCLIC_IDS:
            return True
    return False


def drain(bus, seconds=0.2):
    """Discard frames for a while (a late answer must not be taken for the next request)."""
    end = time.time() + seconds
    while time.time() < end:
        bus.recv(timeout=0.02)


def probe_state(tp, bus, timeout=0.5):
    """Which software answers: 'boot' (bootloader), 'app' (application) or None (no answer).

    Sends ReadMemoryByAddress 23 14 00000000 01 (read-only). The bootloader answers 63 ..,
    the application does not support 0x23 and answers 7F 23 11. The bootloader outside its
    programming session (e.g. after an interrupted flash) answers 7F 23 24: also 'boot'.
    Unlike the cyclic 0x5E* frames this also works at the car's OBD connector (gateway).
    """
    drain(bus, 0.05)
    tp.send(bytes([0x23, 0x14, 0, 0, 0, 0, 1]))
    end = time.time() + timeout
    while time.time() < end:
        r = tp.recv(timeout=max(0.01, end - time.time()))
        if r is None:
            break
        if r[:1] == b"\x63":
            return "boot"
        if r[:2] == b"\x7f\x23" and len(r) >= 3 and r[2] != 0x78:
            return "app" if r[2] == 0x11 else "boot"
    drain(bus)
    return None


def enter_bootloader(uds, bus, timeout=8.0):
    """Application -> resident bootloader: 10 03, 10 02 (the CCM resets into the bootloader),
    then the 0x23 probe until the bootloader answers. Works on the CCM's own bus and at the
    car's OBD connector (where the cyclic 0x5E* frames are not visible)."""
    st = probe_state(uds.tp, bus)
    if st == "boot":
        print("  bootloader already active")
        return
    if st is None:
        raise RuntimeError("the CCM does not answer: check the wiring (OBD pins 6/14), "
                           "ignition on, bit rate")
    print("  application running -> 10 03, 10 02 (reset into the bootloader)")
    uds.request([0x10, 0x03], expect_sid=0x50, label="extended session")
    uds.request([0x10, 0x02], expect_sid=0x50, label="programming session")
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.3)
        if probe_state(uds.tp, bus) == "boot":
            print(f"  bootloader active after {time.time() - t0:.1f} s")
            return
    raise RuntimeError("the CCM did not switch to the bootloader")


# ------------------------------------------------------------------ SecurityAccess seed -> key
def _crc16(data, init=0xFFFF):
    crc = init & 0xFFFF
    for b in data:
        crc ^= b & 0xFF
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def key_from_seed(seed):
    """The bootloader's 32-bit SecurityAccess key for a 32-bit seed (service 0x27)."""
    seed &= 0xFFFFFFFF
    s0, s1, s2, s3 = (seed >> 24) & 0xFF, (seed >> 16) & 0xFF, (seed >> 8) & 0xFF, seed & 0xFF
    buf = [0x65, 0x96, s0, s1, s2, s3, 0xAC, 0x53]
    v = (((seed >> 1) | (seed << 31)) & 0xFFFFFFFF) if (bin(seed).count("1") & 1) else seed
    a, b, c, d = v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF, (v >> 24) & 0xFF
    m = s0 % 3
    if m == 0:
        w = (b << 24) | (a << 16) | (d << 8) | c
    elif m == 1:
        w = (a << 24) | (b << 16) | (c << 8) | d
    else:
        w = (c << 24) | (d << 16) | (a << 8) | b
    key = (w ^ (((_crc16(buf[0:6]) << 16) + _crc16(buf[2:8])) & 0xFFFFFFFF)) & 0xFFFFFFFF
    return key


# ------------------------------------------------------------------ code-flash image
FLASH_SIZE = 0xC0000          # 768 KiB code flash (base address 0)
APP_BASE = 0x8000             # the programmable application region ...
APP_END = 0xBFFFF             # ... 0x8000..0xBFFFF inclusive (boot sector 0..0x7FFF stays)
CRC_SEED_ADDR = 0x8013        # u16 CRC start value
CRC_ADDR = 0x801C             # u16 stored application CRC (CRC-16/MODBUS over the segments)
SEG_COUNT_ADDR = 0x801E       # u16 number of CRC segments
SEG_TABLE_ADDR = 0x8020       # count x { start u32, end u32 inclusive }
MARKER_ADDR = 0x80C0          # 8-byte "application valid" marker, written only by finalize
MARKER_LEN = 8


def _crc_table():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
        t.append(c)
    return t


_CRC_TABLE = _crc_table()


def u16(img, a):
    return struct.unpack_from(">H", img, a)[0]


def load(path):
    """Load a .bin (image from address 0) or S-record file into a full 768 KiB buffer."""
    raw = open(path, "rb").read()
    buf = bytearray(b"\xff" * FLASH_SIZE)
    if raw[:1] == b"S" and raw[1:2].isdigit():
        for line in raw.decode("latin-1").splitlines():
            line = line.strip()
            if len(line) < 4 or line[0] != "S" or line[1] not in "123":
                continue
            alen = {"1": 2, "2": 3, "3": 4}[line[1]]
            count = int(line[2:4], 16)
            rec = bytes.fromhex(line[2:4 + count * 2])
            if (sum(rec) & 0xFF) != 0xFF:
                raise ValueError("S-record checksum error")
            addr = int(line[4:4 + alen * 2], 16)
            buf[addr:addr + len(rec) - 1 - alen] = rec[1 + alen:-1]
        return buf
    if len(raw) > FLASH_SIZE:
        raise ValueError(f"{path}: larger than the code flash")
    buf[:len(raw)] = raw
    return buf


def segments(img):
    n = u16(img, SEG_COUNT_ADDR)
    return [(struct.unpack_from(">I", img, SEG_TABLE_ADDR + 8 * i)[0],
             struct.unpack_from(">I", img, SEG_TABLE_ADDR + 8 * i + 4)[0]) for i in range(n)]


def compute_crc(img):
    crc = u16(img, CRC_SEED_ADDR)
    for s, e in segments(img):
        for b in img[s:e + 1]:
            crc = (crc >> 8) ^ _CRC_TABLE[(crc ^ b) & 0xFF]
    return crc


def fix_crc(img):
    c = compute_crc(img)
    struct.pack_into(">H", img, CRC_ADDR, c)
    return c


def check(img):
    """Return a list of problems; empty means the bootloader's finalize will accept the image."""
    probs = []
    n = u16(img, SEG_COUNT_ADDR)
    if not 0 < n <= 32:
        return [f"implausible segment count {n}"]
    for s, e in segments(img):
        if not (APP_BASE <= s <= e <= APP_END):
            probs.append(f"segment 0x{s:X}..0x{e:X} outside 0x8000..0xBFFFF")
    if not probs and compute_crc(img) != u16(img, CRC_ADDR):
        probs.append(f"CRC mismatch: computed 0x{compute_crc(img):04X}, stored 0x{u16(img, CRC_ADDR):04X}")
    return probs


def app_payload(img):
    """Bytes to send over CAN: 0x8000.. last non-FF byte, marker blanked, doubleword aligned."""
    data = bytearray(img[APP_BASE:APP_END + 1])
    m = MARKER_ADDR - APP_BASE
    data[m:m + MARKER_LEN] = b"\xff" * MARKER_LEN
    end = len(data)
    while end > 0 and data[end - 1] == 0xFF:
        end -= 1
    return APP_BASE, bytes(data[:(end + 7) & ~7])
