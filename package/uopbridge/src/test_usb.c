#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static union {
    uint8_t byte[0x2000];
    uint16_t half[0x1000];
    uint32_t word[0x800];
} registers, endpoint[5], ccu;

static uint8_t *regptr(unsigned offset)
{
    if (offset >= 0x80 && offset <= 0x9f)
        return &endpoint[registers.byte[0x42]].byte[offset];
    return &registers.byte[offset];
}

#define R8(o) (*regptr(o))
#define R16(o) (*(uint16_t *)regptr(o))
#define R32(o) (*(uint32_t *)regptr(o))
#define C32(o) (ccu.word[(o) / 4])
#define EPASS_RESCUE_DISPLAY
#include "usb.c"

static uint16_t modem_lines;
static unsigned line_calls;
static unsigned bridge_resets, debug_resets;
static unsigned rescue_resets;

void delay_us(uint32_t us) { (void)us; }
bool uart_set_line(uint32_t baud, uint8_t stop, uint8_t parity, uint8_t bits)
{
    (void)baud; (void)stop; (void)parity; (void)bits;
    ++line_calls;
    return false;
}
void esp_control(uint16_t bits) { modem_lines = bits; }
void bridge_reset(void) { ++bridge_resets; }
void debug_reset(void) { ++debug_resets; }
void rescue_reset(void) { ++rescue_resets; }

static void request(uint8_t type, uint8_t code, uint16_t value, uint16_t index, uint16_t length)
{
    uint8_t s[8] = {type, code, value, value >> 8, index, index >> 8, length, length >> 8};
    R8(INDEX) = 0;
    R16(CSR0) = EP0_RX_READY;
    setup(s);
}

static void control_event(uint16_t csr, bool interrupt)
{
    R8(INDEX) = 0;
    R16(CSR0) = csr;
    control_poll(interrupt);
}

