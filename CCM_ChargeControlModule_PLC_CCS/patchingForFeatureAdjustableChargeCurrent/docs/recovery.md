# Safety and recovery

Before anything else: **make a read-out of your CCM with `readout.py` and keep it.** It is your
recovery image. No vendor firmware is published here, so nobody else can give you one.

## Flash layout and what a CAN flash touches

| Sector | Range | Content | CAN flash |
|---|---|---|---|
| 0 | 0x00000–0x07FFF | **bootloader** | never erased, never written (protected) |
| 1 | 0x08000–0x0BFFF | application header, **valid marker 0x80C0**, jump at 0x9A3E | erased + written |
| 2–6 | 0x0C000–0x5FFFF | application | erased + written |
| 7 | 0x60000–0x7FFFF | **the hook** at 0x60000 (blank in stock firmware) | erased + written |
| 8–9 | 0x80000–0xBFFFF | blank | erased |

Data flash (EEPROM emulation) and shadow flash are not touched. The device is not censored
(JTAG access is open).

## What happens when …

| Situation | Result | Way back |
|---|---|---|
| `flash.py` interrupted (power, cable, PC) before finalize | the application is marked invalid, so the CCM stays in its bootloader at every power-up | **over CAN:** run `flash.py` again (patched image or your read-out). `flash.py` notices that no application is running and talks to the bootloader directly |
| finalize refuses the image (CRC/header) | the same: no valid marker, stays in the bootloader | **over CAN**, as above. `flash.py` checks the image before sending, so this should not happen |
| patched CCM runs, but you want stock back | — | **over CAN:** `python flash.py --file my_ccm_original.bin --execute --yes` |
| patched CCM runs, but the limiter misbehaves | the CCM itself works and still accepts diagnostics | **over CAN**, as above |
| a finalized image **crashes** at start-up (CCM silent, no 0x5E* frames, no answer on 0x733) | the bootloader sees a valid marker and starts the application at once, which crashes and resets again. There is no CAN window | **JTAG**, see below |

The last row is the only case that needs JTAG. With the published hook it is not expected: the
code was simulated (26 checks, including exit state and memory writes), and the identical image
ran on the bench over full charging sessions. Signs that you are in this case: after the flash,
the CCM sends no cyclic frames (0x5E5, 0x5E9, …) and does not answer `3E 00` on 0x733, neither
after `flash.py`'s final reset nor after a power cycle.

## JTAG recovery

### Hardware

- Connector **CON3** on the CCM board, iSystem 14-pin MPC5xxx layout: 1 TDI, 3 TDO, 5 TCK,
  10 TMS, 9 NRESET, 11 VDD_HV (3.3 V, reference only), 2/4/6/12 GND. No nTRST, no JCOMP.
- I/O is 3.3 V, so an FT232H (or another 3.3 V JTAG adapter) connects directly.
- **Bridge CON12.** It disables the trigger of the external watchdog supervisor (U16). Without
  it, a halted CPU is reset within tens of milliseconds, and nothing can be programmed.
- NRESET is driven by the supervisor. Pull it low open-drain only, never drive it high.
- Supply the CCM from its own 12 V source, use short wires and a common GND.
- JTAG IDCODE of the MPC5605B: `0x06A4401D`.

### What has to be done

Two ways, both start from a halted CPU (reset-halt) with CON12 bridged:

**A. Smallest step: make the application invalid, then use CAN.** Erase only **sector 1**
(0x08000–0x0BFFF). That removes the valid marker at 0x80C0. At the next power-up the bootloader
stays in its CAN service loop, and you flash your read-out with `flash.py` as usual. The sector
is rewritten by that CAN flash anyway.

**B. Restore directly.** Erase sectors 1–9 and program 0x8000..0xBFFFF from your read-out over
JTAG. **Never erase sector 0** (the bootloader).

In both cases, unlock only the sectors you erase (LML/SLL or HBL lock bits), never the shadow
flash and never sector 0, and restore the lock registers afterwards. If you write several
sectors, erase sector 1 first and write the marker doubleword at 0x80C0 last. An interrupted
JTAG write then leaves an invalid application, which can still be flashed over CAN.

### Tools

- **Commercial debuggers with MPC5605B flash support** (e.g. iSystem winIDEA, PEmicro,
  Lauterbach) can erase and program the code flash directly from your read-out (.bin at address
  0, or convert it to S-record). Select only the application range 0x8000..0xBFFFF.
- **FT232H + OpenOCD.** Stock OpenOCD has no flash driver for this chip. In the investigation
  behind this patch, the following was done with OpenOCD Tcl scripts and is bench-proven: OnCE
  access through JTAGC IR 0x11, Nexus read/write (RWCS/RWA/RWD) and run control. Flash
  erase/program also works, by driving the C90LC flash controller registers through Nexus with
  the CPU halted (about 9 ms per doubleword at 2 MHz TCK, ~7 min for the application range).
  These scripts are not part of this folder (yet).

## Before flashing in the car

- Ignition on, **not charging**, no other tester connected, stable 12 V (battery charger).
- Do the read-out first and check that `patch.py` accepts it.
- Flash on a bench first if you can, where JTAG is easy to attach.
