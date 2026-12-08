#include "debug.h"
#include "ch32_flash.h"
#include "swio.h"
#include "usb.h"

enum { LOADER_SIZE = 512, BLOCK_SIZE = 1024 };
enum flash_phase { IDLE, PREPARED, RANGE_SET, LOADER, LOADER_READY, PROGRAMMING, FAILED };

static uint8_t command_reply[20];
static unsigned reply_size;
static uint8_t block[BLOCK_SIZE];
static unsigned block_size, page_offset;
static uint32_t address, remaining;
static enum flash_phase phase;
static bool connected, flash_open, block_ack, mrs_session;
static uint8_t transfer_mode;

static uint32_t read_be32(const uint8_t *data)
{
    return (uint32_t)data[0] << 24 | (uint32_t)data[1] << 16 |
           (uint32_t)data[2] << 8 | data[3];
}

static void put_be32(uint8_t *data, uint32_t value)
{
    data[0] = value >> 24;
    data[1] = value >> 16;
    data[2] = value >> 8;
    data[3] = value;
}

static void reply_byte(uint8_t command, uint8_t value)
{
    command_reply[0] = 0x82;
    command_reply[1] = command;
    command_reply[2] = 1;
    command_reply[3] = value;
    reply_size = 4;
}

static void reject(void)
{
    reply_byte(0x55, 1);
    command_reply[0] = 0x81;
}

static bool close_flash(void)
{
    if (!flash_open) return true;
    flash_open = false;
    return ch32_flash_end();
}

static void disconnect(void)
{
    (void)close_flash();
    phase = IDLE;
    block_size = page_offset = remaining = 0;
    block_ack = connected = mrs_session = false;
    swio_release();
}

void debug_reset(void)
{
    reply_size = 0;
    disconnect();
}

static bool probe(uint8_t operation)
{
    uint32_t chip_id;

    switch (operation) {
    case 1:
        disconnect();
        command_reply[0] = 0x82;
        command_reply[1] = 0x0d;
        command_reply[2] = 4;
        command_reply[3] = 2;
        command_reply[4] = 18;
        command_reply[5] = 0x12;
        command_reply[6] = 0;
        reply_size = 7;
        return true;
    case 2:
        if (phase != IDLE) return false;
        connected = ch32_link_connect(&chip_id);
        if (!connected) {
            swio_release();
            return false;
        }
        command_reply[0] = 0x82;
        command_reply[1] = 0x0d;
        command_reply[2] = 5;
        command_reply[3] = 0x4e;
        put_be32(command_reply + 4, chip_id);
        reply_size = 8;
        return true;
    case 0xff:
        disconnect();
        reply_byte(0x0d, operation);
        return true;
    default:
        return false;
    }
}

static void dmi(const uint8_t *request)
{
    uint8_t reg = request[3], op = request[8];
    uint32_t value = read_be32(request + 4);
    bool ok = false;

    if (connected && phase == IDLE) {
        if (reg < 128 && op == 1)
            ok = swio_read(reg, &value);
        else if (reg < 128 && op == 2)
            ok = swio_write(reg, value);
        else if (reg == 0x80 && op == 2 && value == 0)
            ok = true;
    }
    command_reply[0] = 0x82;
    command_reply[1] = 0x08;
    command_reply[2] = 6;
    command_reply[3] = reg;
    put_be32(command_reply + 4, value);
    command_reply[8] = ok ? 0 : 2;
    reply_size = 9;
}

static bool set_range(uint32_t start, uint32_t length)
{
    if (mrs_session && start < CH32_FLASH_SIZE) start += CH32_FLASH_BASE;
    if ((phase != PREPARED && !(mrs_session && phase == IDLE)) || start < CH32_FLASH_BASE ||
        start - CH32_FLASH_BASE >= CH32_FLASH_SIZE ||
        !length || start % CH32_FLASH_PAGE_SIZE || (!mrs_session && length % BLOCK_SIZE) ||
        length > CH32_FLASH_SIZE - (start - CH32_FLASH_BASE))
        return false;

    address = start;
    remaining = length;
    phase = RANGE_SET;
    reply_byte(0x01, 1);
    return true;
}

