/* SPDX-License-Identifier: GPL-2.0-or-later */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef unsigned long ulong;
#define __iomem
#define BIT(bit) (1UL << (bit))
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define DIV_ROUND_CLOSEST(n, d) (((n) + (d) / 2) / (d))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define max(a, b) ((a) > (b) ? (a) : (b))
#define max_t(type, a, b) max((type)(a), (type)(b))
#define ilog2(value) (31u - __builtin_clz((u32)(value)))
#define debug(...) ((void)0)
#define printf(...) ((void)0)

static inline void mmio_fence(void)
{
    __asm__ volatile("fence iorw, iorw" ::: "memory");
}

static inline u32 mmio_read32(uintptr_t address)
{
    mmio_fence();
    return *(volatile u32 *)address;
}

static inline void mmio_write32(u32 value, uintptr_t address)
{
    *(volatile u32 *)address = value;
    mmio_fence();
}

static inline void mmio_modify32(uintptr_t address, u32 clear, u32 set)
{
    mmio_write32((mmio_read32(address) & ~clear) | set, address);
}

#define readl(address) mmio_read32((uintptr_t)(address))
#define writel(value, address) mmio_write32((value), (uintptr_t)(address))
#define setbits_le32(address, bits) mmio_modify32((uintptr_t)(address), 0, (bits))
#define clrbits_le32(address, bits) mmio_modify32((uintptr_t)(address), (bits), 0)
#define clrsetbits_le32(address, clear, set) mmio_modify32((uintptr_t)(address), (clear), (set))

static inline u64 counter_ticks(void)
{
    u64 ticks;
    __asm__ volatile("rdtime %0" : "=r"(ticks));
    return ticks;
}

static inline void udelay(u32 us)
{
    u64 start = counter_ticks();
    while (counter_ticks() - start < (u64)us * 24)
        ;
}

static inline void mdelay(u32 ms)
{
    udelay(ms * 1000);
}

#define readl_poll_timeout(address, value, condition, us) ({              \
    u64 poll_start = counter_ticks();                                    \
    int poll_error;                                                      \
    for (;;) {                                                           \
        (value) = readl(address);                                         \
        if (condition) { poll_error = 0; break; }                         \
        if (counter_ticks() - poll_start >= (u64)(us) * 24) {              \
            poll_error = -1;                                             \
            break;                                                       \
        }                                                                \
    }                                                                    \
    poll_error;                                                          \
})

/* The rescue path leaves both caches disabled throughout DDR training and scanout. */
static inline void flush_dcache_all(void)
{
    mmio_fence();
}

#define RECOVERY_BRIDGE_ADDR 0x41000000UL
#define RECOVERY_FRAMEBUFFER_ADDR 0x42000000UL

void *memcpy(void *dest, const void *src, size_t length);
void *memset(void *dest, int value, size_t length);
unsigned long recovery_dram_init(void);
bool recovery_display(void);
void recovery_main(void);
void recovery_failed(void) __attribute__((noreturn));
