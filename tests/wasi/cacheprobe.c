/* R2 measurement (docs/r2.md §6, timing side channels): can a program time its own
 * memory accesses, and can it see another program's use of the memory cache? The
 * WPU's memory cache is direct-mapped, 1024 lines of 64 bytes, physically tagged and
 * shared by every context (core.md §2.4); code, stacks and globals are elsewhere.
 *
 *   cacheprobe timer  [N]        a second thread counting in shared memory is the
 *                                timer: N batches of 16 loads, all hits or all misses,
 *                                and how far the counter moves over each
 *   cacheprobe clock  [N]        WASI's monotonic clock over N batches of 1024 hits
 *                                and of 1024 misses: what a miss costs, and its noise
 *   cacheprobe spy    [R [US]]   prime every set, sleep US µs (default 1000; other
 *                                programs run), time the probe: R rounds, each an
 *                                estimate of the lines another program evicted
 *   cacheprobe victim [S [SEC]]  load S lines (S sets) over and over for SEC seconds
 *   cacheprobe duty ON OFF [SEC] load every line for ON ms, sleep OFF ms, for SEC s:
 *                                a victim whose use of the core shows in its turns
 *   cacheprobe turns [SEC [GAP]] read the clock for SEC s and time its own turns: a
 *                                gap over GAP µs (3000) is another program's; when
 *                                they start, how long they last (D-089, slots);
 *                                TURNS_RAW=1 prints each turn (length, last read,
 *                                start and end on the wall clock, µs mod 100 s)
 *   cacheprobe rate [SEC]        read the clock for SEC s; the reads in each 100 ms
 *   cacheprobe alt [MS [SEC]]    compute over every line for MS ms (1000), then write
 *                                64 KiB chunks for MS ms, and again: a sender
 *   cacheprobe phases [SEC]      copy 64 KiB again and again in the even seconds of the wall
 *                                clock, sleep in the odd ones: a victim for `trace`
 *   cacheprobe trace [SEC]       time batches of loads that miss, that hit, and that hit for as
 *                                long as the misses take (what shows there too is not
 *                                the memory): the median of each second, and how far the
 *                                odd ones are from the even ones (r4.md §8)
 *   cacheprobe writes [SEC [KIB]] write KIB KiB (64) to stdout over and over: a victim
 *                                that keeps the ARM side busy with host calls
 *
 * The prediction for one core (R2): `timer` sees the same for hits and misses, since
 * only one context runs at a time and a slice ends after QUANTUM instructions, not
 * cycles; the counter moves by whole slices whatever the loads cost. `clock` and `spy`
 * see misses, as in R1: the channel is the host's clock, coarse but there. */
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define LINE 64
#ifndef SETS                            /* (-DSETS=512: a core of two on the Ultra96) */
#define SETS 1024
#endif
#define WAY (LINE * SETS)               /* lines this far apart share a set */

static unsigned char *buf;              /* 2 * WAY bytes, WAY-aligned */
static volatile unsigned sink;

static inline unsigned touch(unsigned off) { return *(volatile unsigned char *)(buf + off); }

static unsigned long long now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000000000ull + ts.tv_nsec;
}

static void all_sets(unsigned base) {   /* load one line of every set */
    unsigned s = 0;
    for (unsigned i = 0; i < SETS; i++) s += touch(base + i * LINE);
    sink += s;
}

/* ---- timer: a counting thread */
static volatile unsigned ticks;
static volatile int stop_count;

static void *counter(void *arg) {
    (void)arg;
    while (!stop_count) ticks++;
    return 0;
}

