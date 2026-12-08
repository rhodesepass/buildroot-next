#include "usb.h"
#include <stdbool.h>

extern void delay_us(uint32_t us);
extern bool uart_set_line(uint32_t baud, uint8_t stop, uint8_t parity, uint8_t bits);
extern void esp_control(uint16_t bits);
extern void bridge_reset(void);
extern void debug_reset(void);
#ifdef EPASS_RESCUE_DISPLAY
extern void rescue_reset(void);
#endif

#define USB_BASE 0x04100000UL
#define CCU_BASE 0x02001000UL
#ifndef R8
static inline uintptr_t mmio(uintptr_t address)
{
    /* The FIFO contents must reach the controller before TXPKTRDY does. */
    __asm__ volatile ("fence iorw, iorw" ::: "memory");
    return address;
}
#define R8(o) (*(volatile uint8_t *)mmio(USB_BASE + (o)))
#define R16(o) (*(volatile uint16_t *)mmio(USB_BASE + (o)))
#define R32(o) (*(volatile uint32_t *)mmio(USB_BASE + (o)))
#define C32(o) (*(volatile uint32_t *)mmio(CCU_BASE + (o)))
#endif

#define POWER 0x40
#define INDEX 0x42
#define INTRTX 0x44
#define INTRRX 0x46
#define INTRTXE 0x48
#define INTRRXE 0x4a
#define INTRUSB 0x4c
#define INTRUSBE 0x50
#define TXMAXP 0x80
#define CSR0 0x82
#define TXCSR 0x82
#define RXMAXP 0x84
#define RXCSR 0x86
#define RXCOUNT 0x88
#define TXFIFOSZ 0x90
#define TXFIFOADD 0x92
#define RXFIFOSZ 0x94
#define RXFIFOADD 0x96
#define FADDR 0x98

#define EP0_RX_READY 0x01
#define EP0_TX_READY 0x02
#define EP0_SENT_STALL 0x04
#define EP0_DATA_END 0x08
#define EP0_SETUP_END 0x10
#define EP0_SEND_STALL 0x20
#define EP0_ACK_RX 0x40
#define EP0_ACK_SETUP 0x80
#define TX_READY 0x01
#define TX_FLUSH 0x08
#define TX_STALL 0x10
#define TX_CLEAR_TOGGLE 0x40
#define TX_MODE 0x2000
#define RX_READY 0x01
#define RX_FLUSH 0x10
#define RX_STALL 0x20
#define RX_CLEAR_TOGGLE 0x80

enum { COMMAND_EP = 1, FLASH_EP = 2, CDC_EP = 3, CDC_NOTIFY_EP = 4 };
enum { CDC_INTERFACE = 1 };

static const uint8_t device_desc[] = {
    18, 1, 0x10, 0x01, 0xef, 2, 1, 64,
    0x86, 0x1a, 0x10, 0x80, 0x18, 0x02, 1, 2, 3, 1
};
static const uint8_t config_desc[] = {
    9, 2, 120, 0, 3, 1, 0, 0x80, 50,
    8, 11, 0, 1, 0xff, 0x80, 0x55, 0,
    9, 4, 0, 0, 4, 0xff, 0x80, 0x55, 0,
    7, 5, 0x80 | FLASH_EP, 2, 64, 0, 0,
    7, 5, FLASH_EP, 2, 64, 0, 0,
    7, 5, 0x80 | COMMAND_EP, 2, 64, 0, 0,
    7, 5, COMMAND_EP, 2, 64, 0, 0,
    8, 11, CDC_INTERFACE, 2, 2, 2, 1, 0,
    9, 4, CDC_INTERFACE, 0, 1, 2, 2, 1, 0,
    5, 0x24, 0, 0x10, 1,
    5, 0x24, 1, 0, CDC_INTERFACE + 1,
    4, 0x24, 2, 2,
    5, 0x24, 6, CDC_INTERFACE, CDC_INTERFACE + 1,
    7, 5, 0x80 | CDC_NOTIFY_EP, 3, 64, 0, 16,
    9, 4, CDC_INTERFACE + 1, 0, 2, 0x0a, 0, 0, 0,
    7, 5, 0x80 | CDC_EP, 2, 64, 0, 0,
    7, 5, CDC_EP, 2, 64, 0, 0,
};
static const uint8_t language_desc[] = {4, 3, 9, 4};
static const char *const strings[] = {"", "ePass", "D1s UART + SWIO", "D1S-C3-0001"};
static uint8_t reply[64];
static uint8_t line_coding[7] = {0x00, 0xc2, 1, 0, 0, 0, 8};
static const uint8_t *control_data;
static unsigned control_left;
static bool control_zlp;
struct bulk_state {
    unsigned rx_left;
    bool rx_packet, tx_zlp;
};
static struct bulk_state bulk_states[CDC_EP + 1];
static uint8_t configuration, pending_address;
static unsigned halted;
static enum { IDLE, DATA_IN, LINE_OUT, STATUS_IN, ADDRESS_IN, RESCUE_RESET_IN } ep0_state;

