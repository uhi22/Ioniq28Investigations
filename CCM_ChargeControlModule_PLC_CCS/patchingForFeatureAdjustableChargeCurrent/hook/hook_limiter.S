# Pedal-controlled charge current limiter, native in the CCM application.
# Port of uhi22/ioniq-chargepower-reducer src/pedalhandler.c + the 0x59C clamp of
# src/canhandler.c (the external STM32 MITM), see ../docs/software_architecture.md.
#
#   brake tap        -> limit = EVSE present current - LIM_STEP
#   accelerator tap  -> limit = EVSE present current + LIM_STEP
#   before CurrentDemand -> limit = LIM_DEFAULT      (progress < 0x3E: session start-up)
#   limit range LIM_MIN..LIM_MAX; taps only count during CurrentDemand (progress = 0x3E);
#   a tap is a press released within TAP_MAX ms.
#   Every tick: target current := min(target current, limit)   (reduce only, never raise)
#
# Runs every 10 ms, called from the DIN 70121 FSM entry (see hook_common.inc).
# Inputs:
#   0x200 B4 accelerator, 0x394 B6.7 brake: vehicle frames the app accepts nowhere else, from
#     2 spare FlexCAN Rx message buffers (MB 32..63, polled, no interrupt). The MBs are set
#     up in freeze mode (RXIMR is writable only there), once after reset and again whenever
#     one of them is found INACTIVE (app re-initialised the controller).
#   progress (0x5E9 B0 & 0xFE) and EVSE present current (0x5E5 B6..B7, LE16, 0.1 A): read from
#     the app's Com Tx buffers in RAM (PROG_ADDR, PRES_ADDR; bench 2026-12-08). Version 1
#     received them back by FlexCAN self-reception, but the app runs with MCR.SRX_DIS = 1.
#
# With TGT_ADDR = 0 the hook only observes (pedal recognition, taps, limit; no clamp):
# for the first bench run, before the target-current variable is pinned.

        .include "hook_common.inc"

# FlexCAN registers (offsets from CANB)
        .set MCR,    0x00
        .set TIMER,  0x08
        .set IFLAG2, 0x2C              # MB32..63, bit (n-32), write 1 to clear
        .set MCR_MDIS,   0x80000000
        .set MCR_FRZ,    0x40000000
        .set MCR_HALT,   0x10000000
        .set MCR_NOTRDY, 0x08000000
        .set MCR_FRZACK, 0x01000000
        .set MCR_IRMQ,   0x00010000    # "BCC": individual Rx masks (RXIMR) in use
        .set CS_EMPTY,   0x04000000    # Rx MB, CODE = EMPTY, standard ID
        .set MASK_EXACT, 0x1FFC0000    # all 11 ID bits must match