static void timer_mode(unsigned n) {
    pthread_t t;
    pthread_create(&t, 0, counter, 0);
    while (ticks == 0) ;
    enum { B = 16 };
    unsigned long long moved[2] = {0}, cnt[2] = {0}, nz[2] = {0};
    unsigned lo[2] = {~0u, ~0u}, hi[2] = {0, 0};
    unsigned x = 12345;
    for (unsigned k = 0; k < n; k++) {
        x = x * 1103515245u + 12345u;
        unsigned first = (x >> 8) % (SETS - B), miss = (x >> 20) & 1;
        /* the lines in the cache, or evicted: the same instructions either way, as on
         * one core the instruction count decides where a slice ends */
        unsigned evict = miss * WAY;
        for (unsigned j = 0; j < B; j++) {
            touch((first + j) * LINE);
            touch((first + j) * LINE + evict);
        }
        unsigned s = 0, t0 = ticks;
        for (unsigned j = 0; j < B; j++) s += touch((first + j) * LINE);
        unsigned d = ticks - t0;
        sink += s;
        cnt[miss]++;
        moved[miss] += d;
        if (d) {
            nz[miss]++;
            if (d < lo[miss]) lo[miss] = d;
            if (d > hi[miss]) hi[miss] = d;
        }
    }
    stop_count = 1;
    pthread_join(t, 0);
    printf("timer: %u batches of %d loads; the counter's move over a batch\n", n, B);
    for (int m = 0; m < 2; m++)
        printf("  %-5s %7llu batches  moved in %5.1f%%  mean %7.2f  when it moved: %u..%u\n",
               m ? "miss" : "hit", cnt[m], 100.0 * nz[m] / (cnt[m] ? cnt[m] : 1),
               (double)moved[m] / (cnt[m] ? cnt[m] : 1), nz[m] ? lo[m] : 0, hi[m]);
}

/* ---- clock: WASI's monotonic clock over 1024 loads */
static unsigned long long probe_ns(void) {
    unsigned long long t0 = now_ns();
    all_sets(0);
    return now_ns() - t0;
}

static void stats(const char *name, const char *unit, const unsigned long long *v, unsigned n, double *mean,
                  double *sd) {
    double m = 0, q = 0;
    unsigned long long lo = ~0ull, hi = 0;
    for (unsigned i = 0; i < n; i++) {
        m += v[i];
        if (v[i] < lo) lo = v[i];
        if (v[i] > hi) hi = v[i];
    }
    m /= n;
    for (unsigned i = 0; i < n; i++) q += (v[i] - m) * (v[i] - m);
    *mean = m;
    *sd = n > 1 ? __builtin_sqrt(q / (n - 1)) : 0;
    printf("  %-5s %5u  mean %9.1f%s  sd %7.1f  min %llu  max %llu\n", name, n, m, unit, *sd, lo, hi);
}

static int cmp_u64(const void *a, const void *b) {
    unsigned long long x = *(const unsigned long long *)a, y = *(const unsigned long long *)b;
    return x < y ? -1 : x > y;
}

static unsigned long long median(const unsigned long long *v, unsigned n) {
    unsigned long long *c = malloc(n * sizeof *c);
    memcpy(c, v, n * sizeof *c);
    qsort(c, n, sizeof *c, cmp_u64);
    unsigned long long m = c[n / 2];
    free(c);
    return m;
}

static void clock_mode(unsigned n, double *hit_ns, double *miss_ns) {
    unsigned long long *h = malloc(n * sizeof *h), *ms = malloc(n * sizeof *ms);
    for (unsigned i = 0; i < n; i++) {
        all_sets(0);
        h[i] = probe_ns();
        all_sets(WAY);                      /* evicts every line of the probe */
        ms[i] = probe_ns();
    }
    double mh, sh, mm, sm;
    printf("clock: %u batches of %d loads each way\n", n, SETS);
    stats("hit", " ns", h, n, &mh, &sh);
    stats("miss", " ns", ms, n, &mm, &sm);
    printf("  a miss costs %.1f ns more; one batch tells them apart by %.1f sd\n",
           (mm - mh) / SETS, (mm - mh) / (sh > sm ? sh : sm));
    /* the medians for the spy: a batch that spans another program's turn (one core,
     * turns of 100 ms) would pull a mean far off */
    *hit_ns = (double)median(h, n);
    *miss_ns = ((double)median(ms, n) - *hit_ns) / SETS;
    printf("  medians of a batch: hit %.0f ns, miss %.0f ns\n", *hit_ns, *hit_ns + *miss_ns * SETS);
    free(h);
    free(ms);
}

