/* pmc TID SEC [u|k|a] [EVENT...]: count the A53's PMU events in one thread for SEC s,
 * in user mode, kernel mode or both (a, the default). EVENTs are names from
 * /sys/bus/event_source/devices/armv8_pmuv3/events (six at most besides cpu_cycles);
 * the default: cpu_cycles inst_retired l1d_cache_refill l2d_cache_refill
 * l1i_cache_refill l1d_tlb_refill bus_access.
 *
 * The PYNQ kernel has perf_event but no perf tool; build on the board with
 *   gcc -O2 -o pmc tools/board/pmc.c
 * and run as root (perf_event_paranoid is 2). A thread's counts advance only while it
 * runs: "running" is its CPU time in the window. */
#include <linux/perf_event.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>

#define MAXEV 8

static const char *dflt[] = {"cpu_cycles", "inst_retired", "l1d_cache_refill", "l2d_cache_refill",
                             "l1i_cache_refill", "l1d_tlb_refill", "bus_access"};

static long rd(const char *path) {
    FILE *f = fopen(path, "r");
    if (!f) { perror(path); exit(1); }
    char b[64] = {0};
    if (!fgets(b, sizeof b, f)) exit(1);
    fclose(f);
    char *e = strstr(b, "event=");
    return strtol(e ? e + 6 : b, 0, 0);
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "pmc TID SEC [u|k|a] [EVENT...]\n"); return 2; }
    int tid = atoi(argv[1]), sec = atoi(argv[2]);
    char m = argc > 3 ? argv[3][0] : 'a';
    const char **names = dflt;
    unsigned n = sizeof dflt / sizeof *dflt;
    if (argc > 4) {
        names = (const char **)argv + 4;
        n = argc - 4 > MAXEV ? MAXEV : argc - 4;
    }
    long type = rd("/sys/bus/event_source/devices/armv8_pmuv3/type");
    int lead = -1;
    for (unsigned i = 0; i < n; i++) {
        char p[256];
        snprintf(p, sizeof p, "/sys/bus/event_source/devices/armv8_pmuv3/events/%s", names[i]);
        struct perf_event_attr a = {0};
        a.size = sizeof a;
        a.type = type;
        a.config = rd(p);
        a.disabled = i == 0;
        a.exclude_kernel = m == 'u';
        a.exclude_user = m == 'k';
        a.exclude_hv = 1;
        a.read_format = PERF_FORMAT_GROUP | PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING;
        int fd = syscall(SYS_perf_event_open, &a, tid, -1, lead, 0);
        if (fd < 0) { perror(names[i]); return 1; }
        if (i == 0) lead = fd;
    }
    ioctl(lead, PERF_EVENT_IOC_ENABLE, PERF_IOC_FLAG_GROUP);
    sleep(sec);
    ioctl(lead, PERF_EVENT_IOC_DISABLE, PERF_IOC_FLAG_GROUP);
    unsigned long long v[3 + MAXEV];
    if (read(lead, v, sizeof v) < 0) { perror("read"); return 1; }
    printf("enabled %.3f s running %.3f s\n", v[1] / 1e9, v[2] / 1e9);
    for (unsigned i = 0; i < n; i++) printf("%-18s %12llu\n", names[i], v[3 + i]);
    return 0;
}
