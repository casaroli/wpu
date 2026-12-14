/* R2 test program: POSIX threads on WASI (wasm32-wasip1-threads).
 * T workers share a work queue under a mutex and a condition variable, add into
 * an atomic counter, and publish per-thread results; the main thread joins them.
 * The output does not depend on scheduling.
 *   pthreads [T [N]]      T = 4 threads, N = 200000 items by default */
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t ready = PTHREAD_COND_INITIALIZER;
static unsigned next_item, n_items, started;
static atomic_ullong sum;
static atomic_uint done_items;

static unsigned long long work(unsigned i) {
    unsigned long long x = i;           /* a little integer work per item */
    for (int k = 0; k < 16; k++) x = x * 6364136223846793005ULL + 1442695040888963407ULL;
    return x >> 40;
}

static void *worker(void *arg) {
    unsigned id = (unsigned)(size_t)arg, mine = 0;
    pthread_mutex_lock(&lock);
    started++;
    pthread_cond_broadcast(&ready);     /* main waits until every worker runs */
    pthread_mutex_unlock(&lock);
    for (;;) {
        pthread_mutex_lock(&lock);
        unsigned i = next_item < n_items ? next_item++ : n_items;
        pthread_mutex_unlock(&lock);
        if (i == n_items) break;
        atomic_fetch_add(&sum, work(i));
        atomic_fetch_add(&done_items, 1);
        mine++;
    }
    (void)id;
    return (void *)(size_t)mine;
}

int main(int argc, char **argv) {
    unsigned t = argc > 1 ? (unsigned)atoi(argv[1]) : 4;
    n_items = argc > 2 ? (unsigned)atoi(argv[2]) : 200000;
    pthread_t th[64];
    if (t < 1 || t > 64) return 2;
    for (unsigned i = 0; i < t; i++)
        if (pthread_create(&th[i], NULL, worker, (void *)(size_t)i)) {
            fprintf(stderr, "pthread_create failed\n");
            return 1;
        }
    pthread_mutex_lock(&lock);
    while (started < t) pthread_cond_wait(&ready, &lock);
    pthread_mutex_unlock(&lock);
    unsigned total = 0;
    for (unsigned i = 0; i < t; i++) {
        void *r;
        pthread_join(th[i], &r);
        total += (unsigned)(size_t)r;
    }
    unsigned long long expect = 0;
    for (unsigned i = 0; i < n_items; i++) expect += work(i);
    printf("%u threads, %u items (%u by the workers): sum %llu, %s\n", t, n_items, total,
           (unsigned long long)sum, sum == expect && total == n_items &&
           done_items == n_items ? "correct" : "WRONG");
    return sum == expect ? 0 : 1;
}