# State in RAM (STATE, zeroed and initialised on the first tick after reset)
        .set S_MAGIC,    0
        .set S_LIMIT,    4             # u16, current limit, 0.1 A
        .set S_PRESENT,  6             # u16, EVSE present current (Tx buffer of 0x5E5), 0.1 A
        .set S_TEVSE,    8             # u32, unused (v1: ms of the last 0x5E5)
        .set S_TCFG,    12             # u32, ms of last MB (re)configuration attempt
        .set S_ACC,     16             # pedal record, accelerator
        .set S_BRK,     28             # pedal record, brake
        .set   P_TPRESS,  0            #   u32, ms of the press
        .set   P_TRX,     4            #   u32, ms of the last frame
        .set   P_PRESSED, 8            #   u8
        .set   P_VALID,   9            #   u8, 0 after SIG_TO ms without frame
        .set   P_NTAPS,  10            #   u16, tap counter
        .set S_PROG,    40             # u8, progress (Tx buffer of 0x5E9, B0 & 0xFE)
        .set S_FLAGS,   41             # u8, unused (v1: bit0 0x5E5 received)
        .set S_ACCRAW,  42             # u8, last accelerator value
        .set S_STATUS,  43             # u8, diagnostic bits ST_*
        .set S_NIGN,    44             # u16, taps outside CurrentDemand (ignored)
        .set S_NLIM,    46             # u16, ticks in which the target was reduced
        .set S_NSESS,   48             # u16, session starts
        .set S_NCFG,    50             # u16, successful MB configurations
        .set S_NTICK,   52             # u32, hook executions (heartbeat)
        .set S_TARGET,  56             # u16, target current seen before the clamp
        .set S_SIZE,    64
        .set ST_NOTREADY, 0x01         # controller disabled/frozen when we wanted to configure
        .set ST_FRZTO,    0x02         # freeze request timed out
        .set ST_UNFRZTO,  0x04         # leaving freeze timed out
        .set ST_NOIRMQ,   0x08         # MCR.IRMQ=0: global masks apply, RXIMR ignored
        .set ST_MAXMB,    0x10         # MCR.MAXMB was raised to reach our MBs

        .macro COUNT16 off             # u16 counter += 1 (uses r0; se_addi: no rA=0 case)
        e_lhz   r0, \off(r3)
        se_addi r0, 1
        e_sth   r0, \off(r3)
        .endm

        .macro STATUS bits             # S_STATUS |= bits (uses r0)
        e_lbz   r0, S_STATUS(r3)
        e_or2i  r0, \bits
        e_stb   r0, S_STATUS(r3)
        .endm

        .macro POLL off, bit, idw      # -> r9 CS (0 = nothing), r10 B0..B3, r11 B4..B7
        e_li    r6, \off
        LI32    r7, \bit
        LI32    r8, \idw
        e_bl    mb_poll
        .endm

        .macro MBCFG off, rximr, idw   # r0 = 0, r9 = CS_EMPTY, r10 = MASK_EXACT; uses r7
        e_stw   r0, \off(r4)           # CODE = INACTIVE while changing
        LI32    r7, \idw               # (not r11: it holds the saved MSR)
        e_stw   r7, \off+4(r4)
        e_stw   r10, \rximr(r4)
        e_stw   r9, \off(r4)           # CODE = EMPTY: armed
        .endm

        .macro DLC_ATLEAST n, skip     # r9 = CS
        e_rlwinm r0, r9, 16, 28, 31
        e_cmpl16i r0, \n
        e_blt   \skip
        .endm

# ---------------------------------------------------------------------------------------
        .section .text.tramp, "ax"
        e_b     hook_entry              # placed at 0x9A3E, replaces e_lis r7,0x4000

        .section .text.hook, "ax"
        .globl  hook_entry
hook_entry:
        mflr    r12
        LI32    r3, STATE
        LI32    r4, CANB
        LI32    r5, TICK
        e_lwz   r5, 0(r5)               # now: ms counter of the FSM (+10 per tick)

        # first tick after reset: zero the state, limit = default
        e_lwz   r6, S_MAGIC(r3)
        LI32    r7, MAGIC
        cmplw   r6, r7
        e_beq   .Linit_done
        e_li    r6, 0
        e_li    r8, S_SIZE
.Lzero: e_add16i r8, r8, -4
        stwx    r6, r3, r8
        e_cmpl16i r8, 0
        e_bne   .Lzero
        e_stw   r7, S_MAGIC(r3)
        e_li    r6, LIM_DEFAULT
        e_sth   r6, S_LIMIT(r3)
.Linit_done:
        e_lwz   r6, S_NTICK(r3)
        e_add16i r6, r6, 1
        e_stw   r6, S_NTICK(r3)

        e_bl    cfg_check

        # EVSE present current: Tx buffer of 0x5E5, B6..B7 LE16, 0.1 A
        LI32    r6, PRES_ADDR
        e_lbz   r0, 0(r6)
        e_lbz   r7, 1(r6)
        e_rlwinm r7, r7, 8, 16, 23
        or      r0, r0, r7
        e_sth   r0, S_PRESENT(r3)

        # progress: Tx buffer of 0x5E9, B0 & 0xFE (bit 0 toggles).
        # Before CurrentDemand (< PROG_CD) the limit is the default; entering it counts a session.
        # After the session the app stays at 0x7E until reset, so "leaves 0" is no session marker.
        LI32    r6, PROG_ADDR
        e_lbz   r6, 0(r6)
        e_rlwinm r6, r6, 0, 24, 30      # & 0xFE
        e_lbz   r7, S_PROG(r3)
        e_stb   r6, S_PROG(r3)
        e_cmpl16i r6, PROG_CD
        e_bge   .Lprog_cd
        e_li    r0, LIM_DEFAULT
        e_sth   r0, S_LIMIT(r3)
        e_b     .Lprog_done
.Lprog_cd:
        e_bne   .Lprog_done             # > PROG_CD: session ended, keep everything
        e_cmpl16i r7, PROG_CD
        e_bge   .Lprog_done             # was already in (or past) CurrentDemand
        COUNT16 S_NSESS
