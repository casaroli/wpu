// Native baseline: the demo program compiled for the A53 (gcc -O2), same protocol
// as bench_rt.c. Build one binary per program: -DPROG_<NAME> -include <prog>.c
//   bench_native_<prog> <reps> <call> [<call> ...]
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static double now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static uint64_t call(const char *s) {
    char name[64];
    uint32_t a[4] = {0};
    const char *colon = strchr(s, ':');
    size_t n = colon ? (size_t)(colon - s) : strlen(s);
    memcpy(name, s, n);
    name[n] = 0;
    if (colon) {
        char *p = (char *)colon + 1;
        for (int i = 0; i < 4 && *p; i++) { a[i] = (uint32_t)strtoul(p, &p, 0); if (*p == ',') p++; }
    }
    // the result goes through a volatile so the call cannot be optimized away
    volatile uint64_t r = 0;
#ifdef PROG_FIB
    if (!strcmp(name, "fib_rec")) r = fib_rec(a[0]);
    else if (!strcmp(name, "fib_iter")) r = fib_iter(a[0]);
#endif
#ifdef PROG_CRC32
    if (!strcmp(name, "init")) init();
    else if (!strcmp(name, "fill")) fill(a[0], a[1]);
    else if (!strcmp(name, "crc32")) r = crc32(a[0]);
#endif
#ifdef PROG_SHA256
    if (!strcmp(name, "fill")) fill(a[0]);
    else if (!strcmp(name, "sha256")) r = sha256(a[0]);
#endif
#ifdef PROG_SORT
    if (!strcmp(name, "run")) r = run(a[0], a[1]);
#endif
    return r;
}

int main(int argc, char **argv) {
    int reps = atoi(argv[1]);
    for (int i = 2; i < argc - 1; i++) call(argv[i]);
    double t0 = now_us();
    printf("{\"runtime\": \"native\", \"load_us\": 0, \"inst_us\": 0, \"setup_us\": %.1f, ", 0.0);
    uint64_t result = 0;
    double *rep = calloc(reps, sizeof *rep);
    for (int k = 0; k < reps; k++) {
        double a = now_us();
        result = call(argv[argc - 1]);
        rep[k] = now_us() - a;
    }
    (void)t0;
    printf("\"result\": %llu, \"call_us\": [", (unsigned long long)result);
    for (int k = 0; k < reps; k++) printf("%s%.1f", k ? ", " : "", rep[k]);
    printf("]}\n");
    return 0;
}
