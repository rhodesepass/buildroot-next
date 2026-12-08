/* SPDX-License-Identifier: MIT */
/* CH32 debug and flash sequences follow board/sunxi/ch32_swio.c in ePass U-Boot.
 * Copyright 2023 Charles Lohr. See THIRD_PARTY.md for the MIT license.
 */
#include "ch32_flash.h"
#include "platform.h"
#include "swio.h"

enum {
    DATA0 = 0x04,
    DMCONTROL = 0x10,
    DMSTATUS = 0x11,
    ABSTRACTCS = 0x16,
    COMMAND = 0x17,
    ABSTRACTAUTO = 0x18,
    PROGBUF0 = 0x20,
    PROGBUF1 = 0x21,
    ABSTRACT_BUSY = 1u << 12,
    ABSTRACT_ERROR = 7u << 8,
    DM_HALTED = 1u << 9,
    DM_RUNNING = 1u << 11,
    FLASH_KEY = 0x40022004u,
    FLASH_SR = 0x4002200cu,
    FLASH_CTL = 0x40022010u,
    FLASH_ADDR = 0x40022014u,
    FLASH_OBR = 0x4002201cu,
    FLASH_WRPR = 0x40022020u,
    FLASH_MODEKEY = 0x40022024u,
    FLASH_BUSY = 3u,
    FLASH_ERROR = 0x14u,
    FLASH_CLEAR = 0x34u,
    FLASH_LOCK = 0x8080u,
    FLASH_START = 0x40u,
    FLASH_MASS_ERASE = 0x4u,
    FLASH_FAST_ERASE = 0x20000u,
    FLASH_FAST_PROGRAM = 0x10000u,
    FLASH_BUFFER_LOAD = 0x40000u,
    FLASH_BUFFER_RESET = 0x80000u,
    CHIP_ID_REG = 0x1ffff704u,
    CHIP_ID_V006 = 0x00620620u,
    TIMER_TICKS_PER_US = 24u,
    DEBUG_TIMEOUT_US = 10000u,
    FLASH_TIMEOUT_US = 100000u,
    MASS_ERASE_TIMEOUT_US = 500000u,
};

struct memory_context {
    uint32_t autoexec, data0, progbuf0, progbuf1, x8, x9;
};

static struct memory_context flash_context;
static bool flash_context_saved;

static uint64_t ticks(void)
{
    uint64_t value;
    __asm__ volatile("rdtime %0" : "=r"(value));
    return value;
}

static bool wait_abstract(uint32_t *status)
{
    uint64_t start = ticks();
    do {
        if (!swio_read(ABSTRACTCS, status) || *status == UINT32_MAX) return false;
        if (!(*status & ABSTRACT_BUSY)) return true;
        bridge_receive();
    } while (ticks() - start < DEBUG_TIMEOUT_US * TIMER_TICKS_PER_US);
    return false;
}

static bool abstract_command(uint32_t command)
{
    uint32_t status;
    return swio_write(COMMAND, command) && wait_abstract(&status) &&
           !(status & ABSTRACT_ERROR);
}

static bool read_gpr(unsigned reg, uint32_t *value)
{
    return abstract_command(0x00221000u | reg) && swio_read(DATA0, value);
}

static bool write_gpr(unsigned reg, uint32_t value)
{
    return swio_write(DATA0, value) && abstract_command(0x00231000u | reg);
}

static bool memory_save(struct memory_context *context)
{
    uint32_t status;
    if (!wait_abstract(&status) || !swio_read(ABSTRACTAUTO, &context->autoexec) ||
        !swio_write(ABSTRACTAUTO, 0)) return false;
    if (!swio_read(DATA0, &context->data0)) {
        swio_write(ABSTRACTAUTO, context->autoexec);
        return false;
    }
    bool saved = swio_write(ABSTRACTCS, ABSTRACT_ERROR) &&
                 swio_read(PROGBUF0, &context->progbuf0) &&
                 swio_read(PROGBUF1, &context->progbuf1) &&
                 read_gpr(8, &context->x8) && read_gpr(9, &context->x9);
    if (!saved) {
        swio_write(DATA0, context->data0);
        swio_write(ABSTRACTAUTO, context->autoexec);
    }
    return saved;
}

