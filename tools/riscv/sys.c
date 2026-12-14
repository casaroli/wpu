// newlib system calls for the Ibex simple_system: output through SIM_CTRL (the
// simulator writes it to ibex_simple_system.log), a heap between the end of bss and
// the stack, exit stops the simulation.
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <sys/stat.h>

#define SIM_CTRL_OUT  (*(volatile uint32_t *)0x20000)
#define SIM_CTRL_CTRL (*(volatile uint32_t *)0x20008)

extern char _heap_start[], _heap_end[];
static char *heap_top = _heap_start;

void *_sbrk(ptrdiff_t n) {
    if (heap_top + n > _heap_end) { errno = ENOMEM; return (void *)-1; }
    char *p = heap_top;
    heap_top += n;
    return p;
}

int _write(int fd, const char *buf, int n) {
    (void)fd;
    for (int i = 0; i < n; i++) SIM_CTRL_OUT = (unsigned char)buf[i];
    return n;
}

int _read(int fd, char *buf, int n) { (void)fd; (void)buf; (void)n; return 0; }
int _close(int fd) { (void)fd; return -1; }
int _fstat(int fd, struct stat *st) { (void)fd; st->st_mode = S_IFCHR; return 0; }
int _isatty(int fd) { (void)fd; return 1; }
int _lseek(int fd, int off, int whence) { (void)fd; (void)off; (void)whence; return 0; }
int _kill(int pid, int sig) { (void)pid; (void)sig; errno = EINVAL; return -1; }
int _getpid(void) { return 1; }
int _open(const char *p, int f, int m) { (void)p; (void)f; (void)m; errno = ENOENT; return -1; }
int _gettimeofday(void *tv, void *tz) { (void)tv; (void)tz; return -1; }
int _unlink(const char *p) { (void)p; return -1; }
int _link(const char *a, const char *b) { (void)a; (void)b; return -1; }

void _exit(int code) {
    fflush(stdout);
    (void)code;
    SIM_CTRL_CTRL = 1;
    for (;;) __asm__ volatile("wfi");
}

void trap_report(uint32_t mcause, uint32_t mepc, uint32_t mtval) {
    printf("TRAP mcause=%lu mepc=0x%08lx mtval=0x%08lx\n", (unsigned long)mcause,
           (unsigned long)mepc, (unsigned long)mtval);
    fflush(stdout);
}