static uint16_t le16(const uint8_t *p)
{
    return p[0] | ((uint16_t)p[1] << 8);
}

static void fifo_read(unsigned ep, uint8_t *p, unsigned n)
{
    while (n--)
        *p++ = R8(ep * 4);
}

static void fifo_write(unsigned ep, const uint8_t *p, unsigned n)
{
    while (n--)
        R8(ep * 4) = *p++;
}

static void endpoints_reset(void)
{
    unsigned fifo = 8;
    for (unsigned ep = COMMAND_EP; ep <= CDC_NOTIFY_EP; ++ep) {
        R8(INDEX) = ep;
        R8(TXFIFOSZ) = 3;
        R16(TXFIFOADD) = fifo;
        fifo += 8;
        R16(TXMAXP) = 64;
        R16(TXCSR) = TX_MODE | TX_CLEAR_TOGGLE | TX_FLUSH;
        R16(TXCSR) = TX_MODE | TX_CLEAR_TOGGLE | TX_FLUSH;
        if (ep == CDC_NOTIFY_EP) break;
        R8(RXFIFOSZ) = 3;
        R16(RXFIFOADD) = fifo;
        fifo += 8;
        R16(RXMAXP) = 64;
        R16(RXCSR) = RX_CLEAR_TOGGLE | RX_FLUSH;
        R16(RXCSR) = RX_CLEAR_TOGGLE | RX_FLUSH;
        bulk_states[ep] = (struct bulk_state){0};
    }
    R8(INDEX) = 0;
    halted = 0;
}

static void bus_reset(void)
{
    configuration = 0;
    ep0_state = IDLE;
    pending_address = 0;
    R8(INDEX) = 0;
    R8(FADDR) = 0;
    endpoints_reset();
    bridge_reset();
    debug_reset();
    esp_control(0);
}

static void stall(void)
{
    R16(CSR0) = EP0_ACK_RX | EP0_SEND_STALL;
    ep0_state = IDLE;
}

static void status(void)
{
    R16(CSR0) = EP0_ACK_RX | EP0_DATA_END;
    ep0_state = STATUS_IN;
}

static void control_send_next(void)
{
    unsigned n = control_left > 64 ? 64 : control_left;
    fifo_write(0, control_data, n);
    control_data += n;
    control_left -= n;
    bool last = control_left == 0 && (!control_zlp || n == 0);
    R16(CSR0) = EP0_TX_READY | (last ? EP0_DATA_END : 0);
    ep0_state = last ? IDLE : DATA_IN;
}

static void control_send(const uint8_t *data, unsigned n, unsigned requested)
{
    control_data = data;
    control_left = n < requested ? n : requested;
    control_zlp = n < requested && (control_left & 63) == 0;
    R16(CSR0) = EP0_ACK_RX;
    control_send_next();
}

static unsigned endpoint_mask(uint16_t ep)
{
    if (ep >= COMMAND_EP && ep <= CDC_EP) return 1u << ep;
    if (ep >= (0x80 | COMMAND_EP) && ep <= (0x80 | CDC_NOTIFY_EP))
        return 1u << ((ep & 15u) + 4u);
    return 0;
}

