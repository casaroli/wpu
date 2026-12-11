// Quicksort and insertion sort on 32-bit signed integers; checksum of the result.
#include <stdint.h>

static int32_t a[2048];

static void swap(int32_t *x, int32_t *y) { int32_t t = *x; *x = *y; *y = t; }

static void quicksort(int32_t *v, int lo, int hi) {
    while (lo < hi) {
        if (hi - lo < 12) {
            for (int i = lo + 1; i <= hi; i++)
                for (int j = i; j > lo && v[j - 1] > v[j]; j--) swap(&v[j - 1], &v[j]);
            return;
        }
        int32_t p = v[lo + (hi - lo) / 2];
        int i = lo, j = hi;
        while (i <= j) {
            while (v[i] < p) i++;
            while (v[j] > p) j--;
            if (i <= j) { swap(&v[i], &v[j]); i++; j--; }
        }
        if (j - lo < hi - i) { quicksort(v, lo, j); lo = i; }
        else { quicksort(v, i, hi); hi = j; }
    }
}

__attribute__((export_name("run"))) uint32_t run(uint32_t seed, uint32_t n) {
    if (n > 2048) n = 2048;
    for (uint32_t i = 0; i < n; i++) {
        seed = seed * 1664525u + 1013904223u;
        a[i] = (int32_t)seed;
    }
    quicksort(a, 0, (int)n - 1);
    uint32_t sum = 0, sorted = 1;
    for (uint32_t i = 0; i < n; i++) {
        sum = sum * 31 + (uint32_t)a[i];
        if (i && a[i - 1] > a[i]) sorted = 0;
    }
    return sorted ? sum : 0;
}
