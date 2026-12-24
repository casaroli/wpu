/* How fast can the A53 reach a program's memory, and is what it reads right?
 * (docs/r4.md §6)
 *
 * Takes a buffer as the daemon does: of the kernel's CMA heap, whose own mapping is
 * cached, imported into zocl, whose mapping is uncached. Times ways to copy, then checks
 * both directions between the two mappings, and that nothing passes to the pages' next
 * owner. The WPU is not used, so the daemon may be
 * running. About 20 seconds.
 *
 *   gcc -O2 -o readpath readpath.c && sudo ./readpath
 */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

struct create { uint64_t size; uint32_t handle, flags; };
struct mapbo { uint32_t handle, pad; uint64_t offset; };
struct info { uint32_t handle, flags; uint64_t size, paddr; };
struct gemclose { uint32_t handle, pad; };
struct prime { uint32_t handle, flags; int32_t fd; };
struct halloc { uint64_t len; uint32_t fd, fd_flags; uint64_t heap_flags; };
#define ZCREATE _IOWR('d', 0x40, struct create)
#define ZMAP    _IOWR('d', 0x43, struct mapbo)
#define ZINFO   _IOWR('d', 0x45, struct info)
#define GCLOSE  _IOW('d', 0x09, struct gemclose)
#define FD2H    _IOWR('d', 0x2e, struct prime)
#define HALLOC  _IOWR('H', 0, struct halloc)
#define ZCMA    (1u << 28)

#define LEN (1 << 20)

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e9 + t.tv_nsec;
}

static void inval(const uint8_t *p, size_t n) {
    uintptr_t a = (uintptr_t)p & ~63ul, e = (uintptr_t)p + n;
    for (; a < e; a += 64) asm volatile("dc civac, %0" :: "r"(a) : "memory");
    asm volatile("dsb sy" ::: "memory");
}

static void rd8(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 8) {
        uint64_t w = *(const volatile uint64_t *)(s + i);
        memcpy(d + i, &w, 8);
    }
}
static void rd16(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 16)
        asm volatile("ldp x9, x10, [%0]\n stp x9, x10, [%1]" :: "r"(s + i), "r"(d + i) : "x9", "x10", "memory");
}
static void rd32(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 32)
        asm volatile("ldp q0, q1, [%0]\n stp q0, q1, [%1]" :: "r"(s + i), "r"(d + i) : "v0", "v1", "memory");
}
static void rd64(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 64)
        asm volatile("ld1 {v0.16b-v3.16b}, [%0]\n st1 {v0.16b-v3.16b}, [%1]"
                     :: "r"(s + i), "r"(d + i) : "v0", "v1", "v2", "v3", "memory");
}
/* cached: drop the lines, then read */
static void ca(uint8_t *d, const uint8_t *s, size_t n) { inval(s, n); rd32(d, s, n); }
/* cached, a 4 KiB piece at a time (a large range does not push itself out of the cache) */
static void ca4k(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 4096) {
        size_t m = n - i < 4096 ? n - i : 4096;
        inval(s + i, m);
        for (size_t j = 0; j < m; j += 64) {
            asm volatile("prfm pldl1strm, [%0]" :: "r"(s + i + j + 256));
            rd32(d + i + j, s + i + j, m - j < 64 ? m - j : 64);
        }
    }
}
static void inv_only(uint8_t *d, const uint8_t *s, size_t n) { (void)d; inval(s, n); }

static void wr8(uint8_t *d, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i += 8) *(volatile uint64_t *)(d + i) = *(const uint64_t *)(s + i);
}
/* cached: write, then put the lines back */
static void wc8(uint8_t *d, const uint8_t *s, size_t n) { wr8(d, s, n); inval(d, n); }

static double timed(void (*f)(uint8_t *, const uint8_t *, size_t), uint8_t *d, const uint8_t *s, size_t n) {
    double best = 1e18;
    for (int r = 0; r < 15; r++) {
        int reps = 65536 / n ? 65536 / n : 1;
        double t = now();
        for (int q = 0; q < reps; q++) f(d + q * n, s + q * n, n);
        t = (now() - t) / reps;
        if (t < best) best = t;
    }
    return best;
}