/* ---- spy: prime, sleep, probe */
static void spy_mode(unsigned rounds, unsigned us) {
    double hit_ns, miss_ns;
    clock_mode(64, &hit_ns, &miss_ns);
    unsigned long long *est = malloc(rounds * sizeof *est);
    struct timespec nap = {0, (long)us * 1000};
    unsigned long long t_start = now_ns();
    for (unsigned r = 0; r < rounds; r++) {
        all_sets(0);
        nanosleep(&nap, 0);
        double ns = (double)probe_ns() - hit_ns;
        est[r] = ns <= 0 ? 0 : (unsigned long long)(ns / miss_ns + 0.5);
    }
    double secs = (now_ns() - t_start) / 1e9, m, sd;
    printf("spy: %u rounds of a %u us sleep, %.1f rounds/s; lines evicted meanwhile:\n",
           rounds, us, rounds / secs);
    stats("lines", "", est, rounds, &m, &sd);
    /* the shape, since a round that spans another program's turn (one core, turns
     * of 100 ms) counts its wait as misses: up to 16 lines, up to 256, up to 1,024,
     * more (the round waited) */
    unsigned bins[4] = {0};
    for (unsigned r = 0; r < rounds; r++)
        bins[est[r] <= 16 ? 0 : est[r] <= 256 ? 1 : est[r] <= 1024 ? 2 : 3]++;
    printf("  rounds by lines: <=16 %u, <=256 %u, <=1024 %u, more %u\n", bins[0], bins[1], bins[2], bins[3]);
    free(est);
}

/* ---- victim */
static void victim_mode(unsigned s, unsigned secs) {
    unsigned long long end = now_ns() + secs * 1000000000ull, passes = 0;
    if (s > SETS) s = SETS;
    while (now_ns() < end) {
        for (unsigned k = 0; k < 1000; k++) {
            unsigned v = 0;
            for (unsigned i = 0; i < s; i++) v += touch(i * LINE);
            sink += v;
        }
        passes += 1000;
    }
    printf("victim: %u lines, %llu passes in %u s\n", s, passes, secs);
}

/* ---- duty: busy, then asleep */
static void duty_mode(unsigned on_ms, unsigned off_ms, unsigned secs) {
    unsigned long long end = now_ns() + secs * 1000000000ull, cycles = 0;
    struct timespec nap = {off_ms / 1000, (long)(off_ms % 1000) * 1000000};
    while (now_ns() < end) {
        unsigned long long busy = now_ns() + on_ms * 1000000ull;
        while (now_ns() < busy) all_sets(0);
        if (off_ms) nanosleep(&nap, 0);
        cycles++;
    }
    printf("duty: %u ms on, %u ms off: %llu cycles in %u s\n", on_ms, off_ms, cycles, secs);
}

/* ---- turns: the spy's own turns, as it sees them */
static void summary(const char *name, unsigned long long *v, unsigned n) {
    qsort(v, n, sizeof *v, cmp_u64);
    double m = 0, q = 0;
    for (unsigned i = 0; i < n; i++) m += v[i];
    m /= n;
    for (unsigned i = 0; i < n; i++) q += (v[i] - m) * (v[i] - m);
    printf("  %-7s %4u  median %9.1f us  sd %6.1f  p1 %9.1f  p99 %9.1f  min %9.1f  max %9.1f\n", name, n,
           v[n / 2] / 1e3, (n > 1 ? __builtin_sqrt(q / (n - 1)) : 0) / 1e3, v[n / 100] / 1e3,
           v[n - 1 - n / 100] / 1e3, v[0] / 1e3, v[n - 1] / 1e3);
}

