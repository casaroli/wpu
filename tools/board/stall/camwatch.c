/* camwatch: sample the DDR controller's queue depths (DBGCAM, 0xFD070308) for SECS
 * seconds and print how often the write queue (64 entries) held at least 16, 32, 48
 * and 60 commands, its deepest, and the same for the low-priority read queue.
 * camwatch SECS. Run as root; it spins one CPU. */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
int main(int argc, char **argv) {
    double secs = argc > 1 ? atof(argv[1]) : 10;
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    volatile uint32_t *d = mmap(NULL, 0x1000, PROT_READ, MAP_SHARED, fd, 0xFD070000);
    if (fd < 0 || d == MAP_FAILED) { perror("/dev/mem"); return 1; }
    uint64_t n = 0, w[65] = {0}, r[128] = {0};
    double end = now() + secs;
    while (1) {
        for (int i = 0; i < 4096; i++) {
            uint32_t v = d[0x308 / 4];
            unsigned wq = (v >> 16) & 0x7f, lq = (v >> 8) & 0x7f;
            w[wq > 64 ? 64 : wq]++;
            r[lq]++;
        }
        n += 4096;
        if (now() > end) break;
    }
    int cut[] = {1, 16, 32, 48, 60};
    printf("%llu samples in %.0f s; write queue at least", (unsigned long long)n, secs);
    for (int c = 0; c < 5; c++) {
        uint64_t k = 0;
        for (int q = cut[c]; q <= 64; q++) k += w[q];
        printf(" %d: %.4f%%", cut[c], 100.0 * k / n);
    }
    int wm = 0, lm = 0;
    for (int q = 0; q <= 64; q++) if (w[q]) wm = q;
    for (int q = 0; q < 128; q++) if (r[q]) lm = q;
    printf("; deepest write %d, read (LPR) %d\n", wm, lm);
    return 0;
}
