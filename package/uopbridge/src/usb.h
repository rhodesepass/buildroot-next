#ifndef ESP_BRIDGE_USB_H
#define ESP_BRIDGE_USB_H

#include <stdint.h>

void usb_init(void);
void usb_poll(void);
unsigned usb_read(uint8_t *data, unsigned size);
unsigned usb_write(const uint8_t *data, unsigned size);

unsigned usb_debug_read(uint8_t *data, unsigned size);
unsigned usb_debug_write(const uint8_t *data, unsigned size);
unsigned usb_flash_read(uint8_t *data, unsigned size);
unsigned usb_flash_write(const uint8_t *data, unsigned size);

#endif