static bool memory_restore(const struct memory_context *context)
{
    /* OpenOCD caches progbuf as well as the target registers it just examined. */
    bool restored = swio_write(ABSTRACTCS, ABSTRACT_ERROR);
    restored &= write_gpr(8, context->x8);
    restored &= write_gpr(9, context->x9);
    restored &= swio_write(PROGBUF0, context->progbuf0);
    restored &= swio_write(PROGBUF1, context->progbuf1);
    restored &= swio_write(DATA0, context->data0);
    restored &= swio_write(ABSTRACTAUTO, context->autoexec);
    return restored;
}

static bool target_read(uint32_t address, uint32_t *value)
{
    return swio_write(PROGBUF0, 0x90024000u) &&
           swio_write(DATA0, address) && abstract_command(0x00271008u) &&
           read_gpr(8, value);
}

static bool target_write(uint32_t address, uint32_t value)
{
    return swio_write(PROGBUF0, 0x0084a023u) &&
           swio_write(PROGBUF1, 0x00100073u) && write_gpr(9, address) &&
           swio_write(DATA0, value) && abstract_command(0x00271008u);
}

static bool wait_target(uint32_t state)
{
    uint32_t status;
    uint64_t start = ticks();
    do {
        if (!swio_read(DMSTATUS, &status)) return false;
        if (status && status != UINT32_MAX && (status & state)) return true;
        bridge_receive();
    } while (ticks() - start < DEBUG_TIMEOUT_US * TIMER_TICKS_PER_US);
    return false;
}

static bool wake_target(void)
{
    if (!swio_connect()) return false;
    for (unsigned i = 0; i < 2; ++i) {
        if (!swio_write(0x7e, 0x5aa50400u) || !swio_write(0x7d, 0x5aa50400u))
            return false;
    }
    return swio_write(DMCONTROL, 0x80000001u) && wait_target(DM_HALTED);
}

bool ch32_link_connect(uint32_t *chip_id)
{
    if (!chip_id || flash_context_saved) return false;
    *chip_id = 0;
    if (!wake_target()) {
        swio_reset_target();
        for (unsigned i = 0; i < 16; ++i) {
            delay_us(1000u);
            bridge_receive();
        }
        if (!wake_target()) {
            swio_release();
            return false;
        }
    }
    struct memory_context context;
    if (!memory_save(&context)) {
        swio_release();
        return false;
    }
    bool identified = target_read(CHIP_ID_REG, chip_id);
    identified &= memory_restore(&context);
    if (!identified || *chip_id != CHIP_ID_V006) {
        swio_write(DMCONTROL, 0x40000001u);
        swio_release();
        return false;
    }
    return true;
}

bool ch32_link_restart(void)
{
    if (!ch32_flash_end()) return false;
    if (!swio_write(DMCONTROL, 0x80000003u)) return false;
    delay_us(3000u);
    if (!swio_write(DMCONTROL, 0x80000001u) || !wait_target(DM_HALTED)) return false;
    /* LinkE restarts at the main Flash alias by clearing the halted hart's DPC. */
    return swio_write(ABSTRACTAUTO, 0) && swio_write(ABSTRACTCS, ABSTRACT_ERROR) &&
           swio_write(DATA0, 0) && abstract_command(0x002307b1u) &&
           swio_write(DMCONTROL, 0x00000001u) &&
           swio_write(DMCONTROL, 0x40000001u) && wait_target(DM_RUNNING) &&
           swio_write(DMCONTROL, 0x00000001u);
}

bool ch32_link_signature(uint32_t words[4])
{
    struct memory_context context;
    if (!memory_save(&context)) return false;
    bool ok = target_read(CHIP_ID_REG, &words[0]);
    for (unsigned i = 0; i < 3 && ok; ++i)
        ok = target_read(0x1ffff7e8u + 4 * i, &words[i + 1]);
    return memory_restore(&context) && ok;
}

static bool wait_flash_ready(uint32_t timeout_us)
{
    uint32_t status;
    uint64_t start = ticks();
    do {
        if (!target_read(FLASH_SR, &status)) return false;
        if (!(status & FLASH_BUSY)) return !(status & FLASH_ERROR);
        bridge_receive();
    } while (ticks() - start < timeout_us * TIMER_TICKS_PER_US);
    return false;
}

static bool flash_wait(void)
{
    return wait_flash_ready(FLASH_TIMEOUT_US);
}

