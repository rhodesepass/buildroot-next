#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "ch32_flash.h"
#include "debug.h"
#include "swio.h"
#include "usb.h"

static uint8_t command[64], reply[64], data[1024], ack[4];
static unsigned command_size, reply_size, data_size, data_offset, ack_count;
static unsigned pages, erases, begins, ends, resets, writes;
static bool page_ok = true;

unsigned usb_debug_read(uint8_t *dest, unsigned size)
{
    assert(size >= command_size);
    memcpy(dest, command, command_size);
    unsigned result = command_size;
    command_size = 0;
    return result;
}

unsigned usb_debug_write(const uint8_t *source, unsigned size)
{
    assert(size <= sizeof(reply));
    memcpy(reply, source, size);
    reply_size = size;
    return size;
}

unsigned usb_flash_read(uint8_t *dest, unsigned size)
{
    if (size > 64) size = 64;
    if (size > data_size - data_offset) size = data_size - data_offset;
    memcpy(dest, data + data_offset, size);
    data_offset += size;
    return size;
}

unsigned usb_flash_write(const uint8_t *source, unsigned size)
{
    assert(size == sizeof(ack));
    memcpy(ack, source, size);
    ++ack_count;
    return size;
}

bool ch32_link_connect(uint32_t *id) { *id = 0x00620620; return true; }
bool ch32_link_signature(uint32_t words[4])
{
    const uint32_t signature[] = {0x00620620, 1, 2, 3};
    memcpy(words, signature, sizeof(signature));
    return true;
}
bool ch32_link_restart(void) { ++resets; return true; }
bool ch32_flash_begin(void) { ++begins; return true; }
bool ch32_flash_end(void) { ++ends; return true; }
bool ch32_flash_erase(void) { ++erases; return true; }
bool ch32_flash_verify(uint32_t address, const uint8_t *page, unsigned length)
{
    assert(address == CH32_FLASH_BASE && length == 7 && !memcmp(page, data, length));
    return true;
}
bool ch32_flash_page(uint32_t address, const uint8_t *page)
{
    unsigned offset = (address - CH32_FLASH_BASE) % sizeof(data);
    assert(offset == (pages % 4) * CH32_FLASH_PAGE_SIZE);
    assert(!memcmp(page, data + offset, CH32_FLASH_PAGE_SIZE));
    ++pages;
    return page_ok;
}

bool swio_read(uint8_t reg, uint32_t *value)
{
    assert(reg == 0x11);
    *value = 0xabcdef00;
    return true;
}

bool swio_write(uint8_t reg, uint32_t value)
{
    assert(reg == 0x10 && value == 0x80000001);
    ++writes;
    return true;
}

void swio_release(void) {}

static void exchange(const uint8_t *request, unsigned size, const uint8_t *expected, unsigned expected_size)
{
    command_size = size;
    memcpy(command, request, size);
    reply_size = 0;
    debug_poll();
    assert(reply_size == expected_size);
    assert(!memcmp(reply, expected, expected_size));
}

#define EXCHANGE(request, response) \
    exchange((const uint8_t *)request, sizeof(request) - 1, \
             (const uint8_t *)response, sizeof(response) - 1)

