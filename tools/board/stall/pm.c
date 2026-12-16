/* pm: 32-bit physical register access (devmem2's "w" is a 64-bit access on aarch64, which
 * faults at addresses that are 4 mod 8).  pm ADDR [VALUE]: read, or write then read back.
 * Run as root. */
#include <fcntl.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>
static sigjmp_buf jb;
static void bus(int s) { (void)s; siglongjmp(jb, 1); }
int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "pm ADDR [VALUE]\n"); return 2; }
    uint64_t a = strtoull(argv[1], NULL, 0);
    long pg = sysconf(_SC_PAGESIZE);
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) { perror("/dev/mem"); return 1; }
    uint8_t *m = mmap(NULL, pg, PROT_READ | PROT_WRITE, MAP_SHARED, fd, a & ~(uint64_t)(pg - 1));
    if (m == MAP_FAILED) { perror("mmap"); return 1; }
    volatile uint32_t *r = (volatile uint32_t *)(m + (a & (pg - 1)));
    signal(SIGBUS, bus);
    if (sigsetjmp(jb, 1)) { printf("%#010llx fault\n", (unsigned long long)a); return 1; }
    if (argc > 2) *r = (uint32_t)strtoul(argv[2], NULL, 0);
    printf("%#010llx %#010x\n", (unsigned long long)a, *r);
    return 0;
}
