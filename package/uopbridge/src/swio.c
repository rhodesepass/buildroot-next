/* SWIO framing adapted from Charles Lohr's 2023 MIT implementation; see THIRD_PARTY.md. */
#include "swio.h"
#include "platform.h"

#define PG_BASE 0x02000120u
#define PG_CFG1 (PG_BASE + 4u)
#define PG_DATA (PG_BASE + 0x10u)
#define PG_PULL (PG_BASE + 0x24u)
#define SWIO_PIN 13u
#define RESET_PIN TOUCH_RESET_PIN
/* Additional 24 MHz timer waits, not physical pulse widths; see PXLogic captures. */
#define SWIO_ONE_TICKS 1u
#define SWIO_ZERO_TICKS 16u
#define SWIO_HIGH_TICKS 1u
#define SWIO_SAMPLE_TICKS 2u
static uint32_t frame_low, frame_high, frame_input, frame_output;

#ifdef SWIO_TEST
extern uint32_t swio_test_read(uintptr_t address);
extern void swio_test_write(uintptr_t address, uint32_t value);
extern uint64_t swio_test_ticks(void);
#define io_read swio_test_read
#define io_write swio_test_write
#define now swio_test_ticks
#else
static inline uint32_t io_read(uintptr_t address)
{
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    return *(volatile uint32_t *)address;
}

static inline void io_write(uintptr_t address, uint32_t value)
{
    __asm__ volatile("fence iorw, iorw" ::: "memory");
    *(volatile uint32_t *)address = value;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
}

static inline uint64_t now(void)
{
    uint64_t value;
    __asm__ volatile("rdtime %0" : "=r"(value));
    return value;
}
#endif

static void wait_ticks(unsigned count)
{
    uint64_t start = now();
    while (now() - start < count) ;
}

static inline __attribute__((always_inline)) void bit_wait(unsigned count)
{
    if (!count) return;
    uint64_t start = now();
    while (now() - start < count) ;
}

static inline __attribute__((always_inline)) void bit_store(uintptr_t address, uint32_t value)
{
#ifdef SWIO_TEST
    io_write(address, value);
#else
    *(volatile uint32_t *)address = value;
    __asm__ volatile("fence iorw, iorw" ::: "memory");
#endif
}

static void pin_output(unsigned pin, bool output)
{
    unsigned shift = (pin % 8u) * 4u;
    uintptr_t cfg = PG_BASE + (pin / 8u) * 4u;
    io_write(cfg, (io_read(cfg) & ~(15u << shift)) |
             ((uint32_t)output << shift));
}

static void swio_latch(bool high)
{
    uint32_t value = io_read(PG_DATA) & ~(1u << SWIO_PIN);
    io_write(PG_DATA, value | ((uint32_t)high << SWIO_PIN));
}

static bool line_high(void)
{
    return (io_read(PG_DATA) & (1u << SWIO_PIN)) != 0;
}

static bool wait_high(void)
{
    uint64_t start = now();
    while (!line_high()) {
        if (now() - start >= 24u * 50u) return false;
    }
    return true;
}

void swio_release(void)
{
    pin_output(SWIO_PIN, false);
    pin_output(RESET_PIN, false);
    /* External target pull-ups set idle levels, including when the target is off. */
    io_write(PG_PULL, io_read(PG_PULL) & ~((3u << (SWIO_PIN * 2u)) |
                                         (3u << (RESET_PIN * 2u))));
}

bool swio_connect(void)
{
    swio_release();
    if (!wait_high()) return false;
    swio_latch(true);
    pin_output(SWIO_PIN, true);
    wait_ticks(24u * 8u);
    return true;
}

static void send_bit(bool bit)
{
    unsigned low_ticks = bit ? SWIO_ONE_TICKS : SWIO_ZERO_TICKS;
    bit_store(PG_DATA, frame_low);
    bit_wait(low_ticks);
    bit_store(PG_DATA, frame_high);
    bit_wait(SWIO_HIGH_TICKS);
}

static bool begin(uint8_t reg, bool write)
{
    if (reg >= 128) return false;
    pin_output(SWIO_PIN, false);
    if (!wait_high()) {
        swio_release();
        return false;
    }
    /* Per-bit GPIO read-modify-write made a short pulse too long for this target.
       The synchronous frame has no concurrent PG writer, so snapshot once. */
    frame_low = io_read(PG_DATA) & ~(1u << SWIO_PIN);
    frame_high = frame_low | (1u << SWIO_PIN);
    frame_input = io_read(PG_CFG1) & ~(15u << 20);
    frame_output = frame_input | (1u << 20);
    bit_store(PG_DATA, frame_high);
    bit_store(PG_CFG1, frame_output);
    send_bit(true);
    for (unsigned mask = 64; mask; mask >>= 1) send_bit(reg & mask);
    send_bit(write);
    return true;
}

bool swio_write(uint8_t reg, uint32_t value)
{
    if (!begin(reg, true)) return false;
    for (uint32_t mask = 1u << 31; mask; mask >>= 1) send_bit(value & mask);
    wait_ticks(24u * 8u);
    return true;
}

bool swio_read(uint8_t reg, uint32_t *value)
{
    if (!value || !begin(reg, false)) return false;
    uint32_t result = 0;
    for (unsigned i = 0; i < 32; ++i) {
        bit_store(PG_DATA, frame_low);
        bit_store(PG_CFG1, frame_input);
        bit_wait(SWIO_SAMPLE_TICKS);
        result = (result << 1) | line_high();
        /* Never drive high while the target is still pulling the wire low. */
        if (!wait_high()) {
            swio_release();
            wait_ticks(24u * 8u);
            return false;
        }
        bit_store(PG_DATA, frame_high);
        bit_store(PG_CFG1, frame_output);
        bit_wait(SWIO_HIGH_TICKS);
    }
    wait_ticks(24u * 8u);
    *value = result;
    return true;
}

void swio_reset_target(void)
{
    swio_release();
    io_write(PG_DATA, io_read(PG_DATA) & ~(1u << RESET_PIN));
    pin_output(RESET_PIN, true);
    /* Drain the UART during reset so its FIFO need not hold 1 ms of traffic. */
    uint64_t start = now();
    while (now() - start < 24000u) bridge_receive();
    pin_output(RESET_PIN, false);
}
