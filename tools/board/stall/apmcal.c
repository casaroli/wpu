/* apmcal: known traffic on DDR port 3 (the WPU's HP0) to calibrate the APM's metric
 * numbers. Allocates its own zocl buffer, points the WPU's host window at it
 * (PORT_BASE), then N stores (one single-beat write each, the WPU's cache writes
 * through) and N loads 64 bytes apart (one 4-beat read each, after dropping the
 * WPU's cache), printing the 10 counters' deltas after each. Run as root, wpu-mgrd stopped. */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
struct create_bo { uint64_t size; uint32_t handle, flags; };
struct info_bo { uint32_t handle, flags; uint64_t size, paddr; };
struct gem_close { uint32_t handle, pad; };
#define IOWR(nr, sz) ((3UL << 30) | ((unsigned long)(sz) << 16) | ('d' << 8) | (nr))
#define IOW(nr, sz) ((1UL << 30) | ((unsigned long)(sz) << 16) | ('d' << 8) | (nr))
static volatile uint32_t *apm, *reg, *win;
static uint32_t base[10];
static void snap(const char *what) {
    printf("%-10s", what);
    for (int i = 0; i < 10; i++) {
        uint32_t v = apm[(0x100 + 16 * i) / 4];
        printf(" %8u", v - base[i]);
        base[i] = v;
    }
    printf("\n");
}
int main(int argc, char **argv) {
    unsigned n = argc > 1 ? atoi(argv[1]) : 4096;
    int mfd = open("/dev/mem", O_RDWR | O_SYNC);
    apm = mmap(NULL, 0x1000, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0xFD0B0000);
    reg = mmap(NULL, 0x1000, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0xA0000000);
    win = mmap(NULL, 16 << 20, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0xA8000000);
    int fd = open("/dev/dri/renderD128", O_RDWR);
    struct create_bo c = {(uint64_t)n * 64 + 4096, 0, 1u << 28};
    if (fd < 0 || ioctl(fd, IOWR(0x40, sizeof c), &c)) { perror("zocl"); return 1; }
    struct info_bo inf = {c.handle, 0, 0, 0};
    ioctl(fd, IOWR(0x45, sizeof inf), &inf);
    reg[0x074 / 4] = (uint32_t)(inf.paddr - reg[0x050 / 4]);   /* PORT_BASE = buffer - DDR_BASE */
    reg[0x058 / 4] = 1;                                         /* drop the WPU's data cache */
    printf("buffer %#llx, %u accesses 64 bytes apart\n", (unsigned long long)inf.paddr, n);
    snap("before");
    snap("idle");
    for (unsigned i = 0; i < n; i++) win[i * 16] = i;
    snap("stores");
    reg[0x058 / 4] = 1;
    uint32_t x = 0;
    for (unsigned i = 0; i < n; i++) x += win[i * 16];
    snap("loads");
    printf("check %s\n", x == (uint32_t)((uint64_t)n * (n - 1) / 2) ? "ok" : "WRONG");
    struct gem_close g = {c.handle, 0};
    ioctl(fd, IOW(0x09, sizeof g), &g);
    return 0;
}
