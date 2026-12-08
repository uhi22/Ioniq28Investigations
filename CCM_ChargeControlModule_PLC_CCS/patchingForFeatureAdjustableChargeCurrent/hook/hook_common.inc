# Common definitions for the CCM application hooks (PowerPC e200z0, VLE, GNU as -mvle).
# params.inc holds all addresses and tunables of the published build; the hook is linked at
# HOOK_ADDR (see ../docs/software_architecture.md, section "Rebuilding the hook").
#
# Injection point
#   The 10 ms charging runnable 0x34B6C calls the DIN 70121 FSM at 0x9A38:
#       0x9A38  se_mflr r0 ; e_bl 0x1E32C      (save helper: frame, r24..r31, then se_blrl)
#       0x9A3E  e_lis r7,0x4000                <- the helper "returns" here; WE PATCH THIS
#       0x9A42  e_add16i r7,r7,0xca4 ...       <- the hook branches back here
#   The FSM body ends with e_b 0x1E33A (restore helper), never with blr, so LR at 0x9A3E
#   is not needed by the body; the hook still restores it.
#
# Register contract inside the hook
#   free:      r0, r3..r12, CTR, XER, CR0, CR1, CR5..CR7  (EABI volatile)
#   untouched: r1 (stack, the hook uses none), r2, r13, r14..r31, CR2..CR4
#   on exit:   r7 = 0x40000000 (the displaced instruction), LR restored

        .include "params.inc"

# 32-bit constant load without relocations
        .macro LI32 r, v
        e_lis   \r, ((\v) >> 16) & 0xFFFF
        e_or2i  \r, (\v) & 0xFFFF
        .endm

# The displaced original instruction and the jump back into the FSM.
# The e_b to the absolute address HOOK_RETURN (0x9A42) is encoded here, because ld refuses
# an R_PPC_VLE_REL24 against an absolute symbol. Valid because .text.hook is linked at
# HOOK_ADDR and hook_entry is its first byte (check: exactly one e_b 0x9A42 in the disassembly).
        .macro HOOK_EXIT
        e_lis   r7, 0x4000              # original instruction at 0x9A3E
        .4byte  0x78000000 | ((HOOK_RETURN - (HOOK_ADDR + (. - hook_entry))) & 0x1FFFFFE)
        .endm