.Lprog_done:

        # 0x200: accelerator B4, pressed >= ACC_PRESS, released < ACC_REL (hysteresis)
        POLL    OFF_MB_ACC, BIT_ACC, IDW_ACC
        e_cmpl16i r9, 0
        e_beq   .Lno_acc
        DLC_ATLEAST 5, .Lno_acc
        e_rlwinm r0, r11, 8, 24, 31     # B4
        e_stb   r0, S_ACCRAW(r3)
        e_lbz   r6, S_ACC+P_PRESSED(r3)
        e_li    r7, ACC_PRESS
        e_cmpl16i r6, 0
        e_beq   .Lacc_thr
        e_li    r7, ACC_REL
.Lacc_thr:
        cmplw   r0, r7
        e_li    r7, 1
        e_bge   .Lacc_upd
        e_li    r7, 0
.Lacc_upd:
        e_add16i r6, r3, S_ACC
        e_bl    pedal_update
        e_cmpl16i r7, 0
        e_beq   .Lno_acc
        e_li    r7, LIM_STEP
        e_bl    change_limit
.Lno_acc:

        # 0x394: brake, B6 bit 7
        POLL    OFF_MB_BRK, BIT_BRK, IDW_BRK
        e_cmpl16i r9, 0
        e_beq   .Lno_brk
        DLC_ATLEAST 7, .Lno_brk
        e_rlwinm r7, r11, 17, 31, 31    # B6 bit 7
        e_add16i r6, r3, S_BRK
        e_bl    pedal_update
        e_cmpl16i r7, 0
        e_beq   .Lno_brk
        e_li    r7, -LIM_STEP
        e_bl    change_limit
.Lno_brk:

        e_add16i r6, r3, S_ACC
        e_bl    pedal_timeout
        e_add16i r6, r3, S_BRK
        e_bl    pedal_timeout

        # clamp: target := min(target, limit), atomically against the CAN Rx interrupt
        .if TGT_ADDR
        mfmsr   r11
        wrteei  0
        LI32    r6, TGT_ADDR
        .if TGT_LE
        e_lbz   r7, 0(r6)
        e_lbz   r8, 1(r6)
        e_rlwinm r8, r8, 8, 16, 23
        or      r7, r7, r8
        .else
        e_lhz   r7, 0(r6)
        .endif
        e_lhz   r8, S_LIMIT(r3)
        cmplw   r7, r8
        e_ble   .Lno_clamp
        .if TGT_LE
        e_stb   r8, 0(r6)
        e_rlwinm r9, r8, 24, 24, 31
        e_stb   r9, 1(r6)
        .else
        e_sth   r8, 0(r6)
        .endif
        wrtee   r11
        e_sth   r7, S_TARGET(r3)
        COUNT16 S_NLIM
        e_b     .Lclamp_done
.Lno_clamp:
        wrtee   r11
        e_sth   r7, S_TARGET(r3)
.Lclamp_done:
        .endif

        mtlr    r12
        HOOK_EXIT

# ---------------------------------------------------------------------------------------
# mb_poll: in r6 = MB offset, r7 = IFLAG2 bit, r8 = expected ID word (id << 18)
#          out r9 = CS (0: no new frame), r10 = B0..B3, r11 = B4..B7; uses r0
mb_poll:
        e_li    r9, 0
        e_lwz   r0, IFLAG2(r4)
        and.    r0, r0, r7
        e_beq   .Lpoll_ret
        add     r10, r4, r6
        e_lwz   r9, 0(r10)              # CS, locks the MB
        e_lwz   r0, 4(r10)              # ID
        e_lwz   r11, 12(r10)            # B4..B7
        e_lwz   r10, 8(r10)             # B0..B3
        e_stw   r7, IFLAG2(r4)          # acknowledge while still locked
        e_rlwinm r0, r0, 0, 3, 13       # standard ID field
        cmplw   r0, r8
        e_lwz   r0, TIMER(r4)           # reading TIMER unlocks the MB (CR0 unchanged)
        e_beq   .Lpoll_ret
        e_li    r9, 0                   # not our ID (masks not exact): ignore
.Lpoll_ret:
        se_blr

