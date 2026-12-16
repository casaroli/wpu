/* bochurn SECS SIZE_KIB COPY_KIB [direct|wread|wwrite]: allocate a zocl CMA buffer, map it (write-combine),
 * copy COPY_KIB into it, read it back, free it; again for SECS seconds. The buffer
 * work of a WPU program launch, without the WPU (direct). wread: the WPU reads the copy
 * back through its window (PORT_BASE pointed at the buffer); wwrite: the WPU writes it
 * and the A53 reads it back. Run as root with wpu-mgrd stopped (it owns PORT_BASE).
 * Build on the board: gcc -O2 -o bochurn bochurn.c */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
struct create_bo { uint64_t size; uint32_t handle, flags; };
struct map_bo { uint32_t handle, pad; uint64_t offset; };
struct gem_close { uint32_t handle, pad; };
struct info_bo { uint32_t handle, flags; uint64_t size, paddr; };
#define IOWR(nr, sz) ((3UL << 30) | ((unsigned long)(sz) << 16) | ('d' << 8) | (nr))
#define IOW(nr, sz) ((1UL << 30) | ((unsigned long)(sz) << 16) | ('d' << 8) | (nr))
int main(int argc, char **argv) {
    int secs = argc > 1 ? atoi(argv[1]) : 60;
    size_t size = (argc > 2 ? atol(argv[2]) : 4096) * 1024, copy = (argc > 3 ? atol(argv[3]) : 1024) * 1024;
    const char *mode = argc > 4 ? argv[4] : "direct";
    int wread = !strcmp(mode, "wread"), wwrite = !strcmp(mode, "wwrite");
    int mfd = open("/dev/mem", O_RDWR | O_SYNC);
    volatile uint32_t *win = mmap(NULL, 128 << 20, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0xA8000000);
    if (win == MAP_FAILED) { perror("window"); return 1; }
    volatile uint32_t *reg = mmap(NULL, 0x1000, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0xA0000000);
    if (reg == MAP_FAILED) { perror("regs"); return 1; }
    int fd = open("/dev/dri/renderD128", O_RDWR);
    if (fd < 0) { perror("renderD128"); return 1; }
    char *src = malloc(copy), *back = malloc(copy);
    for (size_t i = 0; i < copy; i++) src[i] = (char)(i * 7 + 1);
    time_t end = time(NULL) + secs;
    long n = 0, bad = 0;
    while (time(NULL) < end) {
        struct create_bo c = {size, 0, 1u << 28};
        if (ioctl(fd, IOWR(0x40, sizeof c), &c)) { usleep(100000); continue; }
        struct map_bo m = {c.handle, 0, 0};
        if (ioctl(fd, IOWR(0x43, sizeof m), &m)) { perror("map"); return 1; }
        char *p = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, m.offset);
        if (p == MAP_FAILED) { perror("mmap"); return 1; }
        struct info_bo inf = {c.handle, 0, 0, 0};
        ioctl(fd, IOWR(0x45, sizeof inf), &inf);
        uint64_t off = inf.paddr - 0x6d800000;
        volatile uint32_t *w = win;
        if (wread || wwrite) {
            reg[0x074 / 4] = (uint32_t)off;     /* PORT_BASE: the window shows this buffer */
            reg[0x058 / 4] = 1;                 /* drop the WPU's data cache */
        }
        if (wwrite) {   /* the WPU writes it over HP0, the A53 reads it back directly */
            for (size_t i = 0; i < copy / 4; i++) w[i] = ((uint32_t *)src)[i];
            __asm__ volatile("dsb sy" ::: "memory");
            memcpy(back, p, copy);
        } else {
            memcpy(p, src, copy);
            __asm__ volatile("dsb sy" ::: "memory");
            if (wread)  /* the WPU reads it back over HP0 */
                for (size_t i = 0; i < copy / 4; i++) ((uint32_t *)back)[i] = w[i];
            else
                memcpy(back, p, copy);
        }
        bad += memcmp(back, src, copy) != 0;
        munmap(p, size);
        struct gem_close g = {c.handle, 0};
        ioctl(fd, IOW(0x09, sizeof g), &g);
        n++;
    }
    printf("bochurn %s: %ld buffers of %zu KiB (%zu KiB copied) in %d s, %ld wrong\n", mode, n, size >> 10, copy >> 10, secs, bad);
    return 0;
}