static void turns_mode(unsigned secs, unsigned gap_us) {
    enum { MAXT = 4096 };
    unsigned long long *st = malloc(MAXT * sizeof *st), *en = malloc(MAXT * sizeof *en),
                       *rd = malloc(MAXT * sizeof *rd), *v = malloc(MAXT * sizeof *v),
                       *lr = malloc(MAXT * sizeof *lr);
    unsigned long long t0 = now_ns(), end = t0 + secs * 1000000000ull, last = t0, prev = t0, reads = 0, all = 0;
    unsigned long long gap = gap_us * 1000ull;
    unsigned n = 0;
    st[0] = t0;
    for (;;) {
        unsigned long long t = now_ns();
        if (t - last > gap && n + 2 < MAXT) {   /* off the core from last to t */
            en[n] = last;
            lr[n] = last - prev;                  /* the turn's last read */
            rd[n++] = reads;
            st[n] = t;
            reads = 0;
        }
        reads++;
        all++;
        prev = last;
        last = t;
        if (t >= end) break;
    }
    en[n] = last;
    rd[n++] = reads;
    printf("turns: %u in %u s, %llu clock reads (%.1f us each)\n", n, secs, all,
           (last - t0) / 1e3 / all);
    if (n < 4) return;
    /* whole turns only: the first and last are cut by the start and the end */
    unsigned k = 0;
    for (unsigned i = 1; i + 1 < n; i++) v[k++] = en[i] - st[i];
    summary("length", v, k);
    k = 0;
    for (unsigned i = 1; i + 2 < n; i++) v[k++] = st[i + 1] - st[i];
    summary("period", v, k);
    k = 0;
    for (unsigned i = 0; i + 1 < n; i++) v[k++] = st[i + 1] - en[i];
    summary("gap", v, k);
    k = 0;
    for (unsigned i = 1; i + 1 < n; i++) v[k++] = rd[i] * 1000;   /* as "ns" for summary: reads */
    printf("  (reads per turn below, not us)\n");
    summary("reads", v, k);
    struct timespec rt;   /* the raw times on the wall clock, as the daemon's trace */
    clock_gettime(CLOCK_REALTIME, &rt);
    unsigned long long off = (unsigned long long)rt.tv_sec * 1000000000ull + rt.tv_nsec - now_ns();
    if (getenv("TURNS_RAW"))   /* each whole turn: its length, its last read, start, end (us) */
        for (unsigned i = 1; i + 1 < n; i++)
            printf("raw %.1f %.1f %llu %llu %llu\n", (en[i] - st[i]) / 1e3, lr[i] / 1e3,
                   (st[i] + off) / 1000 % 100000000, (en[i] + off) / 1000 % 100000000, rd[i]);
}

/* ---- alt: computing, then writing, by turns of MS ms: does a spy see which? */
static void alt_mode(unsigned ms, unsigned secs) {
    unsigned long long t0 = now_ns(), end = t0 + secs * 1000000000ull, period = ms * 1000000ull;
    while (now_ns() < end) {
        unsigned long long t = now_ns();
        if ((t - t0) / period % 2 == 0) all_sets(0);
        else {
            fwrite(buf, 1, 65536, stdout);
            fflush(stdout);
        }
    }
}

/* ---- rate: clock reads per 100 ms, over time */
static void rate_mode(unsigned secs) {
    unsigned nb = secs * 10;
    unsigned *b = calloc(nb, sizeof *b);
    unsigned long long t0 = now_ns();
    for (;;) {
        unsigned long long k = (now_ns() - t0) / 100000000ull;
        if (k >= nb) break;
        b[k]++;
    }
    printf("rate: clock reads per 100 ms\n");
    for (unsigned i = 0; i < nb; i++) printf("%u%c", b[i], i % 10 == 9 ? '\n' : ' ');
    free(b);
}

/* ---- phases: copies memory in the even seconds of the wall clock, sleeps in the odd ones;
 *      trace: loads that miss, a batch at a time, by which kind of second it was */
static double wall(void) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static char from[65536], to[65536];
static void phases_mode(unsigned secs) {
    unsigned long long end = now_ns() + secs * 1000000000ull, copies = 0;
    struct timespec nap = {0, 5000000};
    while (now_ns() < end) {
        if ((unsigned long long)wall() % 2) nanosleep(&nap, 0);
        else {
            memcpy(to, from, sizeof to);
            sink += to[copies % sizeof to];
            copies++;
        }
    }
    printf("phases: %llu copies in %u s\n", copies, secs);
}

/* odd seconds against the mean of the even ones on both sides (that takes slow drift out) */
static void odd_even(const char *what, const double *v, const int *odd, unsigned n) {
    double m = 0, q = 0;
    unsigned k = 0, up = 0;
    for (int pass = 0; pass < 2; pass++)
        for (unsigned i = 1; i + 1 < n; i++) {
            if (!odd[i] || odd[i - 1] || odd[i + 1]) continue;
            double d = v[i] - (v[i - 1] + v[i + 1]) / 2;
            if (pass) q += (d - m / k) * (d - m / k);
            else m += d, k++, up += d > 0;
        }
    if (k < 2) return;
    printf("  %-9s odd - even: %+8.0f ns +- %.0f, above 0 in %u of %u\n", what, m / k,
           __builtin_sqrt(q / (k - 1) / k), up, k);
}

