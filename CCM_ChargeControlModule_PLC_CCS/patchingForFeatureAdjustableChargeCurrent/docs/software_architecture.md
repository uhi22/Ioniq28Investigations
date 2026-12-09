# How the patch interacts with the original CCM firmware

This document is for people who want to check or extend the patch. Addresses refer to the
analysed application version (see the [README](../README.md#supported-firmware)). The CPU is an
NXP MPC5605B (e200z0 core, PowerPC VLE instruction set, 768 KiB code flash at 0x0, 64 KiB SRAM
at 0x4000_0000).

## 1. Overview

```
                    original CCM application                        patch
 CAN 0x59C (car: target current) --Rx--> Com --> RAM 0x4000_AAE0 ----------+
 CAN 0x5E5/0x5E9 (CCM Tx) <------------- Com Tx buffers 0x4000_0152/0164 --+--> hook reads
 CAN 0x200/0x394 (pedals) --X (filtered out by the original Rx configuration)
                       \------------------------------> FlexCAN MB56/57 -----> hook reads
 10 ms charging runnable 0x34B6C
   -> DIN 70121 state machine 0x9A38
        0x9A3E: e_b 0x60000 ------------------------------------------> hook @0x60000
                                                                          clamp 0x4000_AAE0
        0x9A42 <---------------------------------------------- displaced instr. + e_b 0x9A42
        ... state machine ...
   -> 0x19682, 0x1B5CE, 0x1D214 -> CurrentDemandReq builder reads 0x4000_AAE0
        -> EXI -> SPI -> QCA7005 (HomePlug) -> charger
```

The patch adds **one call per 10 ms** to the CCM's application. It has no interrupt handler, no
task of its own and no init function, and it calls no function of the original firmware.

## 2. The hook point

The 10 ms charging runnable at 0x34B6C calls, in this order, `0x9444, 0x93E0, 0x94AC, 0x9A38,
0x19682, 0x1B5CE, 0x1D214, 0x1B276`. **0x9A38** is the DIN 70121 state machine. It runs every
10 ms from power-up, also when no charging session is active.

```
0x9A38  se_mflr r0 ; e_bl 0x1E32C   shared "save registers" helper: stack frame, r24..r31,
                                    then returns to 0x9A3E
0x9A3E  e_lis   r7,0x4000           <- replaced by  e_b 0x60000   (bytes 78 05 65 C2)
0x9A42  ...                         <- the hook jumps back here
```

- At 0x9A3E the stack frame and r24..r31 are already saved, so the hook can freely use the
  volatile registers r0, r3..r12, CTR, XER, CR0/1/5–7. It needs **no stack**.
- The state machine ends with a jump to the "restore registers" helper, never with `blr`, so LR
  at 0x9A3E is not used. The hook still restores it.
- Before it jumps back to 0x9A42, the hook executes the displaced instruction `e_lis r7,0x4000`.
  `patch.py` copies these 4 bytes from your read-out into the hook's slot at offset 0x1D4
  (0x601D4).

### Where the code goes, and the CRC

| What | Address | Size |
|---|---|---|
| jump | 0x9A3E | 4 bytes (replaces one instruction) |
| hook | 0x60000 .. 0x60529 | 1322 bytes, in flash sector 7, which the original firmware leaves erased (0xFF) |
| application CRC | 0x801C | 2 bytes, recomputed |

At finalize, the bootloader accepts an application only if a CRC-16/MODBUS over the segment table
(header 0x8020) matches the value at 0x801C. There is no signature. The hook at 0x60000 lies
outside all CRC segments, but the jump at 0x9A3E lies inside segment 1, so `patch.py` recomputes
the CRC (stock 0x7CE2 → patched 0x7DAA for the analysed version). Details:
[can_bootloader.md](can_bootloader.md#image-acceptance).

## 3. Signals into the patch

| Signal | Origin | How the patch reads it | Coding | Update |
|---|---|---|---|---|
| ms clock | state machine, `+10` per call | RAM **0x4000_0CA4** (u32, read only) | ms | 10 ms |
| accelerator pedal | vehicle, CAN **0x200** byte 4 | FlexCAN_0 **MB 56** (own mailbox) | 0..255; pressed ≥ 0x40, released < 0x10 | 10 ms |
| brake pedal | vehicle, CAN **0x394** byte 6 bit 7 | FlexCAN_0 **MB 57** (own mailbox) | 1 = pressed | 20 ms |
| charging progress | CCM's own CAN **0x5E9** byte 0 | Com Tx buffer, RAM **0x4000_0164** (u8, & 0xFE) | 0x0E start-up, **0x3E CurrentDemand**, 0x7E after the stop | 100 ms |
| EVSE present current | CCM's own CAN **0x5E5** bytes 6..7 | Com Tx buffer, RAM **0x4000_0152** (LE16) | 0.1 A | 100 ms |
| target current | vehicle, CAN **0x59C** bytes 4..5 (LE16, 0.1 A) | the CCM's copy, RAM **0x4000_AAE0** (BE16) | 0.1 A | 100 ms (on reception) |
| FlexCAN_0 MCR | 0xFFFC_0000 | register | ready, IRMQ, MAXMB | in mailbox setup |

Why the CCM's own transmit frames? The external STM32 reducer could learn the charge state only
from the CCM's frames on the bus. Inside the CCM the same values are in RAM, so the patch reads
the application's transmit buffers. The CCM does not receive its own frames, because self
reception is disabled (MCR.SRX_DIS = 1).

The transmit buffers keep their last values after a session (the present current stays frozen).
Therefore all pedal actions depend on progress = 0x3E.

## 4. Signals out of the patch

| Output | Where | When |
|---|---|---|
| **reduced target current** | RAM 0x4000_AAE0 (BE16, 0.1 A) → *EVTargetCurrent* of the DIN 70121 **CurrentDemandReq** | every 10 ms in which target > limit |
| FlexCAN mailbox setup | MCR (freeze/halt, MAXMB raised to 57), control word of MB 14..63 (set inactive), MB 56/57 control/ID words, RXIMR 56/57 (0xFFFC_0960..0967) | once after power-up (≥ 1 s), again only if the mailboxes are no longer set up as the hook's own (e.g. the app re-initialised FlexCAN) |
| Rx acknowledge | IFLAG2 bits 24/25; reading TIMER unlocks the mailbox | after each received pedal frame |
| state / diagnostics | RAM 0x4000_E000, 64 bytes (§7) | every call |
| CPU registers | r0, r3..r12, CR0 changed; r7 = 0x4000_0000 on exit (as the displaced instruction leaves it); LR restored; MSR[EE] restored | every call |

Not touched by the patch: the CAN frames the car sends or receives (0x59C on the bus is
unchanged), the CCM's transmit frames, flash/EEPROM, the original mailboxes MB0..13 and their
interrupts.

The "target current" word: the 0x59C receive path (Rx runnable 0x34BAA → 0x9FE0 → 0x9EAE →
`0x2FB04`) copies the Com signal to 0x4000_AAE0, but only when a new frame has arrived. Its
reader is the CurrentDemandReq builder at 0x1C4C8 (`e_lha` at 0x1C4FA), reached through 0x1D214.
In the same 10 ms runnable, 0x1D214 runs **after** the state machine. Order per cycle: hook
(clamp) → state machine → … → builder reads the clamped value.

A second reader (0x1CA18) only tests whether the value is 1..20 (0.1..2 A). Because of the
minimum limit of 30 A, the clamp never moves a value into that range.

## 5. Mailboxes for the pedal frames

The original CAN receive configuration does not accept 0x200 or 0x394, so FlexCAN discards them.
The patch adds its own mailboxes:

- **MB 56 (0x200)** and **MB 57 (0x394)**. They are in the IFLAG2 range and outside the
  application's interrupt-served mailboxes 0..15. The application's transmit path uses
  configured mailboxes below 14. Their interrupts stay masked (IMASK2 untouched), and the hook
  polls them every 10 ms.
- Individual receive masks (RXIMR, MCR.IRMQ = 1 in the application) and MAXMB can only be written
  in **freeze mode**. The setup:
  1. waits until 1 s after power-up, so the application has finished its CAN init;
  2. disables interrupts (MSR[EE] = 0);
  3. requests freeze (MCR.FRZ|HALT) and waits for FRZ_ACK, with a timeout;
  4. if MAXMB is below 57 (the application uses 13): sets the control word of every mailbox
     above MAXMB to INACTIVE, then raises MAXMB to 57. After a power-up these mailboxes hold
     random data (bench: codes 8 and 7, never INACTIVE); without this step they would come into
     range with random transmit or receive setups;
  5. for each mailbox: CS = INACTIVE, ID = id<<18, RXIMR = 0x1FFC_0000 (exact match), CS = EMPTY;
  6. clears the IFLAG2 bits, leaves freeze (restores MCR.FRZ as it was) and restores MSR[EE].

  The bus is paused for at most one frame time, normally once per power cycle.
- Every 10 ms the hook checks that the setup is still its own: MAXMB ≥ 57, and both mailboxes
  hold a receive code (EMPTY, FULL or OVERRUN) with the hook's ID. Otherwise (power-up, or the
  application re-initialised FlexCAN after a bus-off) the setup is repeated, at most once per
  second. Reading TIMER afterwards unlocks the mailbox whose control word was read.
  The first published version only tested for INACTIVE, so after a real power-up it never set
  up its mailboxes (fixed 2026-12-09).
- Reading a mailbox: IFLAG2 bit set → read CS (locks the MB), ID and data → write the IFLAG2 bit
  → read TIMER (unlocks) → ignore if the ID does not match.

## 6. Behaviour, one call every 10 ms

1. **Init on first call** after reset: if the state has no magic "PCL1", zero the 64 bytes and
   set limit := 100 A.
2. **Mailbox check** (§5).
3. Read present current and progress. **progress < 0x3E** (session start-up, or no session):
   limit := 100 A. **Entering 0x3E** counts a session.
4. Poll **0x200** → accelerator press/release (hysteresis 0x40/0x10). A tap (released within
   1 s) → limit := present + 10 A.
5. Poll **0x394** → brake. A tap → limit := present − 10 A.
6. **Timeouts**: if a pedal frame is missing for 500 ms, a running press is discarded.
7. **Clamp**: with interrupts disabled, read 0x4000_AAE0. If it is > limit, write the limit.
8. Execute the displaced instruction, jump back to 0x9A42.

A tap changes the limit only if progress = 0x3E (CurrentDemand). Otherwise it is only counted as
"ignored". The limit is always kept within 30..200 A.

The base of a tap is the **present** current (what the charger delivers), as in the STM32
reducer, not the target. If the charger delivers less than requested (charger-limited), a brake
tap therefore gives a real reduction of 10 A below what flows.

Difference from the STM32 reducer: the STM32 reducer reset the limit when progress *left 0*.
After a session the CCM stays at progress 0x7E until it is reset, so the patch resets the limit
during the whole start-up phase (progress < 0x3E). The limit is kept after a session ends (0x7E)
and is set back to 100 A at the start of the next session.

### Build parameters of the published bytes

| Parameter | Value |
|---|---|
| default limit / step | 100 A / 10 A |
| limit range | 30 A … 200 A |
| tap | press shorter than 1 s |
| pedal signal timeout | 500 ms |
| mailbox setup: first attempt / retry | 1 s after reset / every 1 s at most |
| state address | 0x4000_E000 |
| CAN controller | FlexCAN_0 (0xFFFC_0000), MB 56/57 |

All of them are in [`hook/params.inc`](../hook/params.inc). The values are in 0.1 A and ms.

## 7. RAM used: state block at 0x4000_E000

64 bytes in SRAM, never written by the application. The application's C start-up does not
initialise the range 0x4000_DED8..E10B. It was intended for eMIOS input-capture channels 4..n
that this configuration does not use (4 channels). No code, small-data or data reference points
into it, and it was zero in all RAM surveys (idle, charging, after the stop). The state stayed
intact over a full bench charging session. The main stack starts at 0x4000_E2E0.

All fields can be read over JTAG/Nexus while the CCM runs:

| Offset | Field |
|---|---|
| 0 | magic `0x50434C31` ("PCL1") |
| 4 | u16 **limit** (0.1 A) |
| 6 | u16 EVSE present current as read (0.1 A) |
| 8 | u32 unused |
| 12 | u32 time of the last mailbox setup (ms) |
| 16 | accelerator: u32 press time, u32 last frame time, u8 pressed, u8 valid, u16 tap count |
| 28 | brake: same layout |
| 40 | u8 progress (& 0xFE) |
| 41 | u8 unused |
| 42 | u8 last accelerator raw value |
| 43 | u8 **status**: 0x01 CAN controller not ready, 0x02 freeze timeout, 0x04 unfreeze timeout, 0x08 IRMQ = 0, 0x10 MAXMB raised (normal) |
| 44 | u16 taps outside CurrentDemand (ignored) |
| 46 | u16 calls in which the target was reduced |
| 48 | u16 sessions (entries into CurrentDemand) |
| 50 | u16 successful mailbox setups |
| 52 | u32 call counter (heartbeat, +100 per second) |
| 56 | u16 target current seen before the clamp |

## 8. Assumptions and limits

- **Rx runnable vs. charging runnable.** If the 0x59C receive runnable preempted the charging
  runnable between the hook and the CurrentDemandReq builder, one message could carry the
  unclamped value. On the bench, both ran at the same task stack depth, and pyPLC's log of 246
  requests showed no unclamped value after a tap. A stricter variant would put a second jump at
  the reader (0x1C4FA).
- **Torn reads** of the 2-byte present current would need the writer to be preempted between the
  two bytes. The effect would be bounded by reduce-only and by the 30..200 A range.
- **Pedal frames while charging**: it is not yet confirmed that the car sends 0x200/0x394 while
  it is charging and not READY (field test).
- **One firmware version.** All addresses belong to the analysed version. `patch.py` checks the
  version by hash and refuses others.

## 9. Verification

- [`hook/simulate.py`](../hook/simulate.py) executes the hook's machine code (decoded from
  [`hook/hook_limiter.lst`](../hook/hook_limiter.lst)) against a model of the CPU, FlexCAN and
  RAM, 26 checks. Among them: no setup before 1 s, exact masks, controller released, taps ignored
  when idle, session counting, brake/accelerator taps, long press ignored, min/max clamp,
  reduce-only, pedal timeout, after-session behaviour, re-setup after a CAN re-init, freeze
  timeout.

  On every simulated call it checks that the hook exits to 0x9A42 with r7 = 0x4000_0000, that
  LR, r1, r2 and r13..r31 are preserved and MSR[EE] is restored, and that **nothing is written**
  outside the state block, the hook's own FlexCAN registers/mailboxes and the 2 target bytes.
- Bench: CAN flash plus JTAG verify, then a pyPLC session (see the README).
- `patch.py` applied to a stock read-out reproduces the bench-tested image byte for byte.

## 10. Rebuilding the hook

Not needed to use the patch: the bytes are in `hook/hook_limiter.bin`. Rebuilding needs GNU
binutils with PowerPC VLE support (`powerpc-linux-gnu-as -mvle`, e.g. Ubuntu's
`binutils-powerpc-linux-gnu` 2.42):

```
as -mvle -mregnames -o hook.o hook_limiter.S        # hook_common.inc and params.inc alongside
ld -T hook.ld -o hook.elf hook.o
objcopy -O binary -j .hook  hook.elf hook.bin       # -> 1322 bytes at 0x60000
objcopy -O binary -j .tramp hook.elf tramp.bin      # -> 78 05 65 C2 at 0x9A3E
```

with `hook.ld`:

```
ENTRY(hook_entry)
SECTIONS {
  .tramp 0x9A3E : { *(.text.tramp) }
  .hook 0x60000 : { *(.text.hook) }
  /DISCARD/ : { *(*) }
}
```

The result equals `hook/hook_limiter.bin` except for the 4 bytes at offset 0x1D4: there the
assembler puts the displaced instruction, which the published file leaves as zeros. If you
change a parameter, also update `PARAMS` in `simulate.py`, regenerate the listing with
`objdump -d -M vle hook.elf`, run the simulator, and adapt `patch.py` (it checks the hook's
reserved slot and size).
