/* samp TID SEC PERIOD: sample one thread's PC every PERIOD core cycles (user and
 * kernel) for SEC s; print the PCs (hex), one per line, and the count on stderr.
 * `tools/board/prof.py` turns two such files into a profile by function.
 *
 * Build on the board (gcc -O2 -o samp tools/board/samp.c) and run as root. Keep
 * PERIOD well above a host call's cycles (200003 at 1.2 GHz: every 167 us), or the
 * sampling interrupts change what it measures. */
#include <linux/perf_event.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define PAGES 64

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "samp TID SEC PERIOD\n"); return 2; }
    int tid = atoi(argv[1]);
    double sec = atof(argv[2]);
    struct perf_event_attr a = {0};
    a.size = sizeof a;
    a.type = PERF_TYPE_HARDWARE;
    a.config = PERF_COUNT_HW_CPU_CYCLES;
    a.sample_period = strtoull(argv[3], 0, 0);
    a.sample_type = PERF_SAMPLE_IP;
    a.disabled = 1;
    a.exclude_hv = 1;
    int fd = syscall(SYS_perf_event_open, &a, tid, -1, -1, 0);
    if (fd < 0) { perror("perf_event_open"); return 1; }
    long pg = sysconf(_SC_PAGESIZE);
    struct perf_event_mmap_page *m = mmap(0, (PAGES + 1) * pg, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (m == MAP_FAILED) { perror("mmap"); return 1; }
    char *data = (char *)m + pg;
    uint64_t size = PAGES * pg, lost = 0, n = 0;
    ioctl(fd, PERF_EVENT_IOC_ENABLE, 0);
    double end = now() + sec;
    for (int last = 0; !last;) {
        last = now() > end;
        if (last) ioctl(fd, PERF_EVENT_IOC_DISABLE, 0);
        uint64_t head = __atomic_load_n(&m->data_head, __ATOMIC_ACQUIRE), tail = m->data_tail;
        while (tail < head) {
            struct perf_event_header h;
            char rec[64];
            for (unsigned i = 0; i < sizeof h; i++) ((char *)&h)[i] = data[(tail + i) % size];
            for (unsigned i = 0; i < h.size && i < sizeof rec; i++) rec[i] = data[(tail + i) % size];
            if (h.type == PERF_RECORD_SAMPLE) {
                uint64_t ip;
                memcpy(&ip, rec + sizeof h, 8);
                printf("%llx\n", (unsigned long long)ip);
                n++;
            } else if (h.type == PERF_RECORD_LOST) {
                uint64_t l;
                memcpy(&l, rec + sizeof h + 8, 8);
                lost += l;
            }
            tail += h.size;
        }
        __atomic_store_n(&m->data_tail, tail, __ATOMIC_RELEASE);
        usleep(5000);
    }
    fprintf(stderr, "%llu samples, %llu lost\n", (unsigned long long)n, (unsigned long long)lost);
    return 0;
}
