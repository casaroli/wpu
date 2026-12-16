/* pagechurn SECS MIB: map MIB of anonymous memory, touch every page (the kernel zeroes
 * each one with clear_page), unmap; again for SECS seconds. */
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
int main(int argc, char **argv) {
    int secs = argc > 1 ? atoi(argv[1]) : 60;
    size_t len = (size_t)(argc > 2 ? atoi(argv[2]) : 64) << 20;
    time_t end = time(NULL) + secs;
    long n = 0;
    while (time(NULL) < end) {
        volatile char *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) { perror("mmap"); return 1; }
        for (size_t i = 0; i < len; i += 4096) p[i] = 1;
        munmap((void *)p, len);
        n++;
    }
    printf("pagechurn: %ld x %zu MiB zeroed in %d s\n", n, len >> 20, secs);
    return 0;
}
