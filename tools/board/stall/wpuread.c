/* wpuread MODE SECS: A53 loads from the WPU's AXI-Lite slave, as the daemon does.
 * reg: a global register (answered at once, no DDR).  mem: linear memory through the
 * window at 0xA8000000 (the WPU's cache fetches each line from DDR over HP0); the
 * address walks 1 MiB in 64-byte steps so most loads miss. */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
int main(int argc, char **argv) {
    int mem = argc > 1 && !strcmp(argv[1], "mem");
    int secs = argc > 2 ? atoi(argv[2]) : 60;
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) { perror("/dev/mem"); return 1; }
    size_t len = mem ? (1 << 20) : 0x1000;
    off_t base = mem ? 0xA8000000 : 0xA0000000;
    volatile uint32_t *p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, base);
    if (p == MAP_FAILED) { perror("mmap"); return 1; }
    time_t end = time(NULL) + secs;
    unsigned long n = 0, i = 0;
    uint32_t x = 0;
    while (time(NULL) < end) {
        for (int k = 0; k < 4096; k++) {
            x ^= mem ? p[(i & 0x3FFF) * 16] : p[0x28 / 4];
            i++;
        }
        n += 4096;
    }
    printf("%s: %lu loads in %d s (%.0f per s), xor %08x\n", mem ? "mem" : "reg", n, secs, n / (double)secs, x);
    return 0;
}