int main(void) {
    int drm = open("/dev/dri/renderD128", O_RDWR), heap = open("/dev/dma_heap/reserved", O_RDWR);
    if (drm < 0 || heap < 0) { perror("open"); return 1; }

    /* what a buffer costs: zocl's own, and one of the heap imported into zocl */
    for (size_t n = 1 << 20; n <= 16 << 20; n <<= 2) {
        double z = 1e18, h = 1e18;
        for (int r = 0; r < 5; r++) {
            double t = now();
            struct create c = { n, 0, ZCMA };
            if (ioctl(drm, ZCREATE, &c)) { perror("zocl"); return 1; }
            t = now() - t; if (t < z) z = t;
            struct gemclose g = { c.handle, 0 };
            ioctl(drm, GCLOSE, &g);
            t = now();
            struct halloc a = { n, 0, O_RDWR | O_CLOEXEC, 0 };
            if (ioctl(heap, HALLOC, &a)) { perror("heap"); return 1; }
            struct prime p = { 0, 0, a.fd };
            if (ioctl(drm, FD2H, &p)) { perror("import"); return 1; }
            t = now() - t; if (t < h) h = t;
            close(a.fd);
            g.handle = p.handle;
            ioctl(drm, GCLOSE, &g);
        }
        printf("a buffer of %2zu MiB: zocl %.1f ms, heap and import %.1f ms\n", n >> 20, z / 1e6, h / 1e6);
    }

    struct halloc a = { LEN, 0, O_RDWR | O_CLOEXEC, 0 };
    if (ioctl(heap, HALLOC, &a)) { perror("heap"); return 1; }
    struct prime p = { 0, 0, a.fd };
    if (ioctl(drm, FD2H, &p)) { perror("import"); return 1; }
    struct mapbo m = { p.handle, 0, 0 };
    if (ioctl(drm, ZMAP, &m)) { perror("zocl map"); return 1; }
    uint8_t *wc = mmap(0, LEN, PROT_READ | PROT_WRITE, MAP_SHARED, drm, m.offset);
    uint8_t *cc = mmap(0, LEN, PROT_READ | PROT_WRITE, MAP_SHARED, a.fd, 0);
    if (wc == MAP_FAILED || cc == MAP_FAILED) { perror("mmap"); return 1; }
    uint8_t *d = aligned_alloc(4096, LEN);
    memset(d, 1, LEN);

    struct { const char *name; uint8_t *d, *s; void (*f)(uint8_t *, const uint8_t *, size_t); } w[] = {
        { "read uncached, 8 bytes a load", d, wc, rd8 }, { "read uncached, 16 (ldp x)", d, wc, rd16 },
        { "read uncached, 32 (ldp q)", d, wc, rd32 },    { "read uncached, 64 (ld1 x4)", d, wc, rd64 },
        { "read cached, dropped first", d, cc, ca },     { "read cached, 4 KiB + prefetch", d, cc, ca4k },
        { "(dropping the lines only)", d, cc, inv_only },
        { "write uncached", wc, d, wr8 },                { "write cached, put back", cc, d, wc8 } };
    size_t sz[] = { 64, 256, 1024, 4096, 65536, LEN };
    printf("%-32s", "ns a copy, bytes:");
    for (int k = 0; k < 6; k++) printf("%10zu", sz[k]);
    printf("\n");
    for (unsigned x = 0; x < sizeof w / sizeof *w; x++) {
        printf("%-32s", w[x].name);
        for (int k = 0; k < 6; k++) printf("%10.0f", timed(w[x].f, w[x].d, w[x].s, sz[k]));
        printf("\n");
    }

    /* what the WPU or the daemon wrote (uncached) is what a cached read gives, with the
     * old bytes in the cache first; without dropping the lines it is not */
    unsigned long bad = 0, stale = 0, rounds = 20000;
    for (unsigned long r = 1; r <= rounds; r++) {
        size_t off = (r * 7919 * 64) % (LEN - 4096);
        volatile uint64_t s = 0;
        for (int k = 0; k < 4096; k += 8) s += *(const volatile uint64_t *)(cc + off + k);
        for (int k = 0; k < 4096; k += 8) *(volatile uint64_t *)(wc + off + k) = r * 0x9e3779b97f4a7c15ull + k;
        asm volatile("dsb sy" ::: "memory");
        for (int k = 0; k < 4096; k += 8) stale += *(const volatile uint64_t *)(cc + off + k) != r * 0x9e3779b97f4a7c15ull + k;
        ca(d, cc + off, 4096);
        for (int k = 0; k < 4096; k += 8) bad += *(uint64_t *)(d + k) != r * 0x9e3779b97f4a7c15ull + k;
    }
    printf("reads: %lu rounds of 4 KiB: %lu wrong words, %lu without dropping the lines\n", rounds, bad, stale);

    /* and the other way: a cached write of any place and length arrives, and the bytes
     * beside it stay what the other side wrote last (old copies in the cache first) */
    unsigned long wrong = 0, beside = 0;
    srand(1);
    for (unsigned long r = 1; r <= rounds; r++) {
        size_t off = (rand() % (LEN / 1024 - 1)) * 1024, at = 64 + rand() % 256, n = 1 + rand() % 512;
        volatile uint64_t s = 0;
        for (int k = 0; k < 1024; k += 8) s += *(const volatile uint64_t *)(cc + off + k);
        for (int k = 0; k < 1024; k += 8) *(volatile uint64_t *)(wc + off + k) = 0x0101010101010101ull * (r & 127);
        asm volatile("dsb sy" ::: "memory");
        inval(cc + off + at, 1);
        inval(cc + off + at + n - 1, 1);
        for (size_t k = 0; k < n; k++) *(volatile uint8_t *)(cc + off + at + k) = 128 | ((r + k) & 127);
        inval(cc + off + at, n);
        for (size_t k = 0; k < 1024; k++) {
            uint8_t v = *(const volatile uint8_t *)(wc + off + k);
            if (k >= at && k < at + n) wrong += v != (128 | ((r + k - at) & 127));
            else beside += v != (r & 127);
        }
    }
    printf("writes: %lu rounds: %lu wrong bytes, %lu wrong beside them\n", rounds, wrong, beside);

    /* a process that ends with changed lines still in the cache must not reach the next
     * owner of the pages, whichever way the next one gets them; nor may the next one's
     * cached mapping show the old bytes. Small buffers, so the pages come back at once
     * and the lines are still there */
    unsigned long again = 0, late = 0, seen = 0;
    for (int r = 0; r < 4000; r++) {
        size_t n = 65536;
        struct halloc o = { n, 0, O_RDWR | O_CLOEXEC, 0 };
        if (ioctl(heap, HALLOC, &o)) { perror("heap"); return 1; }
        struct prime q = { 0, 0, o.fd };
        ioctl(drm, FD2H, &q);
        struct info i1 = { q.handle, 0, 0, 0 }, i2 = { 0, 0, 0, 0 };
        ioctl(drm, ZINFO, &i1);
        uint8_t *old = mmap(0, n, PROT_READ | PROT_WRITE, MAP_SHARED, o.fd, 0);
        memset(old, 0xEE, n); /* never put back */
        munmap(old, n);
        struct gemclose g = { q.handle, 0 };
        ioctl(drm, GCLOSE, &g);
        close(o.fd);
        struct prime q2 = { 0, 0, -1 };
        struct create c = { n, 0, ZCMA };
        if (r & 1) {
            struct halloc o2 = { n, 0, O_RDWR | O_CLOEXEC, 0 };
            if (ioctl(heap, HALLOC, &o2)) { perror("heap"); return 1; }
            q2.fd = o2.fd;
            ioctl(drm, FD2H, &q2);
        } else {
            if (ioctl(drm, ZCREATE, &c)) { perror("zocl"); return 1; }
            q2.handle = c.handle;
        }
        i2.handle = q2.handle;
        ioctl(drm, ZINFO, &i2);
        again += i1.paddr == i2.paddr;
        struct mapbo m2 = { q2.handle, 0, 0 };
        ioctl(drm, ZMAP, &m2);
        uint8_t *u = mmap(0, n, PROT_READ | PROT_WRITE, MAP_SHARED, drm, m2.offset);
        if (r & 1) {
            uint8_t *k = mmap(0, n, PROT_READ, MAP_SHARED, q2.fd, 0);
            for (size_t x = 0; x < n; x += 64) seen += *(volatile uint8_t *)(k + x) != 0;
            munmap(k, n);
        }
        for (size_t x = 0; x < n; x += 8) *(volatile uint64_t *)(u + x) = 0x5555555555555555ull;
        asm volatile("dsb sy" ::: "memory");
        for (size_t x = 0; x < LEN; x += 64) d[x]++; /* push the A53's caches out */
        for (size_t x = 0; x < n; x += 64) late += *(volatile uint64_t *)(u + x) != 0x5555555555555555ull;
        munmap(u, n);
        g.handle = q2.handle;
        ioctl(drm, GCLOSE, &g);
        if (r & 1) close(q2.fd);
    }
    printf("the next owner: 4000 rounds, the same pages in %lu: %lu lines overwritten late, %lu old lines seen\n",
           again, late, seen);
    return bad || !stale || wrong || beside || late || seen || !again;
}
