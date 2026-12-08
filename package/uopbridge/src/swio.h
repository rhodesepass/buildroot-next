#ifndef UOPBRIDGE_SWIO_H
#define UOPBRIDGE_SWIO_H
#include <stdint.h>
#include <stdbool.h>

bool swio_connect(void);
void swio_release(void);
bool swio_read(uint8_t reg, uint32_t *value);
bool swio_write(uint8_t reg, uint32_t value);
void swio_reset_target(void);
#endif
