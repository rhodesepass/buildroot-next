#include "platform.h"
#include "usb.h"
#include "debug.h"

#ifndef BRIDGE_TEST
static inline uintptr_t mmio(uintptr_t address)
{
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    return address;
}
#define REG32(a) (*(volatile uint32_t *)mmio(a))
#else
extern uint32_t *test_register(uintptr_t address);
extern uint64_t test_ticks;
#define REG32(a) (*test_register(a))
#endif
#define CCU 0x02001000u
#define PIO 0x02000000u
#define UART 0x02500c00u
#define BANK(p) (PIO + (p) * 0x30u)
#define RX_CAP 4096u

volatile struct {
    uint32_t uart_overrun, uart_parity, uart_framing, uart_break;
    uint32_t rx_dropped, uart_rx, uart_tx;
} bridge_stats;

static uint8_t rx[RX_CAP], tx[64];
static unsigned rx_head, rx_tail, tx_pos, tx_len;
static bool en_low, en_release_pending;
static uint64_t en_release_at;

static uint64_t ticks(void)
{
#ifdef BRIDGE_TEST
    return test_ticks++;
#else
    uint64_t value;
    __asm__ volatile("rdtime %0" : "=r"(value));
    return value;
#endif
}

void delay_us(uint32_t us)
{
    uint64_t start = ticks();
    while (ticks() - start < (uint64_t)us * 24u)
        ;
}

#ifdef EPASS_RESCUE_DISPLAY
void rescue_reset(void)
{
    const uintptr_t wdt = 0x020500a0;
    const uint32_t key = 0x16aa0000;
    REG32(wdt + 0x18) = key;
    REG32(wdt + 0x08) = key | 1;
    for (;;)
        ;
}
#endif

static void pin_function(unsigned bank, unsigned pin, unsigned function)
{
    uintptr_t address = BANK(bank) + (pin / 8u) * 4u;
    unsigned shift = (pin % 8u) * 4u;
    REG32(address) = (REG32(address) & ~(15u << shift)) | function << shift;
}

#ifdef EPASS_RESCUE_DISPLAY
static void signal_rescue_ready(void)
{
    const unsigned bank = 6, pin = 11;
    REG32(BANK(bank) + 0x10) &= ~(1u << pin);
    pin_function(bank, pin, 1);
}
#endif

static void pull_low(unsigned pin, bool low)
{
    /* Board inverters turn a high GPIO output into a low ESP EN/BOOT level. */
    if (low)
        REG32(BANK(4) + 0x10) |= 1u << pin;
    else
        REG32(BANK(4) + 0x10) &= ~(1u << pin);
    pin_function(4, pin, 1);
}

void esp_control(uint16_t bits)
{
    bool dtr = bits & 1u, rts = bits & 2u;
    /* Match the Espressif two-transistor reset circuit, including both asserted. */
    pull_low(ESP_BOOT_PIN, dtr && !rts);
    if (rts && !dtr) {
        pull_low(ESP_EN_PIN, true);
        en_low = true;
        en_release_pending = false;
    } else if (en_low) {
        /* Separate DTR/RTS ioctls must settle BOOT before the EN rising edge. */
        en_release_at = ticks() + 240000u;
        en_release_pending = true;
    } else {
        pull_low(ESP_EN_PIN, false);
    }
}

static void esp_poll(void)
{
    if (en_release_pending && ticks() >= en_release_at) {
        pull_low(ESP_EN_PIN, false);
        en_low = false;
        en_release_pending = false;
    }
}

void bridge_reset(void)
{
    rx_head = rx_tail = tx_pos = tx_len = 0;
    REG32(UART + 8) = 7;
}

bool uart_set_line(uint32_t baud, uint8_t stop, uint8_t parity, uint8_t bits)
{
    if (!baud || baud > 1500000u || bits < 5 || bits > 8 || parity > 4 || stop > 2)
        return false;
    if (stop == 1 && bits != 5)
        return false;
    if (stop == 2 && bits == 5)
        return false;
    uint32_t divisor = (1500000u + baud / 2u) / baud;
    if (!divisor || divisor > 65535u)
        return false;
    uint32_t actual = 1500000u / divisor;
    uint32_t error = actual > baud ? actual - baud : baud - actual;
    if ((uint64_t)error * 100u > (uint64_t)baud * 3u)
        return false;
    uint32_t lcr = bits - 5u;
    if (stop) lcr |= 4u;
    if (parity) {
        lcr |= 8u;
        if (parity == 2 || parity == 4) lcr |= 16u;
        if (parity >= 3) lcr |= 32u;
    }
    /* Reprogram only at an idle boundary: DLAB aliases the data registers. */
    if (tx_pos != tx_len || !(REG32(UART + 0x14) & 0x40u) || (REG32(UART + 0x7c) & 1u))
        return false;
    REG32(UART + 0x0c) = lcr | 0x80u;
    REG32(UART) = divisor & 255u;
    REG32(UART + 4) = divisor >> 8;
    REG32(UART + 0x0c) = lcr;
    return true;
}

static void platform_init(void)
{
    debug_reset();
    REG32(BANK(4) + 0x24) &= ~((3u << 24) | (3u << 26));
    esp_control(0);
    REG32(CCU + 0x524) = 0; /* HOSC avoids depending on FEL's PLL setup. */
    REG32(CCU + 0x90c) &= ~(1u << 19);
    REG32(CCU + 0x90c) |= 1u << 3;
    delay_us(10);
    REG32(CCU + 0x90c) |= 1u << 19;
    pin_function(6, 8, 5);
    pin_function(6, 9, 5);
    REG32(BANK(6) + 0x24) = (REG32(BANK(6) + 0x24) & ~(3u << 18)) | (1u << 18);
    REG32(UART + 4) = 0;
    REG32(UART + 0x10) = 0;
    REG32(UART + 8) = 7;
    (void)uart_set_line(115200, 0, 0, 8);
}

void bridge_receive(void)
{
    for (unsigned budget = 0; budget < 256; ++budget) {
        uint32_t status = REG32(UART + 0x14);
        if (status & 2u) ++bridge_stats.uart_overrun;
        if (status & 4u) ++bridge_stats.uart_parity;
        if (status & 8u) ++bridge_stats.uart_framing;
        if (status & 16u) ++bridge_stats.uart_break;
        if (!(status & 1u)) break;
        uint8_t byte = REG32(UART);
        unsigned next = (rx_head + 1u) & (RX_CAP - 1u);
        ++bridge_stats.uart_rx;
        if (next == rx_tail) ++bridge_stats.rx_dropped;
        else { rx[rx_head] = byte; rx_head = next; }
    }
}

int main(void)
{
    platform_init();
    usb_init();
#ifdef EPASS_RESCUE_DISPLAY
    signal_rescue_ready();
#endif
    for (;;) {
        bridge_receive();
        usb_poll();
        esp_poll();
        if (tx_pos == tx_len) {
            tx_pos = 0;
            tx_len = usb_read(tx, sizeof(tx));
        }
        while (tx_pos < tx_len && (REG32(UART + 0x7c) & 2u)) {
            REG32(UART) = tx[tx_pos++];
            ++bridge_stats.uart_tx;
        }
        if (rx_head != rx_tail) {
            unsigned available = rx_head > rx_tail ? rx_head - rx_tail : RX_CAP - rx_tail;
            rx_tail = (rx_tail + usb_write(rx + rx_tail, available)) & (RX_CAP - 1u);
        }
        debug_poll();
    }
}
