#include <assert.h>
#include <stdio.h>
#include <string.h>
#define SWIO_TEST
#include "swio.c"

static uint32_t cfg0, cfg, data, pull;
static uint64_t clock_ticks, low_at, released_at;
static uint32_t target_word;
static unsigned pulses, read_bits, reset_pulses;
static unsigned receive_calls;
static unsigned stuck_on_bit;
static uint64_t widths[64];
static bool target_read, stuck, receiving;

uint64_t swio_test_ticks(void) { return clock_ticks++; }

uint32_t swio_test_read(uintptr_t address)
{
    if (address == PG_BASE) return cfg0;
    if (address == PG_CFG1) return cfg;
    if (address == PG_PULL) return pull;
    assert(address == PG_DATA);
    uint32_t value = data;
    if (((cfg >> 20) & 15) == 0) {
        bool high = !stuck;
        if (receiving && read_bits == stuck_on_bit) high = false;
        if (receiving && !(target_word & (1u << (32 - read_bits))) &&
            clock_ticks - released_at < SWIO_SAMPLE_TICKS * 3u)
            high = false;
        value = (value & ~(1u << SWIO_PIN)) | ((uint32_t)high << SWIO_PIN);
    }
    return value;
}

void swio_test_write(uintptr_t address, uint32_t value)
{
    if (address == PG_PULL) { pull = value; return; }
    uintptr_t reset_cfg = PG_BASE + (RESET_PIN / 8u) * 4u;
    unsigned reset_shift = (RESET_PIN % 8u) * 4u;
    if (address == reset_cfg && ((value >> reset_shift) & 15) == 1 &&
        ((swio_test_read(reset_cfg) >> reset_shift) & 15) == 0) {
        assert(!(data & (1u << RESET_PIN)));
        ++reset_pulses;
    }
    if (address == PG_BASE) { cfg0 = value; return; }
    if (address == PG_CFG1) {
        bool was_output = ((cfg >> 20) & 15) == 1;
        bool output = ((value >> 20) & 15) == 1;
        if (was_output && !output && !(data & (1u << SWIO_PIN)) && target_read) {
            assert(read_bits < 32);
            ++read_bits;
            receiving = true;
            released_at = clock_ticks;
        }
        if (output && receiving) {
            assert(swio_test_read(PG_DATA) & (1u << SWIO_PIN));
            receiving = false;
        }
        cfg = value;
        return;
    }
    assert(address == PG_DATA);
    if (((cfg >> 20) & 15) == 1) {
        if ((data & (1u << SWIO_PIN)) && !(value & (1u << SWIO_PIN)))
            low_at = clock_ticks;
        if (!(data & (1u << SWIO_PIN)) && (value & (1u << SWIO_PIN))) {
            assert(pulses < 64);
            widths[pulses++] = clock_ticks - low_at;
        }
    }
    data = value;
}

void delay_us(uint32_t us) { clock_ticks += us * 24u; }
void bridge_receive(void) { ++receive_calls; }

static void fresh(void)
{
    cfg = 0x22220055;
    cfg0 = 0x55555555;
    data = (1u << 7) | (1u << 12);
    pull = 0xffffffff;
    clock_ticks = pulses = read_bits = reset_pulses = 0;
    stuck_on_bit = receive_calls = 0;
    receiving = target_read = stuck = false;
    memset(widths, 0, sizeof(widths));
}

static void check_bit(unsigned index, bool bit)
{
    unsigned expected = bit ? SWIO_ONE_TICKS : SWIO_ZERO_TICKS;
    assert(widths[index] >= expected);
    assert(widths[index] <= expected + 1u);
}

int main(void)
{
    fresh();
    swio_release();
#if TOUCH_RESET_PIN == 6u
    assert(cfg == 0x22020055 && cfg0 == 0x50555555);
#else
    assert(cfg == 0x02020055 && cfg0 == 0x55555555);
#endif
    assert(pull == (0xffffffffu & ~((3u << 26) | (3u << (RESET_PIN * 2u)))));
    assert(swio_connect());
    assert(((cfg >> 20) & 15) == 1);
    assert(((swio_test_read(PG_BASE + (RESET_PIN / 8u) * 4u) >> ((RESET_PIN % 8u) * 4u)) & 15) == 0);
    assert(swio_write(0x52, 0x89abcdef));
    assert((data & ~(1u << SWIO_PIN)) == ((1u << 7) | (1u << 12)));
    assert(pulses == 41);
    check_bit(0, true);
    for (unsigned i = 0; i < 7; ++i) check_bit(i + 1, (0x52 >> (6 - i)) & 1);
    check_bit(8, true);
    for (unsigned i = 0; i < 32; ++i) check_bit(i + 9, (0x89abcdefu >> (31 - i)) & 1);

    fresh();
    assert(swio_connect());
    target_read = true;
    target_word = 0x89abcdef;
    uint32_t value = 0;
    assert(swio_read(0x11, &value));
    assert(value == target_word && read_bits == 32 && pulses == 9);
    assert((data & ~(1u << SWIO_PIN)) == ((1u << 7) | (1u << 12)));
    check_bit(8, false);

    swio_release();
    stuck = true;
    uint64_t start = clock_ticks;
    assert(!swio_connect());
    assert(clock_ticks - start >= 1200 && clock_ticks - start < 1300);
    assert(((cfg >> 20) & 15) == 0);
    value = 0x12345678;
    assert(!swio_read(0x11, &value) && value == 0x12345678);
    unsigned before = pulses;
    assert(!swio_write(128, 0));
    assert(!swio_read(0, NULL));
    assert(pulses == before);
    swio_reset_target();
    assert(receive_calls >= 24000u - 1u);
    assert(reset_pulses == 1 && ((cfg >> 20) & 15) == 0);
    assert(((swio_test_read(PG_BASE + (RESET_PIN / 8u) * 4u) >> ((RESET_PIN % 8u) * 4u)) & 15) == 0);
    assert((cfg & 0xffff) == 0x55);

    fresh();
    assert(swio_connect());
    target_read = true;
    target_word = 0xffffffff;
    stuck_on_bit = 17;
    value = 0x12345678;
    assert(!swio_read(0x11, &value));
    assert(read_bits == 17 && value == 0x12345678);
    assert(((cfg >> 20) & 15) == 0);
    puts("SWIO: pin isolation, MSB-first framing, configured waits, read turnaround, timeout and reset: PASS");
}
