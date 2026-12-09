#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
simulate.py - run the limiter hook (the exact assembled instructions, from hook_limiter.lst)
against a model of the FlexCAN controller and RAM, and self-test the behaviour.

The hook is hand-written PowerPC VLE assembly that can only run inside the CCM. This interpreter
executes it instruction by instruction so the logic and the safety properties can be checked off
the car. It is the same model used during development.

Checked on every tick: the hook exits via the jump back to 0x9A42 with r7 = 0x40000000 (the
original instruction's result), the non-volatile registers r1/r2/r13..r31 and LR unchanged,
interrupts (MSR[EE]) re-enabled, and NO memory write outside the hook's own state, the FlexCAN
registers/mailboxes it uses, and the 2 target-current bytes.

Note: hook_limiter.lst shows the original instruction at 0x601D4 (e_lis r7,0x4000). The shipped
hook_limiter.bin has those 4 bytes blank; patch.py fills them from your own firmware. The
simulation uses the real instruction, which is exactly what the patched firmware runs.

  python simulate.py
"""
import os
import random
import re
import sys

M32 = 0xFFFFFFFF
EE = 0x8000
HERE = os.path.dirname(os.path.abspath(__file__))

# Parameters baked into hook_limiter.bin (0.1 A units; addresses of the analysed version).
PARAMS = {
    "STATE": 0x4000E000, "CANB": 0xFFFC0000, "TICK": 0x40000CA4, "MAGIC": 0x50434C31,
    "TGT_ADDR": 0x4000AAE0, "TGT_LE": 0x0, "PROG_ADDR": 0x40000164, "PRES_ADDR": 0x40000152,
    "LIM_DEFAULT": 0x3E8, "LIM_STEP": 0x64, "LIM_MIN": 0x12C, "LIM_MAX": 0x7D0,
    "ACC_PRESS": 0x40, "ACC_REL": 0x10, "TAP_MAX": 0x3E8, "SIG_TO": 0x1F4, "PROG_CD": 0x3E,
    "CFG_RETRY": 0x3E8, "MB_MAXIDX": 0x39,
    "OFF_MB_ACC": 0x400, "OFF_RXIMR_ACC": 0x960, "OFF_MB_BRK": 0x410, "OFF_RXIMR_BRK": 0x964,
}
HOOK_ADDR = 0x60000


class SimError(Exception):
    pass


def sx16(v):
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def rotl(v, n):
    n &= 31
    return ((v << n) | (v >> (32 - n))) & M32 if n else v & M32


def mask(mb, me):  # IBM bit numbering
    m = 0
    for b in range(32):
        if (mb <= me and mb <= b <= me) or (mb > me and (b >= mb or b <= me)):
            m |= 1 << (31 - b)
    return m


class FlexCAN:
    def __init__(self, base, mcr=0x0001000D, garbage=None):
        self.base = base
        self.mcr = mcr | 0x00020000           # as the application leaves it: MAXMB 13, SRX_DIS
        self.iflag2 = 0
        self.mem = bytearray(0x1000)
        if garbage is not None:               # power-on: mailbox RAM and RXIMR hold random data
            rng = random.Random(garbage)
            self.mem[0x80:0x480] = bytes(rng.getrandbits(8) for _ in range(0x400))
            self.mem[0x880:0x980] = bytes(rng.getrandbits(8) for _ in range(0x100))
        self.frozen_ok = True
        self.locked = None                    # mailbox locked by a CS read, until a TIMER read

    def owns(self, a):
        return self.base <= a < self.base + 0x1000

    def read32(self, a):
        o = a - self.base
        if o == 0x00:
            return self.mcr
        if o == 0x08:
            self.locked = None
            return 0x1234
        if 0x80 <= o < 0x480 and (o - 0x80) % 16 == 0:
            self.locked = (o - 0x80) // 16
        if o == 0x2C:
            return self.iflag2
        return int.from_bytes(self.mem[o:o + 4], "big")

    def write32(self, a, v):
        o = a - self.base
        if o == 0x00:
            frz = (v & 0x40000000) and (v & 0x10000000)
            ack = 0x01000000 if (frz and self.frozen_ok) else 0
            self.mcr = (v & ~(0x08000000 | 0x01000000)) | ack | (0x08000000 if ack else 0)
            return
        if o == 0x2C:
            self.iflag2 &= ~v
            return
        if 0x880 <= o < 0x980 and not (self.mcr & 0x01000000):
            return
        self.mem[o:o + 4] = v.to_bytes(4, "big")

    def active_foreign(self, own, app_maxmb):
        """Mailboxes in the MAXMB range that are neither the application's nor ours, not INACTIVE."""
        return [n for n in range(app_maxmb + 1, (self.mcr & 0x3F) + 1)
                if n not in own and (self.mb(n)[0] >> 24) & 0xF]

    def mb(self, n):
        o = 0x80 + n * 16
        return int.from_bytes(self.mem[o:o + 4], "big"), int.from_bytes(self.mem[o + 4:o + 8], "big")

    def receive(self, can_id, data, mbs):
        if self.mcr & 0x09000000:
            return
        for n in mbs:
            if n > (self.mcr & 0x3F):
                continue
            cs, idw = self.mb(n)
            code = (cs >> 24) & 0xF
            rximr = int.from_bytes(self.mem[0x880 + n * 4:0x884 + n * 4], "big")
            if code not in (2, 4, 6) or ((can_id << 18) ^ idw) & rximr & 0x1FFC0000:
                continue
            o = 0x80 + n * 16
            full = code in (2, 6) and self.iflag2 & (1 << (n - 32))
            self.mem[o:o + 4] = ((6 if full else 2) << 24 | len(data) << 16).to_bytes(4, "big")
            self.mem[o + 4:o + 8] = (can_id << 18).to_bytes(4, "big")
            self.mem[o + 8:o + 16] = bytes(data) + bytes(8 - len(data))
            self.iflag2 |= 1 << (n - 32)
            return


class Cpu:
    def __init__(self, listing, can, write_ok):
        self.code = {}
        for line in listing.splitlines():
            m = re.match(r"\s*([0-9a-f]+):\s+((?:[0-9a-f]{2} )+)\s*(\S+)\s*(.*)$", line)
            if m:
                self.code[int(m.group(1), 16)] = (m.group(3), m.group(4).split("<")[0].strip())
        self.r = [0] * 32
        self.lr = self.msr = self.cr0 = 0
        self.ram = {}
        self.can = can
        self.write_ok = write_ok

    def rd(self, a, n):
        if self.can.owns(a):
            w = self.can.read32(a & ~3)
            return (w >> (8 * (4 - n - (a & 3)))) & ((1 << (8 * n)) - 1)
        return int.from_bytes(bytes(self.ram.get(a + i, 0) for i in range(n)), "big")

    def wr(self, a, n, v):
        for i in range(n):
            if not self.write_ok(a + i):
                raise SimError(f"write outside the allowed areas: 0x{a + i:08X}")
        if self.can.owns(a):
            if n != 4 or a & 3:
                raise SimError(f"non-word FlexCAN write at 0x{a:08X}")
            self.can.write32(a, v & M32)
            return
        for i, b in enumerate((v & ((1 << (8 * n)) - 1)).to_bytes(n, "big")):
            self.ram[a + i] = b

    def setcr(self, a, b, signed=False):
        if signed:
            a, b = (a - (1 << 32) if a & 0x80000000 else a), (b - (1 << 32) if b & 0x80000000 else b)
        self.cr0 = 4 if a < b else 2 if a > b else 1

    def reg(self, s):
        return int(s[1:])

    def run(self, entry, stop, max_steps=200000):
        pc = entry
        for _ in range(max_steps):
            if pc == stop:
                return
            if pc not in self.code:
                raise SimError(f"execution left the hook at 0x{pc:08X}")
            mn, ops = self.code[pc]
            o = [x.strip() for x in ops.split(",")] if ops else []
            nxt = pc + (2 if mn.startswith("se_") else 4)
            r = self.r

            def ea(s):
                m = re.match(r"(-?\d+)\((r\d+)\)", s)
                return (int(m.group(1)) + r[self.reg(m.group(2))]) & M32

            if mn == "e_lis":
                r[self.reg(o[0])] = (int(o[1], 0) & 0xFFFF) << 16
            elif mn == "e_or2i":
                r[self.reg(o[0])] |= int(o[1], 0) & 0xFFFF
            elif mn == "e_li":
                r[self.reg(o[0])] = int(o[1], 0) & M32
            elif mn == "e_add16i":
                r[self.reg(o[0])] = (r[self.reg(o[1])] + int(o[2], 0)) & M32
            elif mn in ("se_addi", "e_addi"):
                src = o[0] if mn == "se_addi" else o[1]
                r[self.reg(o[0])] = (r[self.reg(src)] + int(o[-1], 0)) & M32
            elif mn in ("e_lwz", "e_lhz", "e_lbz"):
                r[self.reg(o[0])] = self.rd(ea(o[1]), {"e_lwz": 4, "e_lhz": 2, "e_lbz": 1}[mn])
            elif mn in ("e_stw", "e_sth", "e_stb"):
                self.wr(ea(o[1]), {"e_stw": 4, "e_sth": 2, "e_stb": 1}[mn], r[self.reg(o[0])])
            elif mn == "stwx":
                self.wr((r[self.reg(o[1])] + r[self.reg(o[2])]) & M32, 4, r[self.reg(o[0])])
            elif mn == "cmplw":
                self.setcr(r[self.reg(o[0])], r[self.reg(o[1])])
            elif mn == "e_cmpl16i":
                self.setcr(r[self.reg(o[0])], int(o[1], 0) & 0xFFFF)
            elif mn == "e_cmp16i":
                self.setcr(r[self.reg(o[0])], sx16(int(o[1], 0)) & M32, signed=True)
            elif mn in ("and", "and.", "andc", "or", "add", "subf"):
                a, b = r[self.reg(o[1])], r[self.reg(o[2])]
                v = {"and": a & b, "and.": a & b, "andc": a & ~b, "or": a | b,
                     "add": a + b, "subf": b - a}[mn] & M32
                r[self.reg(o[0])] = v
                if mn == "and.":
                    self.setcr(v, 0, signed=True)
            elif mn == "e_and2i.":
                v = r[self.reg(o[0])] & (int(o[1], 0) & 0xFFFF)
                r[self.reg(o[0])] = v
                self.setcr(v, 0, signed=True)
            elif mn == "e_rlwinm":
                r[self.reg(o[0])] = rotl(r[self.reg(o[1])], int(o[2])) & mask(int(o[3]), int(o[4]))
            elif mn == "e_clrlwi":
                r[self.reg(o[0])] = r[self.reg(o[1])] & mask(int(o[2]), 31)
            elif mn == "e_clrrwi":
                r[self.reg(o[0])] = r[self.reg(o[1])] & mask(0, 31 - int(o[2]))
            elif mn == "mflr":
                r[self.reg(o[0])] = self.lr
            elif mn == "mtlr":
                self.lr = r[self.reg(o[0])]
            elif mn == "mfmsr":
                r[self.reg(o[0])] = self.msr
            elif mn == "wrteei":
                self.msr = (self.msr & ~EE) | (EE if int(o[0]) else 0)
            elif mn == "wrtee":
                self.msr = (self.msr & ~EE) | (r[self.reg(o[0])] & EE)
            elif mn in ("mbar", "se_isync"):
                pass
            elif mn == "se_blr":
                nxt = self.lr
            elif mn in ("e_b", "e_bl"):
                if mn == "e_bl":
                    self.lr = nxt
                nxt = int(o[0], 16)
            elif mn in ("e_beq", "e_bne", "e_blt", "e_bgt", "e_ble", "e_bge"):
                lt, gt, eq = self.cr0 == 4, self.cr0 == 2, self.cr0 == 1
                take = {"e_beq": eq, "e_bne": not eq, "e_blt": lt, "e_bgt": gt,
                        "e_ble": not gt, "e_bge": not lt}[mn]
                if take:
                    nxt = int(o[0], 16)
            else:
                raise SimError(f"unsupported instruction at 0x{pc:08X}: {mn} {ops}")
            pc = nxt & M32
        raise SimError("step limit exceeded (endless loop?)")


class Bench:
    def __init__(self, mcr=0x0001000D, garbage=None):
        self.p = PARAMS
        self.hook = HOOK_ADDR
        lst = open(os.path.join(HERE, "hook_limiter.lst")).read()
        p = self.p
        self.mbs = [(p[f"OFF_MB_{n}"] - 0x80) // 16 for n in ("ACC", "BRK")]
        self.can = FlexCAN(p["CANB"], mcr=mcr, garbage=garbage)
        self.app_maxmb = mcr & 0x3F
        allowed = (set(range(p["STATE"], p["STATE"] + 64)) | set(range(p["CANB"], p["CANB"] + 4))
                   | set(range(p["CANB"] + 0x2C, p["CANB"] + 0x30)))
        for n in self.mbs:
            allowed |= set(range(p["CANB"] + 0x80 + n * 16, p["CANB"] + 0x90 + n * 16))
            allowed |= set(range(p["CANB"] + 0x880 + n * 4, p["CANB"] + 0x884 + n * 4))
        for n in range(self.app_maxmb + 1, 64):   # control words of the mailboxes above the app's
            allowed |= set(range(p["CANB"] + 0x80 + n * 16, p["CANB"] + 0x84 + n * 16))
        if p.get("TGT_ADDR"):
            allowed |= {p["TGT_ADDR"], p["TGT_ADDR"] + 1}
        allowed = frozenset(a & M32 for a in allowed)
        self.cpu = Cpu(lst, self.can, lambda a: a in allowed)
        self.now = 0

    def tick(self, n=1):
        for _ in range(n):
            c = self.cpu
            c.ram.update({a: b for a, b in zip(range(0x40000CA4, 0x40000CA8), self.now.to_bytes(4, "big"))})
            sentinel = [0x1000 + i for i in range(32)]
            c.r = list(sentinel)
            c.r[1] = 0x4000FF00
            c.lr = 0x1E33A
            c.msr = EE | 0x0200
            c.run(self.hook, 0x9A42)
            if c.r[7] != 0x40000000:
                raise SimError(f"r7 = 0x{c.r[7]:08X} at exit, expected 0x40000000")
            for i in [1, 2] + list(range(13, 32)):
                if c.r[i] != (0x4000FF00 if i == 1 else sentinel[i]):
                    raise SimError(f"non-volatile r{i} changed")
            if c.lr != 0x1E33A:
                raise SimError("LR not restored")
            if not c.msr & EE:
                raise SimError("MSR[EE] not restored")
            if self.can.locked is not None:
                raise SimError(f"MB{self.can.locked} left locked at exit (CS read without TIMER read)")
            if self.can.active_foreign(self.mbs, self.app_maxmb):
                raise SimError(f"MBs {self.can.active_foreign(self.mbs, self.app_maxmb)} active in the "
                               "MAXMB range but neither the application's nor ours")
            self.now += 10

    def txbuf(self, progress, present):
        ram = self.cpu.ram
        ram[self.p["PROG_ADDR"]] = progress & 0xFF
        ram[self.p["PRES_ADDR"]], ram[self.p["PRES_ADDR"] + 1] = present & 0xFF, (present >> 8) & 0xFF

    def st(self, off, n):
        return self.cpu.rd(self.p["STATE"] + off, n)

    @property
    def limit(self):
        return self.st(4, 2)

    def target(self, v=None):
        a = self.p["TGT_ADDR"]
        if v is not None:
            self.cpu.ram[a], self.cpu.ram[a + 1] = (v & 0xFF, v >> 8) if self.p["TGT_LE"] else (v >> 8, v & 0xFF)
        lo, hi = self.cpu.ram.get(a, 0), self.cpu.ram.get(a + 1, 0)
        return lo | hi << 8 if self.p["TGT_LE"] else hi | lo << 8


def run_ms(b, ms, accel=0, brake=False, progress=None, present=None):
    for _ in range(ms // 10):
        b.can.receive(0x200, [0, 0, 0, 0, accel, 0, 0, 0], b.mbs)
        if b.now % 20 == 0:
            b.can.receive(0x394, [0, 0, 0, 0, 0, 0, 0x80 if brake else 0, 0], b.mbs)
        if b.now % 100 == 0 and progress is not None:
            b.txbuf(progress, present or 0)
        b.tick()


def selftest():
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(f"  {'ok  ' if cond else 'FAIL'} {name}")

    b = Bench()
    p = b.p
    lo, hi, step, dflt = p["LIM_MIN"], p["LIM_MAX"], p["LIM_STEP"], p["LIM_DEFAULT"]
    print(f"self-test (STATE 0x{p['STATE']:08X}, MBs {b.mbs}, target 0x{p['TGT_ADDR']:08X})")

    b.tick(50)
    check("no MB configuration before 1 s (application CAN init time)", b.st(50, 2) == 0)
    b.tick(60)
    check("MBs configured once after 1 s", b.st(50, 2) == 1)
    check("MBs armed EMPTY with exact mask and IDs", all(
        b.can.mb(n)[0] >> 24 == 4 and b.can.mb(n)[1] == i << 18
        and int.from_bytes(b.can.mem[0x880 + n * 4:0x884 + n * 4], "big") == 0x1FFC0000
        for n, i in zip(b.mbs, (0x200, 0x394))))
    check("controller left running (no freeze ack)", not b.can.mcr & 0x01000000)
    check("limit = default after reset", b.limit == dflt)

    run_ms(b, 100, brake=True)
    run_ms(b, 200)
    check("brake tap while idle is ignored (counted)", b.limit == dflt and b.st(44, 2) == 1)

    run_ms(b, 300, progress=0x02, present=0)
    check("start-up phase (progress < 0x3E): no session counted yet", b.st(48, 2) == 0)
    run_ms(b, 300, progress=0x3E, present=900)
    check("entering CurrentDemand counts a session", b.st(48, 2) == 1)
    run_ms(b, 200, progress=0x3E, present=900, brake=True)
    run_ms(b, 200, progress=0x3E, present=900)
    check("brake tap in CurrentDemand: limit = present - step", b.limit == 900 - step)
    run_ms(b, 300, progress=0x3F, present=800, accel=0x80)
    run_ms(b, 200, progress=0x3F, present=800)
    check("accelerator tap: limit = present + step (alive bit ignored)", b.limit == 800 + step)
    run_ms(b, 1500, progress=0x3E, present=900, brake=True)
    run_ms(b, 200, progress=0x3E, present=900)
    check("long brake press (> 1 s) is ignored", b.limit == 800 + step)
    run_ms(b, 300, progress=0x3E, present=lo + 50, accel=0)
    run_ms(b, 200, progress=0x3E, present=lo + 50, brake=True)
    run_ms(b, 200, progress=0x3E, present=lo + 50)
    check("lower clamp at LIM_MIN", b.limit == lo)
    run_ms(b, 200, progress=0x3E, present=hi - 50, accel=0x80)
    run_ms(b, 200, progress=0x3E, present=hi - 50)
    check("upper clamp at LIM_MAX", b.limit == hi)
    run_ms(b, 200, progress=0x3E, present=900, accel=0x30)
    run_ms(b, 200, progress=0x3E, present=900)
    check("accelerator below the press threshold is no tap", b.limit == hi)

    b.target(1750)
    run_ms(b, 10, progress=0x3E, present=900)
    check("target 175 A below the limit (200 A) is not changed", b.target() == 1750)
    run_ms(b, 200, progress=0x3E, present=900, brake=True)
    run_ms(b, 100, progress=0x3E, present=900)
    b.target(1750)
    run_ms(b, 10, progress=0x3E, present=900)
    check("target 175 A clamped to the limit (80 A)", b.target() == 800 and b.st(46, 2) >= 1)
    b.target(500)
    run_ms(b, 10, progress=0x3E, present=500)
    check("target below the limit is not changed (reduce only)", b.target() == 500)

    lim = b.limit
    run_ms(b, 100, progress=0x3E, present=900, accel=0x80)
    for _ in range(60):
        b.tick()
    check("pedal timeout clears a running press", b.st(16 + 8, 1) == 0 and b.st(16 + 9, 1) == 0)
    run_ms(b, 100, progress=0x3E, present=900)
    check("no tap after the timeout", b.limit == lim)

    lim = b.limit
    run_ms(b, 300, progress=0x7E, present=900)
    run_ms(b, 200, progress=0x7F, present=900, brake=True)
    run_ms(b, 200, progress=0x7E, present=900)
    check("after the session (0x7E): taps ignored, limit kept", b.limit == lim and b.st(48, 2) == 1)
    run_ms(b, 300, progress=0x02, present=0)
    check("next start-up resets the limit to the default", b.limit == dflt)
    run_ms(b, 300, progress=0x3E, present=600)
    run_ms(b, 200, progress=0x3F, present=600, brake=True)
    run_ms(b, 200, progress=0x3E, present=600)
    check("second session counted, taps act again", b.st(48, 2) == 2 and b.limit == 600 - step)

    for n in b.mbs:
        b.can.mem[0x80 + n * 16:0x84 + n * 16] = bytes(4)
    run_ms(b, 1100, progress=0x02, present=0)
    check("MBs re-configured after an application CAN re-init", b.st(50, 2) == 2)

    b.can.mcr = (b.can.mcr & ~0x3F) | 0x0D    # the application re-inits FlexCAN: MAXMB back to 13
    run_ms(b, 1100, progress=0x02, present=0)
    check("MBs re-configured when MAXMB no longer reaches them", b.st(50, 2) == 3
          and (b.can.mcr & 0x3F) == max(b.mbs))
    n = b.mbs[1]                              # a foreign ID in one of our mailboxes
    b.can.mem[0x84 + n * 16:0x88 + n * 16] = (0x123 << 18).to_bytes(4, "big")
    run_ms(b, 1100, progress=0x02, present=0)
    check("mailbox with a foreign ID re-configured", b.st(50, 2) == 4 and b.can.mb(n)[1] == 0x394 << 18)
    ncfg = b.st(50, 2)
    run_ms(b, 3000, progress=0x02, present=0)
    check("no re-configuration while the mailboxes are ours", b.st(50, 2) == ncfg)

    for seed in range(20):                    # power-on: random mailbox RAM
        g = Bench(garbage=seed)
        run_ms(g, 1100)
        if g.st(50, 2) != 1:
            break
        run_ms(g, 300, progress=0x3E, present=700)
        run_ms(g, 200, progress=0x3E, present=700, brake=True)
        run_ms(g, 200, progress=0x3E, present=700)
        if g.limit != 700 - step:
            break
    check("power-up with random mailbox RAM (20 seeds): set up once, other mailboxes INACTIVE, "
          "brake tap acts", g.st(50, 2) == 1 and g.limit == 700 - step
          and all((g.can.mb(i)[0] >> 24) & 0xF == 0 for i in range(g.app_maxmb + 1, 64) if i not in g.mbs))

    b2 = Bench(mcr=0x0001000F)
    run_ms(b2, 1100)
    check("MAXMB raised to reach our MBs (status bit 0x10)", (b2.can.mcr & 0x3F) == max(b2.mbs)
          and b2.st(43, 1) & 0x10)
    b3 = Bench()
    run_ms(b3, 1100)
    run_ms(b3, 200, brake=True)
    run_ms(b3, 200)
    check("no session (progress 0): tap ignored, limit default", b3.limit == dflt and b3.st(44, 2) == 1)
    b4 = Bench()
    b4.can.frozen_ok = False
    run_ms(b4, 1100)
    check("freeze timeout: flagged (0x02), controller released, EE restored", b4.st(43, 1) & 0x02
          and not b4.can.mcr & 0x10000000)

    failed = [n for n, ok in checks if not ok]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed"
          + ("" if not failed else "  FAILED: " + "; ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(selftest())
    except SimError as e:
        print(f"SIMULATION ERROR: {e}")
        sys.exit(1)
