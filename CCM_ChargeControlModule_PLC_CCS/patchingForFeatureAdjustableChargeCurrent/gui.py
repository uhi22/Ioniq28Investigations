#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026  uhi22
"""
gui.py - simple window for the CCM patch tools: test connection, read out, patch, flash.

It runs ping.py, readout.py, patch.py and flash.py (the same scripts as on the command line)
and shows their output, the current step, a progress bar and the remaining time.

All files of a unit go into one folder: my_ccm/<date>_<MAC>/ next to this script (read-out,
checksums, info, patched image). The folder can be changed with "…".

Needs Python 3.8+ with tkinter (part of the python.org installer for Windows; Linux:
apt install python3-tk) and:  python -m pip install -r requirements.txt
Start:  python gui.py     (Windows: double-click gui.bat)
"""
import datetime
import glob
import hashlib
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "my_ccm")

RE_PROGRESS = re.compile(r"^@progress (\d+) (\d+)")
RE_PHASE = re.compile(r"^@phase (.+)")
RE_FOLDER = re.compile(r"^read-out folder: (.+)")


def stock_app_sha():
    m = re.search(r'STOCK_APP_SHA256 = "([0-9a-f]{64})"', open(os.path.join(HERE, "patch.py")).read())
    return m.group(1) if m else None


def is_stock(path):
    try:
        with open(path, "rb") as f:
            img = f.read()
        return len(img) >= 0xC0000 and hashlib.sha256(img[0x8000:0xC0000]).hexdigest() == stock_app_sha()
    except OSError:
        return False


def limiter_summary():
    try:
        txt = open(os.path.join(HERE, "hook", "params.inc")).read()
        p = {k: int(v, 16) for k, v in re.findall(r"\.set (\w+), (0x[0-9A-Fa-f]+)", txt)}
        return (f"Limiter: each charging session starts at {p['LIM_DEFAULT'] / 10:g} A; brake tap "
                f"−{p['LIM_STEP'] / 10:g} A, accelerator tap +{p['LIM_STEP'] / 10:g} A; "
                f"range {p['LIM_MIN'] / 10:g}–{p['LIM_MAX'] / 10:g} A.")
    except (OSError, KeyError):
        return ""


class Runner:
    """One script at a time as a subprocess; its output lines go through a queue."""

    def __init__(self):
        self.proc = None
        self.q = queue.Queue()

    def start(self, args):
        exe = sys.executable              # started with pythonw: run the scripts with python.exe
        if os.path.basename(exe).lower() == "pythonw.exe":
            cand = os.path.join(os.path.dirname(exe), "python.exe")
            exe = cand if os.path.isfile(cand) else exe
        cmd = [exe, "-u", os.path.join(HERE, args[0])] + args[1:]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                     errors="replace", bufsize=1, creationflags=flags)
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        return ["python"] + args

    def _pump(self, proc):
        for line in proc.stdout:
            self.q.put(("line", line.rstrip("\r\n")))
        self.q.put(("exit", proc.wait()))

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def kill(self):
        if self.running():
            self.proc.kill()


