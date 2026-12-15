# Adjustable DC charge current for the Ioniq 28 kWh CCM

A small firmware patch for the Charge Control Module (CCM, the CCS/PLC controller) of the
Hyundai Ioniq 28 kWh. During CCS DC charging, the driver can lower the charge current
by **tapping the brake pedal**, and raise it again by **tapping the accelerator pedal**. No
extra hardware is needed: the patch runs inside the CCM's own application.

The tools here read the CCM's code flash over CAN, add the patch to that read-out and flash the
result back over CAN. Everything goes through the CCM's own bootloader. No JTAG is needed for
the normal process.

> **Status: tested in a car at a real charger, works.** The patch was first tested on a bench
> CCM against a simulated charger ([pyPLC](https://github.com/uhi22/pyPLC)), then in a car at a
> real charger. So far this is one car and one firmware version. Use it at your own risk; read
> [Safety and recovery](#safety-and-recovery) first.

> **Update 2026-12-09: please re-flash if you used the first version (hook of 1162 bytes).**
> After a real power-up, that version never set up its pedal mailboxes: the CAN controller's
> mailbox memory holds random data after power-on, and the first version only reacted to an
> "inactive" mailbox. The pedals then did nothing and the limit stayed at 100 A. The bench tests
> had always run after a flash or a debugger reset, where that memory was already clean. The
> current hook (1322 bytes) checks that the mailboxes really are set up as its own, and first
> switches off all unused mailboxes above the application's range. To update: run `patch.py`
> again on your **original** read-out (`my_ccm_original.bin`) and flash the result with
> `flash.py`. `patch.py` refuses an already patched read-out.

## What the feature does

The idea comes from [ioniq-chargepower-reducer](https://github.com/uhi22/ioniq-chargepower-reducer),
an external STM32 board that sits on the CAN bus. This patch implements the same behaviour
natively in the CCM.

| You do | Effect |
|---|---|
| tap the **brake** pedal while DC charging | limit := current the charger delivers now − 10 A |
| tap the **accelerator** pedal while DC charging | limit := current the charger delivers now + 10 A |
| start a new charging session | limit := 100 A (the default) |
| (always, every 10 ms) | requested current := min(what the car requests, limit) |

- A **tap** is a press that is released within 1 s. Longer presses (holding the brake, driving)
  are ignored.
- Taps count only while energy is being transferred (the DIN 70121 *CurrentDemand* phase). Taps
  before or after it are ignored.
- The limit stays within **30 A … 200 A**. 200 A is above anything the car asks for, so at
  200 A nothing is reduced.
- **The patch only ever reduces.** It never requests more current than the car's battery
  management asks for. Raising the limit means only "reduce less".
- The default of 100 A at session start is a reduction only when the car asks for more than
  100 A. Two accelerator taps at 100 A bring the limit up to 120 A, and so on.
- You see the effect on the car's charging display and on the charger.

Why you might want it: a quieter charger, less heat, or staying below a current that is known to
trip a particular charger.

## Supported firmware

Only one CCM application version has been analysed. `patch.py` refuses any other version, and it
refuses an image that is already patched.

| Item | Value |
|---|---|
| Spare-part number (DID F187) | `91950G7200` |
| Software version (DID F195) | `103` |
| Hardware version (DID F193) | `101` |
| SHA-256 of the application region 0x8000..0xBFFFF | `e7bfc504a2ffce31c752e2d4fbc86d131c72ee6be7c1afdd0e7a76a2af48796d` |

Two units (from two different cars) had exactly this application. The hash only *identifies*
the version; it contains none of the vendor's firmware.

## What is in this folder

| File | Purpose |
|---|---|
| [`gui.py`](gui.py), [`gui.bat`](gui.bat) | **a simple window for all steps** (test connection, read out, patch, flash) with progress bar and remaining time. It runs the scripts below. |
| [`ping.py`](ping.py) | checks that the CCM answers: application or bootloader, part number, software version. Read-only, 1 s. |
| [`readout.py`](readout.py) | reads the flash of your CCM over CAN (bootloader service 0x23). With `--folder my_ccm`: code, data and shadow flash into `my_ccm/<date>_<MAC>/` with checksums. The code flash is the input for `patch.py` **and your recovery image**. |
| [`patch.py`](patch.py) | adds the patch to your read-out: checks the version, writes the jump and the hook, recomputes the application CRC. Offline, no CAN. |
| [`flash.py`](flash.py) | flashes an image (patched or your original) over CAN (~3 min on the bench, ~15 min at the OBD connector). Dry run by default. |
| [`ccmcan.py`](ccmcan.py) | shared helpers: ISO-TP, UDS, the bootloader's seed→key algorithm, image CRC and checks |
| [`requirements.txt`](requirements.txt) | the Python packages: `python -m pip install -r requirements.txt` |
| [`hook/hook_limiter.bin`](hook/hook_limiter.bin) | **the patch as bytes** (1322 bytes, placed at 0x60000) |
| [`hook/hook_limiter.S`](hook/hook_limiter.S), [`hook_common.inc`](hook/hook_common.inc), [`params.inc`](hook/params.inc) | the assembly source the bytes were built from, for information (PowerPC VLE) |
| [`hook/hook_limiter.lst`](hook/hook_limiter.lst) | disassembly of the hook |
| [`hook/simulate.py`](hook/simulate.py) | runs the hook's machine code in a CPU/FlexCAN/RAM model; 30 checks |
| [`docs/software_architecture.md`](docs/software_architecture.md) | **how the patch interacts with the original firmware**: hook point, signals in/out, timing, RAM, CAN mailboxes |
| [`docs/can_bootloader.md`](docs/can_bootloader.md) | the bootloader services used by the scripts: read-out, seed/key, flash sequence, image acceptance |
| [`docs/recovery.md`](docs/recovery.md) | what can go wrong and how to get back, including JTAG |

**Only our own bytes are published.** The patch consists of the hook (`hook/hook_limiter.bin`)
and a 4-byte jump. The jump overwrites one original instruction (at 0x9A3E), which the hook must
execute before it returns. `patch.py` copies that instruction **from your own read-out** into the
hook's reserved slot (offset 0x1D4, shipped as zeros). The CRC is computed from your image. The
vendor's firmware is never part of this repository; you read it from your own CCM.

## Signals in and out of the patch

| Direction | Signal | Where the patch gets it / puts it |
|---|---|---|
| in | accelerator pedal, CAN 0x200 byte 4 (pressed ≥ 0x40, released < 0x10) | own FlexCAN receive mailbox 56 |
| in | brake pedal, CAN 0x394 byte 6 bit 7 | own FlexCAN receive mailbox 57 |
| in | charging progress, CAN 0x5E9 byte 0 (0x3E = CurrentDemand) | the CCM's transmit buffer in RAM 0x4000_0164 |
| in | EVSE present current, CAN 0x5E5 bytes 6..7 (LE16, 0.1 A) | the CCM's transmit buffer in RAM 0x4000_0152 |
| in | target current requested by the car, CAN 0x59C bytes 4..5 (LE16, 0.1 A) | the CCM's copy in RAM 0x4000_AAE0 (BE16, 0.1 A) |
| out | **clamped target current** → *EVTargetCurrent* in the DIN 70121 CurrentDemandReq | written back to RAM 0x4000_AAE0, only ever lowered |

The patch sends no CAN frames and writes no non-volatile memory. Details:
[docs/software_architecture.md](docs/software_architecture.md).

## Requirements

- Python 3.8 or newer (Windows: python.org installer, tick "Add python.exe to PATH"; it includes
  tkinter for the GUI. Linux: `sudo apt install python3 python3-tk`), and the packages:
  `python -m pip install -r requirements.txt` (python-can, gs_usb, libusb-package)
- A CAN adapter at 500 kbit/s, connected to the CAN bus of the CCM:
  - **FYSETC UCAN / any gs_usb (candleLight) adapter**: the default and the only one tested.
    Also needs `python -m pip install gs_usb libusb-package`. On Windows the adapter must use the
    WinUSB driver (e.g. installed with Zadig).
  - **PEAK PCAN** (`--interface pcan --channel PCAN_USBBUS1`) and **SocketCAN** on Linux
    (`--interface socketcan --channel can0`): supported by python-can and should work. **Untested.**
- On the bench: a 12 V supply for the CCM, and a terminated CAN bus. In the car: the **OBD
  connector** (CAN-H pin 6, CAN-L pin 14, ground pin 5), car switched on (ignition on or READY),
  **not charging**, no other diagnostic tester active, and a stable 12 V supply during the flash
  (a charger on the 12 V battery helps).
- At the OBD connector the car's gateway forwards the diagnostic messages to the CCM. It is
  slower than the CCM's own bus and loses frames when they come too fast; the scripts handle
  that (see "Times" below).

## The easy way: the GUI

Windows: double-click `gui.bat`. Otherwise: `python gui.py`.

1. **Test connection.** Expected: `CCM answers: APPLICATION running`, part number `91950G7200`,
   software version `103`.
2. **1. Read out.** Creates `my_ccm/<date>_<MAC>/` next to the scripts with your code, data and
   shadow flash, checksums and `info.txt`. `my_ccm/` is in `.gitignore`: never publish its
   content.
3. **2. Patch.** The original read-out is filled in automatically; *Build patched image* writes
   `…_limiter.bin` into the same folder.
4. **3. Flash.** First with "Dry run" ticked, then without. Do not close the window or disconnect
   until it says `DONE`.

Back to stock: tab 3, choose your `…_codeflash.bin`, flash. Everything the GUI does can also be
done with the scripts, as described next.

## Step by step

All scripts do a **dry run** by default and only print what they would do. `--execute` makes
them talk to the bus.

**1. Read out your CCM** (the CCM is reset into the bootloader and back):

```
python readout.py --out my_ccm_original.bin --execute       # code flash only
python readout.py --folder my_ccm --execute                 # or: code, data, shadow flash into my_ccm/<date>_<MAC>/
```

Keep this file safe. It is your **recovery image**, the only way back to stock (step 5).

**2. Build the patched image** (offline):

```
python patch.py --in my_ccm_original.bin --out my_ccm_limiter.bin
```

It stops with an error if your CCM has a different software version or is already patched.

**3. Optional: run the simulator** (no hardware):

```
python hook/simulate.py
```

**4. Flash the patched image** (~3 min on the bench, ~15 min at the OBD connector):

```
python flash.py --file my_ccm_limiter.bin                  # dry run: checks the image
python flash.py --file my_ccm_limiter.bin --execute --yes  # real flash
```

Do not interrupt the power or the CAN connection while flashing. If it is interrupted anyway,
flash again; see [docs/recovery.md](docs/recovery.md). After the final reset the CCM runs the
patched application and sends its cyclic frames (0x5E5, 0x5E9, …) again.

**5. Back to stock** at any time, with your read-out from step 1:

```
python flash.py --file my_ccm_original.bin --execute --yes
```

**Times** (measured 2026-12-15):

| | CCM's own bus (bench) | car, OBD connector (through the gateway) |
|---|---|---|
| read-out, code flash | ~3 min | ~6 min |
| read-out, code + data + shadow flash | ~3.5 min | ~6.5 min |
| flash | ~3 min | ~15 min |

At the OBD connector the gateway loses frames if the scripts send them as fast as the CCM allows
(2 ms apart). `flash.py` then sends the affected block again and spaces the frames wider
(up to 16–20 ms), which makes the flash slower but reliable. In the car test 3 of 2827 blocks
were sent again; the flashed area read back byte-identical.

The key for the bootloader's security access is computed by the scripts. To check it on its own:
`python flash.py --seed 0x11223344`.

## How the patch works (short)

The CCM application calls its DIN 70121 charging state machine every 10 ms, also when it is not
charging. The patch replaces the first instruction of that state machine with a jump to the hook
at 0x60000, in a code-flash area that the original firmware leaves empty. Each time, the hook:

1. sets up two spare CAN receive mailboxes for the pedal frames, once after power-up, and again
   if they are not found as its own (the original firmware filters these frames out),
2. reads the pedal frames and detects taps,
3. reads the charging progress and the present current from the CCM's own transmit buffers,
4. computes the limit,
5. lowers the car's target current in RAM to the limit, if it is above it,
6. executes the overwritten original instruction and jumps back.

Later in the same 10 ms cycle, the original firmware builds the CurrentDemandReq message from
that RAM word. The charger therefore sees the reduced EVTargetCurrent, and the car's own request
on CAN is not changed. The full description is in [docs/software_architecture.md](docs/software_architecture.md).

## Test results (bench)

The CCM was flashed over CAN with `flash.py` and verified via JTAG. It ran against pyPLC as a
simulated charger with a simulated car requesting 80 A:

| Event | Limit | EVTargetCurrent sent to the charger |
|---|---|---|
| ramp up | 100 A | 80 A (not reduced) |
| brake tap | 70 A | 70 A |
| brake tap | 60 A | 60 A |
| accelerator tap | 70 A | 70 A |
| brake held > 1 s | 70 A | 70 A (ignored) |

Of 246 CurrentDemandReq messages, none carried an unreduced value after a tap. The read-out was
bench-tested too: 768 KiB in 182 s, byte-identical to the image flashed before.

The current version (1322 bytes) was tested after a real power-up of the bench CCM, with the
pedal frames at the car's rates (0x200 every 10 ms, 0x394 every 20 ms) and extra bus load:

- a 25-minute CurrentDemand phase with 99 random taps and long presses and a vehicle request
  changing between 20 and 150 A: none of 10341 CurrentDemandReq messages was above the limit or
  above the car's own request, and the patch ran in every 10 ms cycle;
- a scripted test: both pedals at once, very short taps (25 ms), fast tap series, taps down to
  the 30 A minimum, pedal frames missing for up to 60 s (the limit is kept; a press during which
  the frames stop for more than 0.5 s is ignored);
- three sessions in a row: each one starts at 100 A again.

**In the car (2026-12-15), at the OBD connector:** read-out, patch and flash work. With the GUI:
test connection, read-out (6 min), patch and flash dry run. The real flash ran with `flash.py`,
the script the GUI runs for it: 15 min, flashed area read back identical.

**In the car at a real charger:** the limiter works; the charge current follows the pedal taps.

**Not tested yet:**

- other cars and other CCM firmware versions (`patch.py` refuses other versions),
- PCAN and SocketCAN adapters.

## Safety and recovery

- The CCM's bootloader sits in a protected flash sector that a CAN flash never erases.
- An interrupted or failed flash leaves the application marked invalid. The CCM then stays in
  its bootloader, and you simply flash again. This case is recoverable over CAN.
- The one case that needs JTAG: a flashed image that is complete and accepted, but then crashes.
  The bootloader starts the application right away and has no time window for CAN. The published
  hook has been simulated, run on the bench, and reproduced byte-for-byte, so this is not
  expected. If it happens anyway, [docs/recovery.md](docs/recovery.md) describes the JTAG way
  back.
- Flash on the bench first if you can.

## License and disclaimer

Copyright (C) 2026 uhi22. This folder is free software: you can redistribute it and/or modify it
under the terms of the **GNU General Public License, version 3** or (at your option) any later
version. See [LICENSE](LICENSE).

**Disclaimer.** This is a research project, provided **"as is", without any warranty**, to the
extent permitted by law (see sections 15 and 16 of the GPL). Modifying the firmware of a
vehicle control unit may damage the unit, the vehicle's battery or the charging equipment. It may
void your warranty, and it may affect your vehicle's type approval and insurance. The patch has
been tested on a bench and in one car. You use it entirely at your own risk and are responsible for
complying with the laws of your country. Do not flash while the car is charging or driving.

"Hyundai" and "Ioniq" are trademarks of their owners and are used here only to name the vehicle
this work applies to. This project is not affiliated with or endorsed by them. No vendor firmware
is distributed here.