bool ch32_flash_begin(void)
{
    uint32_t value;
    if (flash_context_saved || !wait_target(DM_HALTED) ||
        !memory_save(&flash_context)) return false;
    if (!target_read(CHIP_ID_REG, &value) || value != CHIP_ID_V006 ||
        !target_read(FLASH_OBR, &value) || (value & 2u) ||
        !target_read(FLASH_WRPR, &value) || value != UINT32_MAX) {
        memory_restore(&flash_context);
        return false;
    }
    flash_context_saved = true;
    /* The application Flash keys leave the option bytes and boot area locked. */
    bool unlocked = target_write(FLASH_KEY, 0x45670123u) &&
                    target_write(FLASH_KEY, 0xcdef89abu) &&
                    target_write(FLASH_MODEKEY, 0x45670123u) &&
                    target_write(FLASH_MODEKEY, 0xcdef89abu) &&
                    target_read(FLASH_CTL, &value) && !(value & FLASH_LOCK) &&
                    target_write(FLASH_SR, FLASH_CLEAR) && flash_wait();
    if (!unlocked) ch32_flash_end();
    return unlocked;
}

bool ch32_flash_erase(void)
{
    if (!ch32_flash_begin()) return false;
    bool erased = target_write(FLASH_CTL, FLASH_MASS_ERASE) &&
                  target_write(FLASH_CTL, FLASH_MASS_ERASE | FLASH_START) &&
                  wait_flash_ready(MASS_ERASE_TIMEOUT_US);
    return ch32_flash_end() && erased;
}

bool ch32_flash_end(void)
{
    if (!flash_context_saved) return true;
    uint32_t control;
    bool locked = target_write(FLASH_CTL, FLASH_LOCK) &&
                  target_read(FLASH_CTL, &control) && (control & FLASH_LOCK) == FLASH_LOCK;
    bool restored = memory_restore(&flash_context);
    flash_context_saved = false;
    return locked && restored;
}

static uint32_t load_word(const uint8_t *data)
{
    return (uint32_t)data[0] | (uint32_t)data[1] << 8 |
           (uint32_t)data[2] << 16 | (uint32_t)data[3] << 24;
}

bool ch32_flash_verify(uint32_t address, const uint8_t *data, unsigned length)
{
    struct memory_context context;
    if (!length || length > CH32_FLASH_PAGE_SIZE || !memory_save(&context))
        return false;
    bool matched = true;
    for (unsigned offset = 0; offset < length && matched; offset += 4) {
        uint32_t value;
        bridge_receive();
        matched = target_read(address + offset, &value);
        for (unsigned i = 0; matched && i < 4 && offset + i < length; ++i)
            matched = (uint8_t)(value >> (8 * i)) == data[offset + i];
    }
    return memory_restore(&context) && matched;
}

bool ch32_flash_page(uint32_t address, const uint8_t *data)
{
    if (!flash_context_saved || !data || address < CH32_FLASH_BASE ||
        address > CH32_FLASH_BASE + CH32_FLASH_SIZE - CH32_FLASH_PAGE_SIZE ||
        address % CH32_FLASH_PAGE_SIZE) return false;

    if (!target_write(FLASH_CTL, FLASH_FAST_ERASE) || !target_write(FLASH_ADDR, address) ||
        !target_write(FLASH_CTL, FLASH_FAST_ERASE | FLASH_START) || !flash_wait() ||
        !target_write(FLASH_CTL, FLASH_FAST_PROGRAM) ||
        !target_write(FLASH_CTL, FLASH_FAST_PROGRAM | FLASH_BUFFER_RESET) || !flash_wait())
        return false;

    for (unsigned offset = 0; offset < CH32_FLASH_PAGE_SIZE; offset += 4) {
        bridge_receive();
        if (!target_write(address + offset, load_word(data + offset)) ||
            !target_write(FLASH_CTL, FLASH_FAST_PROGRAM | FLASH_BUFFER_LOAD) || !flash_wait())
            return false;
    }
    if (!target_write(FLASH_ADDR, address) ||
        !target_write(FLASH_CTL, FLASH_FAST_PROGRAM | FLASH_START) || !flash_wait() ||
        !target_write(FLASH_CTL, 0)) return false;

    for (unsigned offset = 0; offset < CH32_FLASH_PAGE_SIZE; offset += 4) {
        uint32_t value;
        bridge_receive();
        if (!target_read(address + offset, &value) || value != load_word(data + offset))
            return false;
    }
    return true;
}