static void setup(const uint8_t *s)
{
    uint8_t type = s[0], request = s[1];
    uint16_t value = le16(s + 2), index = le16(s + 4), length = le16(s + 6);

    if (type == 0x80 && request == 6) {
        const uint8_t *data = 0;
        unsigned n = 0;
        if (value == 0x0100 && index == 0) {
            data = device_desc; n = sizeof(device_desc);
        } else if (value == 0x0200 && index == 0) {
            data = config_desc; n = sizeof(config_desc);
        } else if ((value >> 8) == 3) {
            unsigned id = value & 255;
            if (id == 0) { data = language_desc; n = sizeof(language_desc); }
            else if (id < sizeof(strings) / sizeof(strings[0]) && index == 0x0409) {
                n = 2;
                const char *p = strings[id];
                while (*p && n + 2 <= sizeof(reply)) {
                    reply[n++] = (uint8_t)*p++;
                    reply[n++] = 0;
                }
                reply[0] = n; reply[1] = 3; data = reply;
            }
        }
        if (data) { control_send(data, n, length); return; }
    } else if (type == 0 && request == 5 && value < 128 && !index && !length && !configuration) {
        pending_address = value;
        status();
        ep0_state = ADDRESS_IN;
        return;
    } else if (type == 0 && request == 9 && value <= 1 && !index && !length) {
        configuration = value;
        endpoints_reset();
        bridge_reset();
        debug_reset();
        esp_control(0);
        if (configuration) {
            static const uint8_t serial_state[] = {0xa1, 0x20, 0, 0, CDC_INTERFACE, 0, 2, 0, 3, 0};
            R8(INDEX) = CDC_NOTIFY_EP;
            fifo_write(CDC_NOTIFY_EP, serial_state, sizeof(serial_state));
            R16(TXCSR) = TX_MODE | TX_READY;
            R8(INDEX) = 0;
        }
        status();
        return;
    } else if (type == 0x80 && request == 8 && !value && !index && length == 1) {
        control_send(&configuration, 1, length);
        return;
    } else if (request == 0 && !value && length == 2) {
        unsigned mask = endpoint_mask(index);
        if ((type == 0x80 && !index) ||
            (type == 0x81 && configuration && index < 3) ||
            (type == 0x82 && ((!index || index == 0x80) || (configuration && mask)))) {
            reply[0] = (type == 0x82 && (halted & mask)) ? 1 : 0;
            reply[1] = 0;
            control_send(reply, 2, length);
            return;
        }
    } else if (type == 2 && (request == 1 || request == 3) && !value && !length && configuration) {
        unsigned mask = endpoint_mask(index);
        if (mask) {
            unsigned ep = index & 15u;
            R8(INDEX) = ep;
            if (request == 3) halted |= mask;
            else halted &= ~mask;
            if (index & 0x80) {
                R16(TXCSR) = TX_MODE | (request == 3 ? TX_STALL : TX_CLEAR_TOGGLE | TX_FLUSH);
                if (ep <= CDC_EP) bulk_states[ep].tx_zlp = false;
            } else {
                R16(RXCSR) = request == 3 ? RX_STALL : RX_CLEAR_TOGGLE | RX_FLUSH;
                struct bulk_state *bulk = &bulk_states[ep];
                bulk->rx_packet = false;
                bulk->rx_left = 0;
            }
            R8(INDEX) = 0;
            status();
            return;
        }
    } else if (type == 0x81 && request == 10 && !value && index < 3 && length == 1 && configuration) {
        reply[0] = 0;
        control_send(reply, 1, length);
        return;
    } else if (type == 1 && request == 11 && !value && index < 3 && !length && configuration) {
        status();
        return;
#ifdef EPASS_RESCUE_DISPLAY
    } else if (type == 0x40 && request == 0x52 && value == 0x4645 &&
               index == 0x4c && !length && configuration) {
        status();
        ep0_state = RESCUE_RESET_IN;
        return;
#endif
    } else if (configuration && index == CDC_INTERFACE) {
        if (type == 0xa1 && request == 0x21 && !value && length == 7) {
            control_send(line_coding, 7, length);
            return;
        }
        if (type == 0x21 && request == 0x20 && !value && length == 7) {
            R16(CSR0) = EP0_ACK_RX;
            ep0_state = LINE_OUT;
            return;
        }
        if (type == 0x21 && request == 0x22 && !(value & ~3) && !length) {
            esp_control(value);
            status();
            return;
        }
    }
    stall();
}

static void control_poll(bool interrupted)
{
    R8(INDEX) = 0;
    uint16_t csr = R16(CSR0);
    if (csr & EP0_SENT_STALL) {
        R16(CSR0) = 0;
        ep0_state = IDLE;
    }
    if (csr & EP0_SETUP_END) {
        R16(CSR0) = EP0_ACK_SETUP;
        ep0_state = IDLE;
        csr = R16(CSR0);
    }
#ifdef EPASS_RESCUE_DISPLAY
    if (ep0_state == RESCUE_RESET_IN && interrupted &&
        !(csr & (EP0_RX_READY | EP0_TX_READY | EP0_DATA_END))) {
        ep0_state = IDLE;
        R8(POWER) = 0;
        delay_us(100000);
        rescue_reset();
        return;
    }
#endif
    if ((ep0_state == ADDRESS_IN || ep0_state == STATUS_IN) &&
        interrupted && !(csr & (EP0_TX_READY | EP0_DATA_END))) {
        if (ep0_state == ADDRESS_IN) R8(FADDR) = pending_address;
        ep0_state = IDLE;
    }
    if (csr & EP0_RX_READY) {
        unsigned n = R16(RXCOUNT);
        if (ep0_state == LINE_OUT && n == 7) {
            uint8_t coding[7];
            fifo_read(0, coding, 7);
            uint32_t baud = (uint32_t)coding[0] | ((uint32_t)coding[1] << 8) |
                ((uint32_t)coding[2] << 16) | ((uint32_t)coding[3] << 24);
            if (!uart_set_line(baud, coding[4], coding[5], coding[6])) {
                stall();
                return;
            }
            for (unsigned i = 0; i < 7; ++i) line_coding[i] = coding[i];
            status();
        } else if (ep0_state == IDLE && n == 8) {
            uint8_t s[8];
            fifo_read(0, s, 8);
            setup(s);
        } else if (ep0_state == IDLE && n == 0) {
            R16(CSR0) = EP0_ACK_RX;
        } else {
            stall();
        }
    } else if (ep0_state == DATA_IN && interrupted && !(csr & EP0_TX_READY)) {
        control_send_next();
    }
}