class App:
    def __init__(self, root):
        self.root = root
        self.runner = Runner()
        self.job = None
        self.phase = "working"
        self.folder = None
        self.log_lines = []
        self.t_start = self.t_prog0 = 0.0
        self.prog0 = 0
        root.title("Ioniq 28 CCM – adjustable charge current")
        root.geometry("900x680")
        root.minsize(720, 520)
        self._build()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self.poll)
        try:
            import can  # noqa: F401
        except ImportError:
            self.log("python-can is missing. Install with:\n  python -m pip install -r requirements.txt", "err")
            messagebox.showwarning("Missing package", "python-can is not installed. Install with\n\n"
                                   "python -m pip install -r requirements.txt\n\nand restart.")

    # ------------------------------------------------------------------ layout
    def _build(self):
        pad = dict(padx=6, pady=4)
        top = ttk.LabelFrame(self.root, text="CAN adapter")
        top.pack(fill="x", **pad)
        self.v_if, self.v_ch, self.v_br = tk.StringVar(value="gs_usb"), tk.StringVar(value="0"), tk.StringVar(value="500000")
        ttk.Label(top, text="Interface").grid(row=0, column=0, sticky="w", **pad)
        ttk.Combobox(top, textvariable=self.v_if, width=12,
                     values=["gs_usb", "pcan", "kvaser", "vector", "socketcan", "slcan"]).grid(row=0, column=1, **pad)
        ttk.Label(top, text="Channel").grid(row=0, column=2, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_ch, width=14).grid(row=0, column=3, **pad)
        ttk.Label(top, text="Bit rate").grid(row=0, column=4, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_br, width=9).grid(row=0, column=5, **pad)
        self.b_ping = ttk.Button(top, text="Test connection", command=self.do_ping)
        self.b_ping.grid(row=0, column=6, **pad)
        ttk.Label(top, foreground="#555", text="UCAN = gs_usb, channel 0.  Car: OBD connector (CAN-H pin 6, "
                  "CAN-L pin 14, GND pin 5), car switched on, NOT charging.").grid(
            row=1, column=0, columnspan=7, sticky="w", **pad)

        nb = ttk.Notebook(self.root)
        nb.pack(fill="x", **pad)
        self.buttons = [self.b_ping]
        nb.add(self._tab_readout(nb), text="1. Read out")
        nb.add(self._tab_patch(nb), text="2. Patch")
        nb.add(self._tab_flash(nb), text="3. Flash")

        st = ttk.Frame(self.root)
        st.pack(fill="x", **pad)
        self.v_status, self.v_eta = tk.StringVar(value="ready"), tk.StringVar()
        ttk.Label(st, textvariable=self.v_status, font=("TkDefaultFont", 10, "bold")).pack(side="left")
        ttk.Label(st, textvariable=self.v_eta).pack(side="right")
        pb = ttk.Frame(self.root)
        pb.pack(fill="x", **pad)
        self.bar = ttk.Progressbar(pb, mode="determinate", maximum=1000)
        self.bar.pack(side="left", fill="x", expand=True)
        self.b_cancel = ttk.Button(pb, text="Cancel", command=self.cancel, state="disabled")
        self.b_cancel.pack(side="left", padx=6)

        lf = ttk.Frame(self.root)
        lf.pack(fill="both", expand=True, **pad)
        self.text = tk.Text(lf, height=14, wrap="none", font=("Consolas" if os.name == "nt" else "Monospace", 9))
        sb = ttk.Scrollbar(lf, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set, state="disabled")
        self.text.tag_configure("err", foreground="#b00020")
        self.text.tag_configure("ok", foreground="#1b7f2a")
        self.text.tag_configure("cmd", foreground="#555")
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        bot = ttk.Frame(self.root)
        bot.pack(fill="x", **pad)
        ttk.Button(bot, text="Save log…", command=self.save_log).pack(side="right")
        ttk.Button(bot, text="Clear log", command=self.clear_log).pack(side="right", padx=6)

    def _file_row(self, parent, row, label, var, mode="open", types=None, on_pick=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(parent, textvariable=var, width=78).grid(row=row, column=1, sticky="we", padx=6, pady=4)

        def browse():
            cur = var.get()
            init = cur if os.path.isdir(cur) else (os.path.dirname(cur) if cur else WORK)
            if not os.path.isdir(init):
                init = HERE
            if mode == "dir":
                p = filedialog.askdirectory(initialdir=init)
            elif mode == "save":
                p = filedialog.asksaveasfilename(initialdir=init, defaultextension=".bin")
            else:
                p = filedialog.askopenfilename(initialdir=init, filetypes=types or [("all", "*.*")])
            if p:
                var.set(os.path.normpath(p))
                if on_pick:
                    on_pick()
        ttk.Button(parent, text="…", width=3, command=browse).grid(row=row, column=2, padx=6)
        parent.columnconfigure(1, weight=1)

    def _note(self, parent, text):
        ttk.Label(parent, wraplength=820, justify="left", text=text).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=6, pady=6)

    def _tab_readout(self, nb):
        f = ttk.Frame(nb)
        self._note(f, "Reads code flash, data flash and shadow flash of your CCM into a new folder "
                      "<folder>/<date>_<MAC>/ (with checksums and info.txt). Nothing is written to the CCM. "
                      "The CCM pauses its normal function during the read (about 3 min on the bench, about "
                      "6 min at the OBD connector) and restarts at the end. Keep this read-out: it is your "
                      "way back to the original firmware.")
        self.v_work = tk.StringVar(value=WORK)
        self._file_row(f, 1, "Folder", self.v_work, mode="dir")
        b = ttk.Button(f, text="Read out", command=self.do_readout)
        b.grid(row=2, column=1, sticky="w", padx=6, pady=6)
        self.buttons.append(b)
        return f

    def _tab_patch(self, nb):
        f = ttk.Frame(nb)
        self._note(f, "Adds the charge current limiter to the ORIGINAL code flash read-out of your unit. The "
                      "limiter is shipped as bytes; the one original instruction it needs is taken from your "
                      "read-out. An already patched or unknown read-out is refused. Takes a second, offline.")
        self.v_pin = tk.StringVar(value=self._newest_stock())
        self.v_pout = tk.StringVar(value=self._out_for(self.v_pin.get()))
        self._file_row(f, 1, "Original read-out", self.v_pin, types=[("code flash", "*codeflash*.bin *.bin")],
                       on_pick=lambda: self.v_pout.set(self._out_for(self.v_pin.get())))
        self._file_row(f, 2, "Patched image", self.v_pout, mode="save")
        ttk.Label(f, text=limiter_summary(), foreground="#555").grid(row=3, column=1, sticky="w", padx=6)
        b = ttk.Button(f, text="Build patched image", command=self.do_patch)
        b.grid(row=4, column=1, sticky="w", padx=6, pady=6)
        self.buttons.append(b)
        return f

    def _tab_flash(self, nb):
        f = ttk.Frame(nb)
        self._note(f, "Writes an image to the CCM through its CAN bootloader (erase, download, check, restart; "
                      "about 3 min). Only the application is written, the bootloader stays. To go back to the "
                      "original firmware, flash your read-out (…_codeflash.bin). Stable 12 V, car NOT "
                      "charging, do not disconnect while flashing.")
        self.v_ffile = tk.StringVar(value=self.v_pout.get() if os.path.isfile(self.v_pout.get()) else "")
        self._file_row(f, 1, "Image", self.v_ffile, types=[("image", "*.bin *.s19"), ("all", "*.*")])
        self.v_dry = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Dry run: only check the image, send nothing",
                        variable=self.v_dry).grid(row=2, column=1, sticky="w", padx=6)
        b = ttk.Button(f, text="Flash", command=self.do_flash)
        b.grid(row=3, column=1, sticky="w", padx=6, pady=6)
        self.buttons.append(b)
        return f

    def _newest_stock(self):
        root = self.v_work.get() if hasattr(self, "v_work") else WORK
        for p in sorted(glob.glob(os.path.join(root, "*", "*_codeflash.bin")), key=os.path.getmtime, reverse=True):
            if is_stock(p):
                return os.path.normpath(p)
        return ""

    @staticmethod
    def _out_for(inp):
        if not inp:
            return ""
        base = inp[:-len("_codeflash.bin")] if inp.endswith("_codeflash.bin") else os.path.splitext(inp)[0]
        return f"{base}_limiter.bin"

    # ------------------------------------------------------------------ actions
    def can_args(self):
        return ["--interface", self.v_if.get().strip(), "--channel", self.v_ch.get().strip(),
                "--bitrate", self.v_br.get().strip()]

    def do_ping(self):
        self.run("Test connection", ["ping.py"] + self.can_args())

    def do_readout(self):
        root = self.v_work.get().strip()
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Read out", f"Cannot create the folder:\n{root}\n{e}")
            return
        if not messagebox.askokcancel("Read out", "The CCM stops its normal function during the read-out "
                                      "(3–7 min) and restarts at the end.\n\nCar switched on and NOT charging?"):
            return
        self.run("Read out", ["readout.py", "--folder", root, "--progress", "--execute"] + self.can_args(),
                 on_done=self._readout_done)

    def _readout_done(self, rc):
        if not self.folder:
            return
        path = os.path.join(self.folder, "readout_log.txt")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(self.log_lines) + "\n")
        self.log(f"log saved: {path}", "ok")
        code = glob.glob(os.path.join(self.folder, "*_codeflash.bin"))
        if code and is_stock(code[0]):
            self.v_pin.set(os.path.normpath(code[0]))
            self.v_pout.set(self._out_for(self.v_pin.get()))
            self.log("original firmware recognised: the Patch tab is filled in", "ok")
        elif code:
            self.log("this read-out is NOT the original firmware (already patched or another version): "
                     "keep using your earlier original read-out for patching and recovery", "err")

    def do_patch(self):
        inp, out = self.v_pin.get().strip(), self.v_pout.get().strip()
        if not os.path.isfile(inp):
            messagebox.showerror("Patch", "Choose the original read-out (…_codeflash.bin).")
            return
        if not out:
            messagebox.showerror("Patch", "Choose a file name for the patched image.")
            return
        self.run("Patch", ["patch.py", "--in", inp, "--out", out],
                 on_done=lambda rc: rc == 0 and self.v_ffile.set(out))

    def do_flash(self):
        img = self.v_ffile.get().strip()
        if not os.path.isfile(img):
            messagebox.showerror("Flash", "Choose an image file (.bin).")
            return
        args = ["flash.py", "--file", img, "--progress"] + self.can_args()
        if not self.v_dry.get():
            if not messagebox.askyesno("Flash – write the CCM", (
                    f"Write\n{img}\nto the CCM now?\n\n"
                    "• your original read-out is saved\n"
                    "• stable 12 V, car NOT charging\n"
                    "• do not disconnect or close this window until it says DONE\n\n"
                    "If it is interrupted, the CCM stays in its bootloader; flashing again recovers it."),
                    icon="warning"):
                return
            args += ["--execute", "--yes"]
        self.run("Flash" + (" (dry run)" if self.v_dry.get() else ""), args, allow_cancel=self.v_dry.get())

    # ------------------------------------------------------------------ job handling
    def run(self, name, args, on_done=None, allow_cancel=True):
        if self.runner.running():
            return
        self.job = dict(name=name, on_done=on_done, allow_cancel=allow_cancel)
        self.folder, self.log_lines, self.phase = None, [], "working"
        self.t_start = time.time()
        self.bar.configure(mode="indeterminate", value=0)
        self.bar.start(15)
        self.v_status.set(f"{name}: starting")
        self.v_eta.set("")
        for b in self.buttons:
            b.configure(state="disabled")
        self.b_cancel.configure(state="normal")
        try:
            shown = self.runner.start(args)
        except OSError as e:
            self.log(f"cannot start {args[0]}: {e}", "err")
            self.on_exit(-1)
            return
        self.log("\n$ " + " ".join(shown), "cmd")

    def poll(self):
        try:
            while True:
                kind, val = self.runner.q.get_nowait()
                if kind == "line":
                    self.on_line(val)
                else:
                    self.on_exit(val)
        except queue.Empty:
            pass
        if self.job and self.runner.running():
            el = time.time() - self.t_start
            rest = self.v_eta.get().split("  ·  ", 1)[1] if "  ·  " in self.v_eta.get() else ""
            self.v_eta.set(f"elapsed {el // 60:.0f}:{el % 60:02.0f}" + (f"  ·  {rest}" if rest else ""))
        self.root.after(100, self.poll)

    def on_line(self, line):
        m = RE_PROGRESS.match(line)
        if m:
            done, total = int(m.group(1)), int(m.group(2))
            if str(self.bar.cget("mode")) != "determinate":
                self.bar.stop()
                self.bar.configure(mode="determinate")
                self.t_prog0, self.prog0 = time.time(), done
            self.bar.configure(value=1000 * done / max(1, total))
            dt = time.time() - self.t_prog0
            if dt > 3 and done > self.prog0:
                rem = (total - done) * dt / (done - self.prog0)
                el = time.time() - self.t_start
                self.v_eta.set(f"elapsed {el // 60:.0f}:{el % 60:02.0f}  ·  about {rem // 60:.0f}:{rem % 60:02.0f} remaining")
            self.v_status.set(f"{self.job['name']}: {self.phase} – {100 * done // max(1, total)} %")
            return
        m = RE_PHASE.match(line)
        if m:
            self.phase = m.group(1)
            self.v_status.set(f"{self.job['name']}: {self.phase}")
            return
        m = RE_FOLDER.match(line)
        if m:
            self.folder = m.group(1).strip()
        bad = line.startswith(("FAILED", "error", "ERROR", "Traceback", "NO ANSWER")) or "REJECTED" in line
        self.log(line, "err" if bad else None)

    def on_exit(self, rc):
        job, self.job = self.job, None
        self.bar.stop()
        self.bar.configure(mode="determinate", value=1000 if rc == 0 else self.bar.cget("value"))
        el = time.time() - self.t_start
        self.v_eta.set(f"took {el // 60:.0f}:{el % 60:02.0f}")
        result = "DONE" if rc == 0 else f"FAILED (exit code {rc})"
        self.v_status.set(f"{job['name']}: {result}")
        self.log(f"--- {job['name']}: {result}", "ok" if rc == 0 else "err")
        for b in self.buttons:
            b.configure(state="normal")
        self.b_cancel.configure(state="disabled")
        if job["on_done"]:
            job["on_done"](rc)

    def cancel(self):
        if not self.runner.running():
            return
        msg = "Stop the running operation?"
        if not self.job["allow_cancel"]:
            msg = ("Flashing is in progress. Stopping now leaves the CCM in its bootloader without a valid "
                   "application. It can be recovered by flashing again.\n\nReally stop?")
        elif self.job["name"] == "Read out":
            msg += "\n\nThe CCM may stay in its bootloader: switch the car off and on again to restart it."
        if messagebox.askyesno("Cancel", msg, icon="warning"):
            self.runner.kill()
            self.log("--- cancelled by the user", "err")

    def on_close(self):
        if self.runner.running():
            if not messagebox.askyesno("Quit", "An operation is still running. Stop it and quit?", icon="warning"):
                return
            self.runner.kill()
        self.root.destroy()

    # ------------------------------------------------------------------ log
    def log(self, line, tag=None):
        self.log_lines.append(line)
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n", tag or ())
        self.text.see("end")
        self.text.configure(state="disabled")

    def clear_log(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def save_log(self):
        p = filedialog.asksaveasfilename(initialdir=WORK if os.path.isdir(WORK) else HERE, defaultextension=".txt",
                                         initialfile=f"ccm_log_{datetime.datetime.now():%Y%m%d_%H%M}.txt")
        if p:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(self.text.get("1.0", "end"))


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if os.name == "nt" else "clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
