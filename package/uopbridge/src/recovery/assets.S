/* SPDX-License-Identifier: GPL-2.0-or-later */
.section .rodata.recovery, "a"
.balign 8
.global recovery_icon, recovery_bridge, recovery_bridge_end
recovery_icon:
    .incbin "epass-recovery-icon.bin"
recovery_bridge:
    .incbin "epass-recovery-bridge.bin"
recovery_bridge_end:
