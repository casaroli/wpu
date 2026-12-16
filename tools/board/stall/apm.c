/* apm: the DDR AXI performance monitor (APM_DDR, 0xFD0B0000; UG1087 APMDDR).
 *   apm start SLOT:METRIC ...   up to 10 counters: reset, select, enable
 *   apm read                    print the 10 metric counters
 *   apm dump                    every documented register, marking the ones that fault
 * Slots 0..5 are DDR controller ports 0..5. Metrics (AXI Performance Monitor, advanced
 * mode): 0 write transactions, 1 read transactions, 2 write bytes, 3 read bytes,
 * 4 write beats, 9 BVALIDs, 10 WLASTs, 11 RLASTs (checked with apmcal.c). Run as root. */
#include <fcntl.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
static volatile uint32_t *apm;
static sigjmp_buf jb;
static void bus(int s) { (void)s; siglongjmp(jb, 1); }
static int rd(unsigned off, uint32_t *v) {
    if (sigsetjmp(jb, 1)) return -1;
    *v = apm[off / 4];
    return 0;
}
static void wr(unsigned off, uint32_t v) { apm[off / 4] = v; }
int main(int argc, char **argv) {
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) { perror("/dev/mem"); return 1; }
    apm = mmap(NULL, 0x1000, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0xFD0B0000);
    if (apm == MAP_FAILED) { perror("mmap"); return 1; }
    signal(SIGBUS, bus);
    signal(SIGSEGV, bus);
    const char *cmd = argc > 1 ? argv[1] : "read";
    if (!strcmp(cmd, "dump")) {
        unsigned offs[] = {0x0, 0x4, 0x24, 0x28, 0x2c, 0x30, 0x34, 0x38, 0x44, 0x48, 0x4c, 0x100, 0x104, 0x108, 0x300, 0x304, 0x400};
        for (unsigned i = 0; i < sizeof offs / sizeof *offs; i++) {
            uint32_t v;
            if (rd(offs[i], &v)) printf("%03x fault\n", offs[i]);
            else printf("%03x %08x\n", offs[i], v);
        }
    } else if (!strcmp(cmd, "start")) {
        uint32_t msr[3] = {0, 0, 0};
        for (int i = 2; i < argc && i < 12; i++) {
            unsigned slot, met;
            if (sscanf(argv[i], "%u:%u", &slot, &met) != 2) { fprintf(stderr, "SLOT:METRIC\n"); return 1; }
            int c = i - 2;
            msr[c / 4] |= ((slot & 7) << 5 | (met & 31)) << (8 * (c % 4));
        }
        wr(0x300, 0);
        wr(0x044, msr[0]); wr(0x048, msr[1]); wr(0x04c, msr[2]);
        wr(0x300, 1u << 1);                  /* reset the metric counters */
        wr(0x300, 1u << 0 | 1u << 16);       /* enable them, and the global clock counter */
        uint32_t a = 0, b = 0, c = 0, d = 0;
        rd(0x044, &a); rd(0x048, &b); rd(0x04c, &c); rd(0x300, &d);
        printf("MSR %08x %08x %08x CR %08x\n", a, b, c, d);
    } else {
        for (int i = 0; i < 10; i++) {
            uint32_t v;
            if (rd(0x100 + 16 * i, &v)) printf("c%d fault ", i);
            else printf("c%d=%u ", i, v);
        }
        printf("\n");
    }
    return 0;
}
