/* R2 measurements (docs/r2.md §8): threads that contend a lock, threads that hardly
 * synchronize, and the cost of handing a token from one thread to the next.
 *
 *   lockbench heavy    [T [N]]   T workers take N items one at a time under a mutex
 *   lockbench light    [T [N]]   T workers take N items in blocks of 1024, one atomic
 *                                add a block
 *   lockbench pingpong [T [N]]   T threads in a ring pass a token N times round it with
 *                                memory.atomic.wait32 and memory.atomic.notify
 *
 * T = 4, N = 200000 by default (pingpong: T = 2, N = 100000 rounds). heavy and light
 * do the same work per item as pthreads.c. stdout does not depend on scheduling;
 * stderr gives the time of the measured part and, for pingpong, the waits and
 * notifies the threads made themselves (their results), so the share that went to
 * software can be set against the daemon's counts. */
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAXT 64
#define BLOCK 1024

static unsigned long long work(unsigned i) {
    unsigned long long x = i;           /* as pthreads.c: a little integer work */
    for (int k = 0; k < 16; k++) x = x * 6364136223846793005ULL + 1442695040888963407ULL;
    return x >> 40;
}

static unsigned n_items, n_threads;
static atomic_ullong sum;

/* heavy: a mutex per item */
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static unsigned next_item;

static void *heavy(void *arg) {
    (void)arg;
    unsigned long long mine = 0;
    for (;;) {
        pthread_mutex_lock(&lock);
        unsigned i = next_item < n_items ? next_item++ : n_items;
        pthread_mutex_unlock(&lock);
        if (i == n_items) break;
        mine += work(i);
    }
    atomic_fetch_add(&sum, mine);
    return 0;
}

/* light: an atomic add a block */
static atomic_uint next_block;

static void *light(void *arg) {
    (void)arg;
    unsigned long long mine = 0;
    for (;;) {
        unsigned b = atomic_fetch_add(&next_block, BLOCK);
        if (b >= n_items) break;
        unsigned e = b + BLOCK < n_items ? b + BLOCK : n_items;
        for (unsigned i = b; i < e; i++) mine += work(i);
    }
    atomic_fetch_add(&sum, mine);
    return 0;
}

/* pingpong: thread i waits until flag[i] is set, clears it, sets the next thread's
 * flag and notifies it. The holder of the last hop sets stop; each thread then
 * passes the token on once more and leaves. */
static _Alignas(64) int flag[MAXT][16];         /* one word a thread, 64 bytes apart */
static atomic_uint hops, stop;
static atomic_uint w_ok, w_ne, w_to, n_notify, n_woken;

static void *pingpong(void *arg) {
    unsigned id = (unsigned)(size_t)arg, next = (id + 1) % n_threads;
    unsigned ok = 0, ne = 0, to = 0, nt = 0, wk = 0;
    for (;;) {
        while (!__atomic_load_n(&flag[id][0], __ATOMIC_SEQ_CST)) {
            switch (__builtin_wasm_memory_atomic_wait32(&flag[id][0], 0, -1)) {
            case 0: ok++; break;
            case 1: ne++; break;
            default: to++; break;
            }
        }
        __atomic_store_n(&flag[id][0], 0, __ATOMIC_SEQ_CST);
        int done = atomic_load(&stop) != 0;
        if (!done && atomic_fetch_add(&hops, 1) + 1 >= n_items * n_threads) {
            atomic_store(&stop, 1);
            done = 1;
        }
        __atomic_store_n(&flag[next][0], 1, __ATOMIC_SEQ_CST);
        wk += __builtin_wasm_memory_atomic_notify(&flag[next][0], 1);
        nt++;
        if (done) break;
    }
    atomic_fetch_add(&w_ok, ok);
    atomic_fetch_add(&w_ne, ne);
    atomic_fetch_add(&w_to, to);
    atomic_fetch_add(&n_notify, nt);
    atomic_fetch_add(&n_woken, wk);
    return 0;
}

static double now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

int main(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "";
    int pp = !strcmp(mode, "pingpong");
    void *(*fn)(void *) = !strcmp(mode, "heavy") ? heavy : !strcmp(mode, "light") ? light
                          : pp ? pingpong : 0;
    if (!fn) {
        fprintf(stderr, "usage: lockbench heavy|light|pingpong [T [N]]\n");
        return 2;
    }
    n_threads = argc > 2 ? (unsigned)atoi(argv[2]) : pp ? 2 : 4;
    n_items = argc > 3 ? (unsigned)atoi(argv[3]) : pp ? 100000 : 200000;
    if (n_threads < (pp ? 2u : 1u) || n_threads > MAXT || n_items < 1) return 2;
    pthread_t th[MAXT];
    double t0 = now();
    for (unsigned i = 0; i < n_threads; i++)
        if (pthread_create(&th[i], NULL, fn, (void *)(size_t)i)) {
            fprintf(stderr, "pthread_create failed\n");
            return 1;
        }
    if (pp) {                                   /* the first token to thread 0 */
        __atomic_store_n(&flag[0][0], 1, __ATOMIC_SEQ_CST);
        __builtin_wasm_memory_atomic_notify(&flag[0][0], 1);
    }
    for (unsigned i = 0; i < n_threads; i++) pthread_join(th[i], NULL);
    double dt = now() - t0;
    if (pp) {
        unsigned h = atomic_load(&hops), waits = w_ok + w_ne + w_to;
        int good = h == n_items * n_threads && w_to == 0;
        printf("pingpong %u threads, %u rounds: %u hops, %s\n", n_threads, n_items, h,
               good ? "correct" : "WRONG");
        fprintf(stderr, "lockbench: %.3f s, %.0f ns a hop; %u waits (%u woken, %u not-equal,"
                " %u timed out), %u notifies (%u woke a thread)\n", dt, dt * 1e9 / h, waits,
                (unsigned)w_ok, (unsigned)w_ne, (unsigned)w_to, (unsigned)n_notify,
                (unsigned)n_woken);
        return good ? 0 : 1;
    }
    unsigned long long expect = 0;
    for (unsigned i = 0; i < n_items; i++) expect += work(i);
    printf("%s %u threads, %u items: sum %llu, %s\n", mode, n_threads, n_items,
           (unsigned long long)sum, sum == expect ? "correct" : "WRONG");
    fprintf(stderr, "lockbench: %.3f s\n", dt);
    return sum == expect ? 0 : 1;
}
