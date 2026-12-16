/* stallmeter: one SCHED_FIFO thread per CPU sleeps 1 ms at a time and reports
 * every wake-up more than LATE ms late. A DDR stall stops the timer interrupts,
 * so a short stall that something released shows up here as one late wake-up
 * on every CPU at once. Build on the board: gcc -O2 -pthread -o stallmeter stallmeter.c
 * Run as root: ./stallmeter [LATE_MS] ; a summary line every 60 s. */
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

static long late_ns = 20000000;
static volatile long worst[64], count[64];

static long now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000000000L + t.tv_nsec;
}

static void *run(void *arg) {
    long cpu = (long)arg;
    cpu_set_t s;
    CPU_ZERO(&s);
    CPU_SET(cpu, &s);
    pthread_setaffinity_np(pthread_self(), sizeof s, &s);
    struct sched_param p = {.sched_priority = 50};
    if (pthread_setschedparam(pthread_self(), SCHED_FIFO, &p))
        fprintf(stderr, "cpu %ld: no SCHED_FIFO\n", cpu);
    struct timespec ms = {0, 1000000};
    for (;;) {
        long t0 = now();
        nanosleep(&ms, NULL);
        long d = now() - t0 - 1000000;
        if (d > worst[cpu]) worst[cpu] = d;
        if (d > late_ns) {
            count[cpu]++;
            struct timespec w;
            clock_gettime(CLOCK_REALTIME, &w);
            printf("%ld.%03ld cpu %ld woke %ld ms late\n", (long)w.tv_sec, w.tv_nsec / 1000000, cpu, d / 1000000);
            fflush(stdout);
        }
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc > 1) late_ns = atol(argv[1]) * 1000000L;
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    pthread_t t;
    for (long c = 0; c < n; c++) pthread_create(&t, NULL, run, (void *)c);
    for (;;) {
        struct timespec m = {60, 0};
        nanosleep(&m, NULL);
        struct timespec w;
        clock_gettime(CLOCK_REALTIME, &w);
        printf("%ld summary:", (long)w.tv_sec);
        for (long c = 0; c < n; c++) {
            printf(" cpu%ld worst %.1f ms late>%ld %ld;", c, worst[c] / 1e6, late_ns / 1000000, count[c]);
            worst[c] = 0;
        }
        printf("\n");
        fflush(stdout);
    }
}