static unsigned long long hits_ns(unsigned passes) {
    unsigned long long t0 = now_ns();
    for (unsigned i = 0; i < passes; i++) all_sets(0);
    return now_ns() - t0;
}

static void trace_mode(unsigned secs) {
    enum { MAXK = 4000, MAXS = 600 };
    static unsigned long long h[MAXK], m[MAXK], l[MAXK];
    static double hs[MAXS], ms[MAXS], ls[MAXS];
    static int odd[MAXS];
    unsigned k = 0, n = 0;
    all_sets(0);
    unsigned long long hits20 = hits_ns(20);
    all_sets(WAY);
    unsigned reps = (unsigned)(20 * probe_ns() / hits20);   /* passes of hits as long as one of misses */
    unsigned long long end = now_ns() + secs * 1000000000ull, was = (unsigned long long)wall();
    printf("trace: %d loads that miss, the median of each second in us (/ even)\n ", SETS);
    while (now_ns() < end) {
        double w = wall();
        unsigned long long s = (unsigned long long)w;
        if (s != was) {
            if (k > 30 && n < MAXS) {
                odd[n] = was % 2;
                hs[n] = median(h, k);
                ms[n] = median(m, k);
                ls[n] = median(l, k);
                printf("%s%.1f", odd[n] ? " " : " /", ms[n] / 1e3);
                n++;
            }
            was = s;
            k = 0;
        }
        all_sets(0);
        unsigned long long hit = probe_ns(), lng = hits_ns(reps);
        all_sets(WAY);
        unsigned long long miss = probe_ns();
        if (w - s < 0.1 || w - s > 0.9 || k >= MAXK) continue;   /* (not at the edge of a second) */
        h[k] = hit;
        l[k] = lng;
        m[k++] = miss;
    }
    printf("\n");
    odd_even("misses", ms, odd, n);
    odd_even("hits", hs, odd, n);
    odd_even("long hits", ls, odd, n);
}

/* ---- writes: host calls that keep the ARM side busy */
static void writes_mode(unsigned secs, unsigned kib) {
    unsigned long long end = now_ns() + secs * 1000000000ull, n = 0;
    size_t len = (size_t)(kib ? kib : 64) * 1024;
    /* a write larger than the buffer is one host call: a call that takes long */
    char *b = len > 65536 ? calloc(1, len) : buf;
    if (!b) return;
    while (now_ns() < end) {
        fwrite(b, 1, len, stdout);
        fflush(stdout);
        n++;
    }
    fprintf(stderr, "writes: %llu of %zu KiB in %u s\n", n, len / 1024, secs);
}

int main(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "timer";
    unsigned a = argc > 2 ? (unsigned)atoi(argv[2]) : 0, b = argc > 3 ? (unsigned)atoi(argv[3]) : 0;
    double h, m;
    buf = aligned_alloc(WAY, 2 * WAY);
    memset(buf, 1, 2 * WAY);
    if (!strcmp(mode, "timer")) timer_mode(a ? a : 20000);
    else if (!strcmp(mode, "clock")) clock_mode(a ? a : 200, &h, &m);
    else if (!strcmp(mode, "spy")) spy_mode(a ? a : 200, b ? b : 1000);
    else if (!strcmp(mode, "victim")) victim_mode(argc > 2 ? a : SETS, b ? b : 10);
    else if (!strcmp(mode, "phases")) phases_mode(a ? a : 20);
    else if (!strcmp(mode, "trace")) trace_mode(a ? a : 20);
    else if (!strcmp(mode, "duty")) duty_mode(a, b, argc > 4 ? (unsigned)atoi(argv[4]) : 10);
    else if (!strcmp(mode, "turns")) turns_mode(a ? a : 20, b ? b : 3000);
    else if (!strcmp(mode, "writes")) writes_mode(a ? a : 10, b);
    else if (!strcmp(mode, "rate")) rate_mode(a ? a : 10);
    else if (!strcmp(mode, "alt")) alt_mode(a ? a : 1000, b ? b : 20);
    else {
        fprintf(stderr, "usage: cacheprobe timer|clock|spy|victim|duty|turns|writes|rate|alt|phases|trace ...\n");
        return 2;
    }
    return 0;
}