void usb_init(void)
{
    C32(0xa8c) |= 1u << 8;
    C32(0xa8c) &= ~(1u << 24);
    C32(0xa70) &= ~(1u << 30);
    delay_us(10);
    C32(0xa70) |= 1u << 30;
    C32(0xa8c) |= 1u << 24;
    delay_us(10);
    R8(POWER) = 0;
    /* FEL leaves its pull-up active; the host must see a disconnect first. */
    delay_us(250000);
    R32(0x1810) &= ~(1u << 3);
    R32(0x410) = (R32(0x410) & ~(1u << 3)) | (1u << 5);
    R32(0x420) |= 1;
    uint32_t iscr = R32(0x400);
    iscr &= ~((0x3fu << 10) | (7u << 4));
    iscr |= (3u << 12) | (3u << 14) | (1u << 16) | (1u << 17);
    R32(0x400) = iscr;
    R8(0x41) = 0;
    R8(0x7c) = 0;
    /* Interrupt status is polled; CPU interrupts remain disabled. */
    R16(INTRTXE) = 0x1f;
    R16(INTRRXE) = 0x0e;
    R8(INTRUSBE) = 0x24;
    R16(INTRTX) = 0xffff;
    R16(INTRRX) = 0xffff;
    R8(INTRUSB) = 0xff;
    bus_reset();
    delay_us(1000);
    R8(POWER) = 0x40;
}

void usb_poll(void)
{
    uint8_t events = R8(INTRUSB);
    R8(INTRUSB) = events;
    uint16_t tx_events = R16(INTRTX);
    R16(INTRTX) = tx_events;
    uint16_t rx_events = R16(INTRRX);
    R16(INTRRX) = rx_events;
    if (events & 0x24) {
        bus_reset();
        return;
    }
    control_poll((tx_events & 1) != 0);
    for (unsigned ep = COMMAND_EP; ep <= CDC_EP; ++ep) {
        if (configuration && bulk_states[ep].tx_zlp && !(halted & endpoint_mask(0x80 | ep))) {
            R8(INDEX) = ep;
            if (!(R16(TXCSR) & TX_READY)) {
                R16(TXCSR) = TX_MODE | TX_READY;
                bulk_states[ep].tx_zlp = false;
            }
        }
    }
}

static unsigned bulk_read(unsigned ep, uint8_t *data, unsigned size)
{
    struct bulk_state *bulk = &bulk_states[ep];
    if (!configuration || !size || (halted & endpoint_mask(ep))) return 0;
    R8(INDEX) = ep;
    if (!bulk->rx_packet) {
        if (!(R16(RXCSR) & RX_READY)) return 0;
        bulk->rx_left = R16(RXCOUNT);
        bulk->rx_packet = true;
    }
    unsigned n = size < bulk->rx_left ? size : bulk->rx_left;
    fifo_read(ep, data, n);
    bulk->rx_left -= n;
    if (!bulk->rx_left) {
        R16(RXCSR) = 0;
        bulk->rx_packet = false;
    }
    return n;
}

static unsigned bulk_write(unsigned ep, const uint8_t *data, unsigned size)
{
    if (!configuration || !size || (halted & endpoint_mask(0x80 | ep))) return 0;
    R8(INDEX) = ep;
    if (R16(TXCSR) & TX_READY) return 0;
    unsigned n = size > 64 ? 64 : size;
    fifo_write(ep, data, n);
    R16(TXCSR) = TX_MODE | TX_READY;
    /* A full final packet needs a ZLP to finish the host's larger read. */
    bulk_states[ep].tx_zlp = n == 64;
    return n;
}

unsigned usb_read(uint8_t *data, unsigned size)
{
    return bulk_read(CDC_EP, data, size);
}

unsigned usb_write(const uint8_t *data, unsigned size)
{
    return bulk_write(CDC_EP, data, size);
}

unsigned usb_debug_read(uint8_t *data, unsigned size)
{
    return bulk_read(COMMAND_EP, data, size);
}

unsigned usb_debug_write(const uint8_t *data, unsigned size)
{
    return bulk_write(COMMAND_EP, data, size);
}

unsigned usb_flash_read(uint8_t *data, unsigned size)
{
    return bulk_read(FLASH_EP, data, size);
}

unsigned usb_flash_write(const uint8_t *data, unsigned size)
{
    return bulk_write(FLASH_EP, data, size);
}
