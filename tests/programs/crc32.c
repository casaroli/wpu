// CRC-32 (IEEE 802.3, reflected, poly 0xEDB88320) with a table built at run time.
#include <stdint.h>

static uint32_t table[256];
static uint8_t buf[4096];

__attribute__((export_name("buf_ptr"))) uint8_t *buf_ptr(void) { return buf; }

__attribute__((export_name("init"))) void init(void) {
    for (uint32_t i = 0; i < 256; i++) {
        uint32_t c = i;
        for (int k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320u ^ (c >> 1) : c >> 1;
        table[i] = c;
    }
}

__attribute__((export_name("crc32"))) uint32_t crc32(uint32_t len) {
    uint32_t c = 0xFFFFFFFFu;
    for (uint32_t i = 0; i < len && i < sizeof buf; i++) c = table[(c ^ buf[i]) & 0xFF] ^ (c >> 8);
    return c ^ 0xFFFFFFFFu;
}

// Fill the buffer with a deterministic pattern (xorshift), so tests need no host input.
__attribute__((export_name("fill"))) void fill(uint32_t seed, uint32_t len) {
    for (uint32_t i = 0; i < len && i < sizeof buf; i++) {
        seed ^= seed << 13; seed ^= seed >> 17; seed ^= seed << 5;
        buf[i] = (uint8_t)seed;
    }
}