static void setup_program(void)
{
    EXCHANGE("\x81\x0d\x01\x01", "\x82\x0d\x04\x02\x12\x12\x00");
    EXCHANGE("\x81\x0d\x02\xee\x02", "\x82\x0d\x01\x00");
    EXCHANGE("\x81\x0d\x02\xee\x03", "\x81\x55\x01\x01");
    EXCHANGE("\x81\x0c\x02\x01\x03", "\x82\x0c\x01\x01");
    EXCHANGE("\x81\x0d\x01\x01", "\x82\x0d\x04\x02\x12\x12\x00");
    EXCHANGE("\x81\x0c\x02\x01\x01", "\x82\x0c\x01\x01");
    EXCHANGE("\x81\x0d\x01\x02", "\x82\x0d\x05\x4e\x00\x62\x06\x20");
    EXCHANGE("\x81\x0c\x02\x4e\x01", "\x82\x0c\x01\x01");
    EXCHANGE("\x81\x08\x06\x10\x80\x00\x00\x01\x02", "\x82\x08\x06\x10\x80\x00\x00\x01\x00");
    EXCHANGE("\x81\x08\x06\x11\x00\x00\x00\x00\x01", "\x82\x08\x06\x11\xab\xcd\xef\x00\x00");
    EXCHANGE("\x81\x06\x01\x01", "\x82\x06\x01\x02");
    EXCHANGE("\x81\x02\x01\x01", "\x82\x02\x01\x01");
    EXCHANGE("\x81\x0d\x01\x02", "\x82\x0d\x05\x4e\x00\x62\x06\x20");
    EXCHANGE("\x81\x02\x01\x06", "\x82\x02\x01\x06");
    EXCHANGE("\x81\x01\x08\x08\x00\xf8\x00\x00\x00\x04\x00", "\x81\x55\x01\x01");
    EXCHANGE("\x81\x01\x08\x08\x00\x00\x00\x00\x00\x04\x00", "\x82\x01\x01\x01");
    EXCHANGE("\x81\x02\x01\x05", "\x82\x02\x01\x05");
    EXCHANGE("\x81\x02\x01\x07", "\x81\x55\x01\x01");
    data_size = 512;
    data_offset = 0;
    for (unsigned i = 0; i < 8; ++i) debug_poll();
    EXCHANGE("\x81\x02\x01\x07", "\x82\x02\x01\x07");
    data_size = sizeof(data);
    data_offset = 0;
    for (unsigned i = 0; i < sizeof(data); ++i) data[i] = i ^ (i >> 5);
}

int main(void)
{
    debug_reset();
    EXCHANGE("\x81\x02\x01", "\x81\x55\x01\x01");
    EXCHANGE("\x81\x02\x01\x01", "\x81\x55\x01\x01");
    setup_program();
    EXCHANGE("\x81\x02\x01\x08", "\x81\x55\x01\x01");
    for (unsigned i = 0; i < 22; ++i) debug_poll();
    assert(ack_count == 1 && !memcmp(ack, "\x41\x01\x01\x04", sizeof(ack)));
    assert(pages == 4 && erases == 1 && begins == 1 && ends == 0);
    EXCHANGE("\x81\x02\x01\x08", "\x82\x02\x01\x08");
    EXCHANGE("\x81\x0b\x01\x02", "\x82\x0b\x01\x02");
    EXCHANGE("\x81\x08\x06\x80\x00\x00\x00\x00\x02", "\x82\x08\x06\x80\x00\x00\x00\x00\x00");
    assert(writes == 1 && resets == 0);
    EXCHANGE("\x81\x0b\x01\x01", "\x82\x0b\x01\x01");
    EXCHANGE("\x81\x0d\x01\xff", "\x82\x0d\x01\xff");
    assert(ends == 1 && resets == 1);

    setup_program();
    page_ok = false;
    for (unsigned i = 0; i < 20; ++i) debug_poll();
    assert(ack_count == 2 && ack[3] == 0 && pages == 5 && ends == 2);
    EXCHANGE("\x81\x02\x01\x08", "\x81\x55\x01\x01");
    debug_reset();
    setup_program();
    debug_reset();
    assert(ends == 3);

    data_size = data_offset = 0;
    EXCHANGE("\x81\x0d\x02\xee\x02", "\x82\x0d\x01\x00");
    EXCHANGE("\x81\x0d\x01\x02", "\x82\x0d\x05\x4e\x00\x62\x06\x20");
    EXCHANGE("\x81\x11\x01\x4e", "\x82\x11\x11\x4e\x00\x62\x06\x20\0\0\0\1\0\0\0\2\0\0\0\3");
    EXCHANGE("\x81\x01\x08\x00\x00\x00\x00\x00\x00\x00\x07", "\x82\x01\x01\x01");
    EXCHANGE("\x81\x02\x01\x05", "\x82\x02\x01\x05");
    data_size = 512;
    data_offset = 0;
    for (unsigned i = 0; i < 8; ++i) debug_poll();
    EXCHANGE("\x81\x02\x01\x07", "\x82\x02\x01\x07");
    EXCHANGE("\x81\x02\x01\x03", "\x82\x02\x01\x03");
    data_size = 256;
    data_offset = 0;
    for (unsigned i = 0; i < 5; ++i) debug_poll();
    assert(ack_count == 3 && ack[3] == 4 && ends == 3);
    EXCHANGE("\x81\x0b\x01\x01", "\x82\x0b\x01\x01");
    puts("WCH-LinkE handshake, DMI, flash sequencing and failure handling: PASS");
    return 0;
}
