/* pm: 32-bit physical register access (devmem2's "w" is a 64-bit access on aarch64, which
 * faults at addresses that are 4 mod 8).  pm ADDR [VALUE]: read, or write then read back.
 * Run as root.
 *
 * ADDR and VALUE must be whole numbers (C syntax: 0x.., 0.., decimal), and ADDR must not
 * be in a "System RAM" range of /proc/iomem: pm is for device registers.  Without these
 * checks `pm r 0x004` parsed "r" as address 0 and wrote 4 into the kernel's page there
 * (17 Dec 2026: the root filesystem's cached group descriptors). */
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
static sigjmp_buf jb;
static void bus(int s) { (void)s; siglongjmp(jb, 1); }
static int usage(void) { fprintf(stderr, "pm ADDR [VALUE]\n"); return 2; }

/* The whole string as a number, or -1. */
static int num(const char *s, uint64_t max, uint64_t *out) {
    char *end;
    errno = 0;
    if (*s == '-' || *s == '+') return -1;
    unsigned long long v = strtoull(s, &end, 0);
    if (errno || end == s || *end || v > max) return -1;
    *out = v;
    return 0;
}

/* 1 if a lies in a top-level "System RAM" range of /proc/iomem, 0 if not, -1 if unknown. */
static int in_ram(uint64_t a) {
    FILE *f = fopen("/proc/iomem", "r");
    if (!f) return -1;
    char line[256];
    int seen = 0, hit = 0;
    while (fgets(line, sizeof line, f)) {
        uint64_t lo, hi;
        if (line[0] == ' ') continue; /* nested entries lie inside a top-level one */
        if (sscanf(line, "%" SCNx64 "-%" SCNx64, &lo, &hi) != 2) continue;
        if (hi) seen = 1;             /* all zeros: not root, the ranges are hidden */
        if (strstr(line, ": System RAM") && a >= lo && a <= hi) hit = 1;
    }
    fclose(f);
    return seen ? hit : -1;
}

int main(int argc, char **argv) {
    uint64_t a, v = 0;
    if (argc < 2 || argc > 3) return usage();
    if (num(argv[1], UINT64_MAX, &a) || (a & 3)) {
        fprintf(stderr, "pm: bad ADDR '%s' (a number, 4-byte aligned)\n", argv[1]);
        return usage();
    }
    if (argc > 2 && num(argv[2], UINT32_MAX, &v)) {
        fprintf(stderr, "pm: bad VALUE '%s' (a 32-bit number)\n", argv[2]);
        return usage();
    }
    int ram = in_ram(a);
    if (ram) {
        fprintf(stderr, ram > 0 ? "pm: %#llx is System RAM, not a register\n"
                                : "pm: cannot read /proc/iomem to check %#llx (run as root)\n",
                (unsigned long long)a);
        return 1;
    }
    long pg = sysconf(_SC_PAGESIZE);
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) { perror("/dev/mem"); return 1; }
    uint8_t *m = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_SHARED, fd, a & ~(uint64_t)(pg - 1));
    if (m == MAP_FAILED) { perror("mmap"); return 1; }
    volatile uint32_t *r = (volatile uint32_t *)(m + (a & (pg - 1)));
    signal(SIGBUS, bus);
    if (sigsetjmp(jb, 1)) { printf("%#010llx fault\n", (unsigned long long)a); return 1; }
    if (argc > 2) *r = (uint32_t)v;
    printf("%#010llx %#010x\n", (unsigned long long)a, *r);
    return 0;
}
