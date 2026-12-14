// WAMR platform: bare metal, one thread, newlib (tools/riscv). Memory comes from
// malloc (newlib, over _sbrk) when WAMR uses the system allocator; the benchmarks
// give WAMR a pool. Locks are no-ops: there is one thread and no interrupts.
#include "platform_api_vmcore.h"
#include "platform_api_extension.h"

#include <malloc.h>

extern char _stack_bottom[];

int bh_platform_init(void) { return 0; }
void bh_platform_destroy(void) {}

void *os_malloc(unsigned size) { return malloc(size); }
void *os_realloc(void *ptr, unsigned size) { return realloc(ptr, size); }
void os_free(void *ptr) { free(ptr); }

int os_dumps_proc_mem_info(char *out, unsigned int size) { (void)out; (void)size; return -1; }

// Ibex runs the simulation at a nominal 100 MHz; only used for WAMR's own timing.
static uint64_t read_cycles(void)
{
    uint32_t hi, lo, hi2;
    do {
        __asm__ volatile("csrr %0, mcycleh" : "=r"(hi));
        __asm__ volatile("csrr %0, mcycle" : "=r"(lo));
        __asm__ volatile("csrr %0, mcycleh" : "=r"(hi2));
    } while (hi != hi2);
    return ((uint64_t)hi << 32) | lo;
}
uint64 os_time_get_boot_us(void) { return read_cycles() / 100; }
uint64 os_time_thread_cputime_us(void) { return read_cycles() / 100; }

korp_tid os_self_thread(void) { return 1; }
uint8 *os_thread_get_stack_boundary(void) { return (uint8 *)_stack_bottom; }
void os_thread_jit_write_protect_np(bool enabled) { (void)enabled; }

int os_mutex_init(korp_mutex *m) { *m = 0; return BHT_OK; }
int os_recursive_mutex_init(korp_mutex *m) { *m = 0; return BHT_OK; }
int os_mutex_destroy(korp_mutex *m) { (void)m; return BHT_OK; }
int os_mutex_lock(korp_mutex *m) { (void)m; return BHT_OK; }
int os_mutex_unlock(korp_mutex *m) { (void)m; return BHT_OK; }

int os_cond_init(korp_cond *c) { *c = 0; return BHT_OK; }
int os_cond_destroy(korp_cond *c) { (void)c; return BHT_OK; }
int os_cond_wait(korp_cond *c, korp_mutex *m) { (void)c; (void)m; return BHT_OK; }
int os_cond_reltimedwait(korp_cond *c, korp_mutex *m, uint64 us) { (void)c; (void)m; (void)us; return BHT_OK; }
int os_cond_signal(korp_cond *c) { (void)c; return BHT_OK; }
int os_cond_broadcast(korp_cond *c) { (void)c; return BHT_OK; }

void *os_mmap(void *hint, size_t size, int prot, int flags, os_file_handle file)
{
    (void)hint; (void)prot; (void)flags; (void)file;
    void *p = memalign(8, size);
    if (p) memset(p, 0, size);
    return p;
}
void *os_mremap(void *old_addr, size_t old_size, size_t new_size)
{
    return os_mremap_slow(old_addr, old_size, new_size);
}
void os_munmap(void *addr, size_t size) { (void)size; free(addr); }
int os_mprotect(void *addr, size_t size, int prot) { (void)addr; (void)size; (void)prot; return 0; }

void os_dcache_flush(void) {}
void os_icache_flush(void *start, size_t len) { (void)start; (void)len; }

os_raw_file_handle os_invalid_raw_handle(void) { return -1; }
