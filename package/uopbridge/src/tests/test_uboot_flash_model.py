#!/usr/bin/env python3
"""Exercise the actual U-Boot page algorithm against a strict flash model."""
import pathlib
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[4].parent
SOURCE = ROOT / "u-boot-2026.07/board/sunxi/ch32_swio.c"

PREAMBLE = r'''
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
#define CH32_SWIO_FLASH_SIZE 63488U
#define FLASH_BASE 0x08000000U
#define FLASH_REG 0x40022000U
#define PAGE_SIZE 256U
#define TRY(expr) do { int e = (expr); if (e) return e; } while (0)
static u8 flash[CH32_SWIO_FLASH_SIZE], buf[PAGE_SIZE];
static u32 addr, status;
static int sessions, erases, writes, fail_read, connect_error;
static u64 ticks(void) { static u64 t; return t += 24000; }
static void session_begin(void) { sessions++; }
static void schedule(void) {}
static void session_end(void) { sessions--; }
static int connect_target(void) { return connect_error; }
static int mem_read(u32 a, u32 *v)
{
    if (a >= FLASH_BASE && a < FLASH_BASE + sizeof(flash)) {
        assert(a + 4 <= FLASH_BASE + sizeof(flash));
        if (fail_read) return -EIO;
        memcpy(v, flash + a - FLASH_BASE, 4);
    } else if (a == FLASH_REG + 0x0c) *v = status;
    else { assert(a == FLASH_REG + 0x10); *v = 0; }
    return 0;
}
static int mem_write(u32 a, u32 v)
{
    if (a >= FLASH_BASE && a < FLASH_BASE + sizeof(flash)) {
        assert((a - FLASH_BASE) / PAGE_SIZE == (addr - FLASH_BASE) / PAGE_SIZE);
        memcpy(buf + (a % PAGE_SIZE), &v, 4);
    } else if (a == FLASH_REG + 0x14) {
        assert(v >= FLASH_BASE && v + PAGE_SIZE <= FLASH_BASE + sizeof(flash));
        assert(!(v % PAGE_SIZE)); addr = v;
    } else if (a == FLASH_REG + 0x10) {
        switch (v) {
        case 0x20040: memset(flash + addr - FLASH_BASE, 0xff, PAGE_SIZE); erases++; break;
        case 0x90000: memset(buf, 0xff, PAGE_SIZE); break;
        case 0x10040: memcpy(flash + addr - FLASH_BASE, buf, PAGE_SIZE); writes++; break;
        case 0: case 0x20000: case 0x10000: case 0x50000: break;
        default: assert(!"forbidden flash control operation");
        }
    } else if (a == FLASH_REG + 4 || a == FLASH_REG + 0x24) {
        assert(v == 0x45670123 || v == 0xcdef89ab);
    } else { assert(a == FLASH_REG + 0x0c && v == 0x34); }
    return 0;
}
'''

TESTS = r'''
int main(void)
{
    u8 image[CH32_SWIO_FLASH_SIZE], out[257];
    memset(image, 0xa5, sizeof(image));
    memset(flash, 0x3c, sizeof(flash));
    assert(ch32_swio_flash(image, 260) == 0);
    assert(erases == 2 && writes == 2 && sessions == 0);
    assert(!memcmp(flash, image, 260));
    for (size_t i = 260; i < sizeof(flash); i++) assert(flash[i] == 0x3c);
    assert(ch32_swio_read(out, sizeof(out)) == 0);
    assert(!memcmp(out, image, sizeof(out)));
    assert(ch32_swio_flash(image, sizeof(image)) == 0);
    assert(!memcmp(flash, image, sizeof(image)));
    int old_erases = erases;
    assert(ch32_swio_flash(image, 0) == -EINVAL);
    assert(ch32_swio_flash(image, 257) == -EINVAL);
    assert(ch32_swio_flash(image, sizeof(image) + 1) == -EINVAL);
    assert(ch32_swio_flash(NULL, 10) == -EINVAL);
    connect_error = -EACCES;
    assert(ch32_swio_flash(image, 256) == -EACCES);
    assert(erases == old_erases && sessions == 0);
    connect_error = 0; fail_read = 1;
    assert(ch32_swio_flash(image, 260) == -EIO);
    assert(erases == old_erases + 1 && sessions == 0);
    fail_read = 0; status = 0x10;
    assert(ch32_swio_flash(image, 256) == -EIO);
    status = 1;
    assert(ch32_swio_flash(image, 256) == -ETIMEDOUT);
    assert(sessions == 0);
    puts("U-Boot CH32 flash model: PASS");
}
'''

source = SOURCE.read_text()
algorithm = source[source.index("static int flash_wait(void)"):]
reset_model = r'''
#include <assert.h>
#include <stdio.h>
#define PG_DATA 0x02000130UL
#define PG_CFG1 0x02000124UL
#define PG_CFG0 0x02000120UL
#define PG_PULL 0x02000144UL
#define SWIO (1U << 13)
#define RST (1U << 6)
#define SWIO_CFG (15U << 20)
#define RST_CFG (15U << 24)
#define PIN_PULL ((3U << 26) | (3U << 12))
static unsigned saved_cfg, saved_rst_cfg, saved_data, saved_pull, saved_irq;
static int held, calls, restored, fail;
static void release(void) { held = 0; }
static void clrbits_le32(void *a, unsigned v) {
    assert((unsigned long)a == PG_DATA && v == RST);
}
static void setbits_le32(void *a, unsigned v) {
    assert((unsigned long)a == PG_CFG0 && v == (1U << 24)); held = 1;
}
static void clrsetbits_le32(void *a, unsigned m, unsigned v) {
    (void)a; (void)m; (void)v; assert(!held); restored++;
}
static void udelay(unsigned us) { assert(held && us == 1000); }
static void local_irq_restore(unsigned f) { (void)f; restored++; }
static int dmi_write(unsigned a, unsigned v) {
    assert(held && a == 0x10);
    assert(v == (calls++ ? 0x40000001U : 0x80000003U));
    return fail;
}
'''
reset_model += source[source.index("static void session_end(void)"):
                      source.index("static int flash_wait(void)")]
reset_model += r'''
int main(void) {
    for (fail = 0; fail < 2; fail++) {
        calls = restored = 0;
        session_end();
        assert(calls == 2 && restored == 5 && !held);
    }
    puts("U-Boot CH32 reset ordering: PASS");
}
'''
with tempfile.TemporaryDirectory(prefix="ch32-model-") as tmp:
    cfile = pathlib.Path(tmp) / "model.c"
    binary = pathlib.Path(tmp) / "model"
    cfile.write_text(PREAMBLE + algorithm + TESTS)
    subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined",
                    "-g", str(cfile), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
    cfile.write_text(reset_model)
    subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", str(cfile),
                    "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
