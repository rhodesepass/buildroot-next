#include <assert.h>
#include <stdio.h>
#include <stdint.h>
#define BRIDGE_TEST
#define EPASS_RESCUE_DISPLAY
#define main firmware_main
#include "main.c"
#undef main

uint64_t test_ticks;
static uint32_t pio[0x400 / 4], ccu[0x1000 / 4], uart[0x400 / 4];

uint32_t *test_register(uintptr_t address)
{
    assert((address & 3) == 0);
    if (address >= PIO && address < PIO + sizeof(pio)) return &pio[(address - PIO) / 4];
    if (address >= CCU && address < CCU + sizeof(ccu)) return &ccu[(address - CCU) / 4];
    assert(address >= UART && address < UART + sizeof(uart));
    return &uart[(address - UART) / 4];
}

void usb_init(void) {}
void usb_poll(void) {}
void debug_reset(void) {}
void debug_poll(void) {}
unsigned usb_read(uint8_t *p, unsigned n) { (void)p; (void)n; return 0; }
unsigned usb_write(const uint8_t *p, unsigned n) { (void)p; (void)n; return 0; }

static unsigned function(unsigned bank, unsigned pin)
{
    return (REG32(BANK(bank) + (pin / 8) * 4) >> ((pin % 8) * 4)) & 15;
}

static void assert_esp_outputs(bool en_gpio_high, bool boot_gpio_high)
{
    assert(function(4, 12) == 1 && function(4, 13) == 1);
    assert(!!(REG32(BANK(4) + 0x10) & (1u << ESP_EN_PIN)) == en_gpio_high);
    assert(!!(REG32(BANK(4) + 0x10) & (1u << ESP_BOOT_PIN)) == boot_gpio_high);
}

int main(void)
{
    REG32(UART + 0x14) = 0x60;
    platform_init();
    assert(function(6, 8) == 5 && function(6, 9) == 5);
    assert_esp_outputs(false, false);
    assert(((REG32(BANK(6) + 0x24) >> 18) & 3) == 1);
    assert(REG32(CCU + 0x524) == 0);
    assert(REG32(UART) == 13 && REG32(UART + 0x0c) == 3);
    REG32(BANK(6) + 0x10) = (1u << 11) | (1u << 8);
    assert(function(6, 11) == 0);
    signal_rescue_ready();
    assert(function(6, 11) == 1);
    assert(REG32(BANK(6) + 0x10) == (1u << 8));
    assert(function(6, 8) == 5 && function(6, 9) == 5);

    assert(uart_set_line(250000, 0, 0, 8));
    assert(!uart_set_line(230400, 0, 0, 8));
    assert(!uart_set_line(460800, 0, 0, 8));
    assert(!uart_set_line(921600, 0, 0, 8));
    assert(!uart_set_line(0, 0, 0, 8));
    assert(!uart_set_line(115200, 1, 0, 8));
    assert(uart_set_line(115200, 1, 4, 5));
    assert(REG32(UART + 0x0c) == 0x3c);
    tx_len = 1;
    assert(!uart_set_line(115200, 0, 0, 8));
    bridge_reset();
    REG32(UART + 0x14) = 0x60;
    REG32(UART + 0x7c) = 1;
    assert(!uart_set_line(115200, 0, 0, 8));
    REG32(UART + 0x7c) = 0;
    REG32(UART + 0x14) = 0;
    assert(!uart_set_line(115200, 0, 0, 8));

    esp_control(2);
    assert_esp_outputs(true, false);
    esp_control(3);
    esp_poll();
    assert_esp_outputs(true, false);
    esp_control(1);
    assert_esp_outputs(true, true);
    test_ticks = en_release_at;
    esp_poll();
    assert_esp_outputs(false, true);
    esp_control(0);
    assert_esp_outputs(false, false);
    esp_control(2);
    esp_control(3);
    test_ticks = en_release_at;
    esp_poll();
    assert_esp_outputs(false, false);
    rx_head = tx_len = 12;
    bridge_reset();
    assert(rx_head == 0 && tx_len == 0 && REG32(UART + 8) == 7);
    puts("platform: pinmux, line coding, reset timing and queues passed");
}