int main(void)
{
    const uint8_t endpoints[] = {0x82, 0x02, 0x81, 0x01, 0x84, 0x83, 0x03};
    unsigned next_endpoint = 0;
    assert(sizeof(config_desc) == 120);
    assert(le16(config_desc + 2) == sizeof(config_desc));
    for (unsigned i = 0; i < sizeof(config_desc); i += config_desc[i]) {
        assert(config_desc[i] >= 2);
        assert(i + config_desc[i] <= sizeof(config_desc));
        if (config_desc[i + 1] == 5) {
            assert(next_endpoint < sizeof(endpoints));
            assert(config_desc[i + 2] == endpoints[next_endpoint++]);
            assert(le16(config_desc + i + 4) == 64);
        }
    }
    assert(next_endpoint == sizeof(endpoints));
    assert(device_desc[4] == 0xef && device_desc[5] == 2 && device_desc[6] == 1);
    assert(le16(device_desc + 8) == 0x1a86 && le16(device_desc + 10) == 0x8010);
    assert(config_desc[4] == 3);
    assert(config_desc[9] == 8 && config_desc[10] == 11);
    assert(config_desc[11] == 0 && config_desc[12] == 1);
    assert(config_desc[17] == 9 && config_desc[18] == 4 && config_desc[19] == 0);
    assert(config_desc[21] == 4 && config_desc[22] == 0xff);
    assert(config_desc[54] == 8 && config_desc[55] == 11);
    assert(config_desc[56] == 1 && config_desc[57] == 2);
    assert(config_desc[62] == 9 && config_desc[63] == 4 && config_desc[64] == 1);
    assert(config_desc[67] == 2);
    assert(config_desc[97] == 9 && config_desc[98] == 4 && config_desc[99] == 2);
    assert(config_desc[102] == 0x0a);
    usb_init();
    assert((R8(POWER) & 0x60) == 0x40);
    assert(configuration == 0 && modem_lines == 0);
    request(0x40, 0x52, 0x4645, 0x4c, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);
    request(0, 5, 42, 0, 0);
    assert(ep0_state == ADDRESS_IN && R8(FADDR) == 0);
    control_event(EP0_DATA_END, true);
    assert(R8(FADDR) == 0);
    control_event(0, false);
    assert(R8(FADDR) == 0);
    control_event(0, true);
    assert(R8(FADDR) == 42 && ep0_state == IDLE);

    request(0, 5, 43, 0, 0);
    control_event(EP0_SETUP_END, true);
    assert(R8(FADDR) == 42 && ep0_state == IDLE);
    request(0, 5, 128, 0, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);

    request(0x80, 6, 0x0200, 0, 255);
    assert(control_left == 56 && ep0_state == DATA_IN);
    assert(!(R16(CSR0) & EP0_DATA_END));
    control_event(0, true);
    assert(control_left == 0 && ep0_state == IDLE);
    assert(R16(CSR0) == (EP0_TX_READY | EP0_DATA_END));
    request(0x80, 6, 0x0200, 0, 9);
    assert(control_left == 0 && ep0_state == IDLE);
    assert(R16(CSR0) & EP0_DATA_END);
    request(0x80, 6, 0x0600, 0, 10);
    assert(R16(CSR0) & EP0_SEND_STALL);

    uint8_t data[64] = {0};
    struct bulk_state *const cdc = &bulk_states[CDC_EP];
    struct bulk_state *const command = &bulk_states[COMMAND_EP];
    struct bulk_state *const flash = &bulk_states[FLASH_EP];
    R8(INDEX) = 0;
    control_send(data, 64, 65);
    assert(ep0_state == DATA_IN && control_left == 0 && control_zlp);
    control_event(0, true);
    assert(ep0_state == IDLE && (R16(CSR0) & EP0_DATA_END));

    request(0, 9, 1, 0, 0);
    assert(configuration == 1);
    for (unsigned ep = 1; ep <= 4; ++ep) {
        assert(endpoint[ep].half[TXMAXP / 2] == 64);
        assert(endpoint[ep].half[TXFIFOADD / 2] == 8 + 16 * (ep - 1));
        if (ep < 4) {
            assert(endpoint[ep].half[RXMAXP / 2] == 64);
            assert(endpoint[ep].half[RXFIFOADD / 2] == 16 * ep);
        }
    }
    assert(endpoint[4].half[TXCSR / 2] & TX_READY);
    request(0x40, 0x52, 0x4645, 0x4c, 1);
    assert(R16(CSR0) & EP0_SEND_STALL);
    request(0x40, 0x52, 0x4645, 0x4c, 0);
    assert(ep0_state == RESCUE_RESET_IN);
    control_event(EP0_SETUP_END, true);
    assert(rescue_resets == 0 && ep0_state == IDLE);
    request(0x40, 0x52, 0x4645, 0x4c, 0);
    control_event(EP0_DATA_END, true);
    control_event(0, false);
    assert(rescue_resets == 0 && R8(POWER) == 0x40);
    control_event(0, true);
    assert(rescue_resets == 1 && R8(POWER) == 0);
    R8(POWER) = 0x40;
    request(0x81, 10, 0, 2, 1);
    assert(reply[0] == 0 && !(R16(CSR0) & EP0_SEND_STALL));
    request(1, 11, 0, 2, 0);
    assert(ep0_state == STATUS_IN);
    request(0x81, 0, 0, 2, 2);
    assert(reply[0] == 0 && !(R16(CSR0) & EP0_SEND_STALL));
    request(0x81, 10, 0, 3, 1);
    assert(R16(CSR0) & EP0_SEND_STALL);
    request(0x21, 0x22, 3, 2, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);
    request(0x21, 0x22, 3, 0, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);
    request(0x21, 0x22, 3, 1, 0);
    assert(modem_lines == 3);
    request(0x21, 0x22, 4, 1, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);
    assert(modem_lines == 3);
    request(0x21, 0x20, 0, 1, 7);
    assert(ep0_state == LINE_OUT);
    uint8_t original[7];
    memcpy(original, line_coding, 7);
    R16(RXCOUNT) = 7;
    control_event(EP0_RX_READY, true);
    assert(line_calls == 1 && ep0_state == IDLE);
    assert(R16(CSR0) & EP0_SEND_STALL);
    assert(memcmp(original, line_coding, 7) == 0);

    R8(INDEX) = CDC_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_write(data, 64) == 64 && cdc->tx_zlp);
    assert(usb_write(data, 10) == 0);
    R16(TXCSR) = TX_MODE;
    R8(INTRUSB) = 0;
    R16(INTRTX) = 2;
    R8(INDEX) = 0;
    R16(CSR0) = 0;
    usb_poll();
    assert(!cdc->tx_zlp && (endpoint[CDC_EP].half[TXCSR / 2] & TX_READY));
    R8(INDEX) = CDC_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_write(data, 17) == 17 && !cdc->tx_zlp);
    R16(RXCSR) = RX_READY;
    R16(RXCOUNT) = 64;
    assert(usb_read(data, 16) == 16);
    assert(cdc->rx_left == 48 && (R16(RXCSR) & RX_READY));
    assert(usb_read(data, 64) == 48);
    assert(!cdc->rx_packet && !(R16(RXCSR) & RX_READY));

    request(2, 3, 0, 0x83, 0);
    assert(halted == endpoint_mask(0x83) && usb_write(data, 10) == 0);
    request(0x82, 0, 0, 0x83, 2);
    assert(reply[0] == 1);
    request(2, 1, 0, 0x83, 0);
    assert(halted == 0);
    assert(endpoint[CDC_EP].half[TXCSR / 2] & TX_CLEAR_TOGGLE);
    request(0x82, 0, 0, 0x83, 2);
    assert(reply[0] == 0);

    R8(INDEX) = COMMAND_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_debug_write(data, 64) == 64 && command->tx_zlp);
    assert(usb_debug_write(data, 1) == 0);
    R8(INDEX) = FLASH_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_flash_write(data, 64) == 64 && flash->tx_zlp);
    R8(INDEX) = CDC_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_write(data, 1) == 1 && !cdc->tx_zlp);
    R8(INDEX) = COMMAND_EP;
    R16(TXCSR) = TX_MODE;
    R8(INTRUSB) = 0;
    R8(INDEX) = 0;
    R16(CSR0) = 0;
    usb_poll();
    assert(!command->tx_zlp && (endpoint[COMMAND_EP].half[TXCSR / 2] & TX_READY));
    assert(flash->tx_zlp && (endpoint[FLASH_EP].half[TXCSR / 2] & TX_READY));

    R8(INDEX) = COMMAND_EP;
    R16(RXCSR) = RX_READY;
    R16(RXCOUNT) = 64;
    assert(usb_debug_read(data, 17) == 17 && command->rx_left == 47);
    R8(INDEX) = FLASH_EP;
    R16(RXCSR) = RX_READY;
    R16(RXCOUNT) = 64;
    assert(usb_flash_read(data, 16) == 16 && flash->rx_left == 48);
    R8(INDEX) = CDC_EP;
    R16(RXCSR) = RX_READY;
    R16(RXCOUNT) = 8;
    assert(usb_read(data, 3) == 3 && cdc->rx_left == 5);
    request(2, 3, 0, 1, 0);
    assert(usb_debug_read(data, 64) == 0);
    assert(cdc->rx_left == 5 && cdc->rx_packet);
    assert(usb_read(data, 64) == 5);
    assert(usb_flash_read(data, 64) == 48 && !flash->rx_packet);
    request(0x82, 0, 0, 1, 2);
    assert(reply[0] == 1);
    request(2, 1, 0, 1, 0);
    assert(!command->rx_packet && !command->rx_left);
    assert(endpoint[COMMAND_EP].half[RXCSR / 2] & RX_CLEAR_TOGGLE);

    request(2, 3, 0, 0x82, 0);
    assert(usb_flash_write(data, 1) == 0 && !flash->tx_zlp);
    R8(INDEX) = COMMAND_EP;
    R16(TXCSR) = TX_MODE;
    assert(usb_debug_write(data, 1) == 1);
    request(0x82, 0, 0, 0x82, 2);
    assert(reply[0] == 1);
    request(2, 1, 0, 0x82, 0);
    assert(endpoint[FLASH_EP].half[TXCSR / 2] & TX_CLEAR_TOGGLE);
    request(2, 3, 0, 0x84, 0);
    assert(endpoint[CDC_NOTIFY_EP].half[TXCSR / 2] & TX_STALL);
    request(2, 1, 0, 0x84, 0);
    assert(endpoint[CDC_NOTIFY_EP].half[TXCSR / 2] & TX_CLEAR_TOGGLE);
    request(2, 3, 0, 4, 0);
    assert(R16(CSR0) & EP0_SEND_STALL);

    *command = *flash = *cdc = (struct bulk_state){33, true, true};
    request(0, 9, 0, 0, 0);
    assert(configuration == 0);
    for (unsigned ep = COMMAND_EP; ep <= CDC_EP; ++ep) {
        assert(!bulk_states[ep].tx_zlp && !bulk_states[ep].rx_packet && !bulk_states[ep].rx_left);
    }
    assert(usb_write(data, 10) == 0 && usb_read(data, 10) == 0);
    assert(usb_debug_write(data, 10) == 0 && usb_debug_read(data, 10) == 0);
    assert(usb_flash_write(data, 10) == 0 && usb_flash_read(data, 10) == 0);
    request(0, 9, 1, 0, 0);
    request(0x21, 0x20, 0, 1, 7);
    R8(INTRUSB) = 4;
    usb_poll();
    assert(configuration == 0 && ep0_state == IDLE && R8(FADDR) == 0 && modem_lines == 0);
    assert(bridge_resets == 5 && debug_resets == 5);
    puts("USB control state, descriptors, reset and bulk backpressure: PASS");
    return 0;
}
