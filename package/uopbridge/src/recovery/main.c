/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "platform.h"

#define CCU 0x02001000UL

extern const u8 recovery_bridge[], recovery_bridge_end[];

void *memcpy(void *dest, const void *src, size_t length)
{
    u8 *out = dest;
    const u8 *in = src;
    for (size_t i = 0; i < length; ++i)
        out[i] = in[i];
    return dest;
}

void *memset(void *dest, int value, size_t length)
{
    u8 *out = dest;
    for (size_t i = 0; i < length; ++i)
        out[i] = value;
    return dest;
}

static bool enable_periph_pll(void)
{
    const uintptr_t pll = CCU + 0x20;
    u32 status = readl(pll);
    if ((status & (BIT(31) | BIT(28))) == (BIT(31) | BIT(28)))
        return true;

    writel(BIT(31) | BIT(30) | BIT(29) | BIT(27) | (49 << 8), pll);
    return !readl_poll_timeout(pll, status, status & BIT(28), 10000);
}

void recovery_failed(void)
{
    mmio_fence();
    __asm__ volatile("fence.i; jr %0" :: "r"(0x20UL) : "memory");
    __builtin_unreachable();
}

void recovery_main(void)
{
    if (!enable_periph_pll() || recovery_dram_init() < 36UL * 1024 * 1024 ||
        !recovery_display())
        recovery_failed();

    size_t size = recovery_bridge_end - recovery_bridge;
    memcpy((void *)RECOVERY_BRIDGE_ADDR, recovery_bridge, size);
    mmio_fence();
    __asm__ volatile("fence.i" ::: "memory");
    ((void (*)(void))RECOVERY_BRIDGE_ADDR)();
    recovery_failed();
}