# pedal_update: in r6 = pedal record, r7 = pressed now (0/1); out r7 = 1 if a tap ended
#               uses r0, r8   (pedalhandler.c updatePedal)
pedal_update:
        e_stw   r5, P_TRX(r6)
        e_li    r0, 1
        e_stb   r0, P_VALID(r6)
        e_lbz   r8, P_PRESSED(r6)
        e_cmpl16i r7, 0
        e_beq   .Lpu_released
        e_li    r7, 0                   # pressed now: never a tap
        e_cmpl16i r8, 0
        e_bne   .Lpu_ret                # already pressed
        e_stb   r0, P_PRESSED(r6)
        e_stw   r5, P_TPRESS(r6)
.Lpu_ret:
        se_blr
.Lpu_released:                          # r7 = 0
        e_cmpl16i r8, 0
        e_beq   .Lpu_ret                # was not pressed
        e_stb   r7, P_PRESSED(r6)
        e_lwz   r8, P_TPRESS(r6)
        subf    r8, r8, r5              # press duration
        e_cmpl16i r8, TAP_MAX
        e_bgt   .Lpu_ret                # long press: no tap
        e_lhz   r8, P_NTAPS(r6)
        e_add16i r8, r8, 1
        e_sth   r8, P_NTAPS(r6)
        e_li    r7, 1
        se_blr

# pedal_timeout: in r6 = pedal record; after SIG_TO ms without frame forget a running
#                press (it shall not count as a tap); uses r0   (checkTimeout)
pedal_timeout:
        e_lbz   r0, P_VALID(r6)
        e_cmpl16i r0, 0
        e_beq   .Lpt_ret
        e_lwz   r0, P_TRX(r6)
        subf    r0, r0, r5
        e_cmpl16i r0, SIG_TO
        e_ble   .Lpt_ret
        e_li    r0, 0
        e_stb   r0, P_VALID(r6)
        e_stb   r0, P_PRESSED(r6)
.Lpt_ret:
        se_blr

# change_limit: in r7 = signed step; limit = present + step, clamped to LIM_MIN..LIM_MAX,
#               only during CurrentDemand; uses r0, r8   (changeLimit)
change_limit:
        e_lbz   r8, S_PROG(r3)
        e_cmpl16i r8, PROG_CD
        e_bne   .Lcl_ignore
        e_lhz   r8, S_PRESENT(r3)
        add     r8, r8, r7
        e_cmp16i r8, LIM_MIN
        e_bge   .Lcl_min_ok
        e_li    r8, LIM_MIN
.Lcl_min_ok:
        e_cmp16i r8, LIM_MAX
        e_ble   .Lcl_max_ok
        e_li    r8, LIM_MAX
.Lcl_max_ok:
        e_sth   r8, S_LIMIT(r3)
        se_blr
.Lcl_ignore:
        COUNT16 S_NIGN
        se_blr

# cfg_check: configure both MBs in freeze mode unless they are set up as ours: MCR.MAXMB
#            reaches them, CODE is an Rx code (EMPTY/FULL/OVERRUN, busy bit ignored) and
#            the ID is ours. After a power-on reset the MB RAM holds random data (bench
#            2026-12-09: CODE 8 and 7, never INACTIVE), and an app re-init of FlexCAN may
#            reset MAXMB or the MBs. At most one attempt per CFG_RETRY ms, and not before
#            CFG_RETRY ms after reset (lets the app finish its CAN init).
#            uses r0, r6..r11; r11 = saved MSR between wrteei 0 and wrtee r11
        .macro MB_OURS off, idw, fail   # -> fail unless the MB is our armed Rx MB; uses r0, r7
        e_lwz   r0, \off(r4)           # CS (locks the MB; TIMER read below unlocks)
        e_rlwinm r0, r0, 8, 28, 30      # CODE & 0xE
        e_cmpl16i r0, 2                 # FULL
        e_beq   1f
        e_cmpl16i r0, 4                 # EMPTY
        e_beq   1f
        e_cmpl16i r0, 6                 # OVERRUN
        e_bne   \fail
1:      e_lwz   r0, \off+4(r4)
        LI32    r7, 0x1FFC0000          # standard ID field
        and     r0, r0, r7
        LI32    r7, \idw
        cmplw   r0, r7
        e_bne   \fail
        .endm

cfg_check:
        e_lwz   r0, MCR(r4)
        e_rlwinm r0, r0, 0, 26, 31      # MAXMB
        e_cmpl16i r0, MB_MAXIDX
        e_blt   .Lcfg_need
        MB_OURS OFF_MB_ACC, IDW_ACC, .Lcfg_need
        MB_OURS OFF_MB_BRK, IDW_BRK, .Lcfg_need
        e_lwz   r0, TIMER(r4)           # unlock the MB whose CS was read last
        se_blr
.Lcfg_need:
        e_lwz   r0, TIMER(r4)           # unlock
        e_lwz   r0, S_TCFG(r3)
        subf    r0, r0, r5
        e_cmpl16i r0, CFG_RETRY
        e_blt   .Lcfg_ret
        e_stw   r5, S_TCFG(r3)
        e_lwz   r8, MCR(r4)             # r8 = MCR as the app left it
        LI32    r9, MCR_MDIS | MCR_NOTRDY | MCR_FRZACK
        and.    r0, r8, r9
        e_beq   .Lcfg_ready
        STATUS  ST_NOTREADY
        se_blr
.Lcfg_ready:
        LI32    r9, MCR_IRMQ
        and.    r0, r8, r9
        e_bne   .Lcfg_irmq
        STATUS  ST_NOIRMQ
.Lcfg_irmq:
        mfmsr   r11
        wrteei  0                       # no interrupts while the controller is frozen
        LI32    r9, MCR_FRZ | MCR_HALT
        or      r0, r8, r9
        e_stw   r0, MCR(r4)
        mbar    0
        LI32    r10, FRZ_LOOPS
        LI32    r9, MCR_FRZACK
.Lcfg_wfrz:
        e_lwz   r0, MCR(r4)
        and.    r0, r0, r9
        e_bne   .Lcfg_frozen
        e_add16i r10, r10, -1
        e_cmpl16i r10, 0
        e_bne   .Lcfg_wfrz
        STATUS  ST_FRZTO
        e_b     .Lcfg_unfreeze
.Lcfg_frozen:
        e_lwz   r0, MCR(r4)
        e_rlwinm r9, r0, 0, 26, 31      # MAXMB
        e_cmpl16i r9, MB_MAXIDX
        e_bge   .Lcfg_maxmb_ok
        # The MBs above MAXMB are outside the app's range and may hold power-up garbage
        # (Tx codes would transmit, Rx codes would take frames, IMASK2 has bits set): make
        # MAXMB+1..MB_LAST INACTIVE before they come into range. Ours are set up below.
        e_add16i r7, r9, 1
        e_li    r6, 0
.Lcfg_clr:
        e_cmpl16i r7, MB_LAST
        e_bgt   .Lcfg_clr_done
        e_rlwinm r10, r7, 4, 0, 27      # n * 16
        add     r10, r10, r4
        e_stw   r6, 0x80(r10)           # CS: CODE = INACTIVE
        e_add16i r7, r7, 1
        e_b     .Lcfg_clr
.Lcfg_clr_done:
        e_lwz   r0, MCR(r4)
        e_rlwinm r0, r0, 0, 0, 25
        e_or2i  r0, MB_MAXIDX
        e_stw   r0, MCR(r4)
        STATUS  ST_MAXMB
.Lcfg_maxmb_ok:
        e_li    r0, 0
        LI32    r9, CS_EMPTY
        LI32    r10, MASK_EXACT
        MBCFG   OFF_MB_ACC,  OFF_RXIMR_ACC,  IDW_ACC
        MBCFG   OFF_MB_BRK,  OFF_RXIMR_BRK,  IDW_BRK
        LI32    r9, BIT_ALL
        e_stw   r9, IFLAG2(r4)          # drop stale flags of our MBs
        COUNT16 S_NCFG
.Lcfg_unfreeze:                         # clear HALT, restore FRZ as the app had it
        e_lwz   r0, MCR(r4)
        LI32    r9, MCR_FRZ | MCR_HALT
        andc    r0, r0, r9
        LI32    r9, MCR_FRZ
        and     r10, r8, r9
        or      r0, r0, r10
        e_stw   r0, MCR(r4)
        mbar    0
        LI32    r10, FRZ_LOOPS
        LI32    r9, MCR_FRZACK
.Lcfg_wunfrz:
        e_lwz   r0, MCR(r4)
        and.    r0, r0, r9
        e_beq   .Lcfg_running
        e_add16i r10, r10, -1
        e_cmpl16i r10, 0
        e_bne   .Lcfg_wunfrz
        STATUS  ST_UNFRZTO
.Lcfg_running:
        wrtee   r11
.Lcfg_ret:
        se_blr
