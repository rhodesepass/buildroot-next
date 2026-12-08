#ifndef UOPBRIDGE_CH32_FLASH_H
#define UOPBRIDGE_CH32_FLASH_H

#include <stdbool.h>
#include <stdint.h>

#define CH32_FLASH_BASE 0x08000000u
#define CH32_FLASH_SIZE (62u * 1024u)
#define CH32_FLASH_PAGE_SIZE 256u

bool ch32_link_connect(uint32_t *chip_id);
bool ch32_link_signature(uint32_t words[4]);
bool ch32_link_restart(void);
bool ch32_flash_begin(void);
bool ch32_flash_erase(void);
bool ch32_flash_page(uint32_t address, const uint8_t *data);
bool ch32_flash_verify(uint32_t address, const uint8_t *data, unsigned length);
bool ch32_flash_end(void);

#endif