static bool flash_command(uint8_t operation)
{
    if (!connected) return false;
    switch (operation) {
    case 0x01:
        if (phase != IDLE || !ch32_flash_erase()) return false;
        break;
    case 0x06:
        if (phase != IDLE) return false;
        phase = PREPARED;
        break;
    case 0x05:
        if (phase != RANGE_SET) return false;
        phase = LOADER;
        break;
    case 0x07:
        if (phase != LOADER || block_size != LOADER_SIZE) return false;
        block_size = 0;
        if (mrs_session) {
            phase = LOADER_READY;
            break;
        }
        if (!ch32_flash_begin()) {
            phase = FAILED;
            return false;
        }
        flash_open = true;
        transfer_mode = 2;
        phase = PROGRAMMING;
        break;
    case 0x02:
    case 0x03:
    case 0x04:
        if (phase != LOADER_READY) return false;
        if (operation != 3 && !ch32_flash_begin()) {
            phase = FAILED;
            return false;
        }
        flash_open = operation != 3;
        transfer_mode = operation;
        phase = PROGRAMMING;
        break;
    case 0x08:
        if (phase != PROGRAMMING || remaining || block_ack) return false;
        phase = close_flash() ? IDLE : FAILED;
        if (phase == FAILED) return false;
        break;
    default:
        return false;
    }
    reply_byte(0x02, operation);
    return true;
}

static void execute(const uint8_t *request, unsigned size)
{
    if (size < 4 || request[0] != 0x81 || request[2] != size - 3) {
        reject();
        return;
    }

    uint8_t command = request[1], operation = request[3];
    switch (command) {
    case 0x01:
        if (size == 11 && set_range(read_be32(request + 3), read_be32(request + 7))) return;
        break;
    case 0x02:
        if (size == 4 && flash_command(operation)) return;
        break;
    case 0x06:
        if (size == 4 && operation == 1 && connected && phase == IDLE) {
            reply_byte(command, 2);
            return;
        }
        break;
    case 0x08:
        if (size == 9) {
            dmi(request);
            return;
        }
        break;
    case 0x0b:
        if (size == 4 && (operation == 1 || operation == 2) &&
            connected && phase == IDLE && (operation == 2 || ch32_link_restart())) {
            reply_byte(command, operation);
            return;
        }
        break;
    case 0x0c:
        if (size == 5 && request[4] >= 1 && request[4] <= 3 &&
            (operation == 0 || operation == 1 || operation == 0x4e)) {
            reply_byte(command, 1);
            return;
        }
        break;
    case 0x0d:
        if (size == 4 && probe(operation)) return;
        if (size == 5 && operation == 0xee && request[4] == 2 && phase == IDLE) {
            /* MRS selects single-wire SDI before probing the target. */
            mrs_session = true;
            reply_byte(command, 0);
            return;
        }
        break;
    case 0x11:
        if (size == 4 && operation == 0x4e && connected && phase == IDLE) {
            uint32_t words[4];
            if (!ch32_link_signature(words)) break;
            reply_byte(command, operation);
            for (unsigned i = 0; i < 4; ++i) put_be32(command_reply + 4 + 4 * i, words[i]);
            reply_size = sizeof(command_reply);
            command_reply[2] = reply_size - 3;
            return;
        }
        break;
    }
    reject();
}

static void poll_flash(void)
{
    if (block_ack) {
        uint8_t ack[] = {0x41, 1, 1, phase == FAILED ? 0 : 4};
        if (usb_flash_write(ack, sizeof(ack)) == sizeof(ack))
            block_ack = false;
        return;
    }
    if (phase == LOADER) {
        /* The host sends its probe's loader. Our SWIO backend programs flash directly. */
        block_size += usb_flash_read(block + block_size, LOADER_SIZE - block_size);
        return;
    }
    if (phase != PROGRAMMING || !remaining) return;
    unsigned count = remaining < BLOCK_SIZE ? remaining : BLOCK_SIZE;
    unsigned wire_size = (count + CH32_FLASH_PAGE_SIZE - 1) & ~(CH32_FLASH_PAGE_SIZE - 1);
    if (block_size < wire_size)
        block_size += usb_flash_read(block + block_size, wire_size - block_size);
    if (block_size < wire_size) return;
    const uint8_t *page = block + page_offset;
    unsigned valid = count - page_offset;
    if (valid > CH32_FLASH_PAGE_SIZE) valid = CH32_FLASH_PAGE_SIZE;
    bool ok = transfer_mode == 3 ? ch32_flash_verify(address, page, valid) :
                                 ch32_flash_page(address, page);
    if (!ok) {
        (void)close_flash();
        phase = FAILED;
        block_ack = true;
        return;
    }
    address += CH32_FLASH_PAGE_SIZE;
    page_offset += CH32_FLASH_PAGE_SIZE;
    if (page_offset == wire_size) {
        remaining -= count;
        if (!remaining && mrs_session)
            phase = close_flash() ? IDLE : FAILED;
        block_size = page_offset = 0;
        block_ack = true;
    }
}

void debug_poll(void)
{
    uint8_t request[64];
    if (!reply_size) {
        unsigned size = usb_debug_read(request, sizeof(request));
        if (size) execute(request, size);
    }
    if (reply_size && usb_debug_write(command_reply, reply_size) == reply_size)
        reply_size = 0;
    poll_flash();
}
