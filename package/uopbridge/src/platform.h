#ifndef PLATFORM_H
#define PLATFORM_H
#include <stdint.h>
#include <stdbool.h>
#define ESP_EN_PIN 12u
#define ESP_BOOT_PIN 13u
#define TOUCH_RESET_PIN 6u
void delay_us(uint32_t us);
bool uart_set_line(uint32_t baud, uint8_t stop, uint8_t parity, uint8_t bits);
void esp_control(uint16_t bits);
void bridge_reset(void);
void bridge_receive(void);
#endif
