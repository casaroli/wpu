// The M5 benchmarks on a microcontroller-class RISC-V core (Ibex in Verilator), for
// docs/benchmarks.md (the RISC-V comparison). One firmware per runtime and benchmark, built by
// tools/riscv/compare.py with -DRT_NATIVE, -DRT_WAMR or -DRT_WASM3 and a generated
// header (-include) that gives:
//   CALLS[], NCALLS, REPS     the calls: every one but the last once (setup), the
//                             last REPS times (timed), as in tools/bench/bench_rt.c
//   WASM[]                    the module (RT_WAMR, RT_WASM3)
//   PROG_<NAME> + the source  (RT_NATIVE, like tools/bench/bench_native.c)
// Prints one line: RESULT {json}, with cycle and instruction counts from Ibex's
// mcycle and minstret.
#include <malloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAXARGS 8

static inline uint64_t csr64(int which) {
    uint32_t hi, lo, hi2;
    do {
        if (which) {
            __asm__ volatile("csrr %0, minstreth" : "=r"(hi));
            __asm__ volatile("csrr %0, minstret" : "=r"(lo));
            __asm__ volatile("csrr %0, minstreth" : "=r"(hi2));
        } else {
            __asm__ volatile("csrr %0, mcycleh" : "=r"(hi));
            __asm__ volatile("csrr %0, mcycle" : "=r"(lo));
            __asm__ volatile("csrr %0, mcycleh" : "=r"(hi2));
        }
    } while (hi != hi2);
    return ((uint64_t)hi << 32) | lo;
}
#define cycles() csr64(0)
#define instret() csr64(1)

typedef struct { char name[64]; int nargs; uint32_t args[MAXARGS]; } call_t;

static void parse_call(const char *s, call_t *c) {
    const char *colon = strchr(s, ':');
    size_t n = colon ? (size_t)(colon - s) : strlen(s);
    if (n >= sizeof c->name) n = sizeof c->name - 1;
    memcpy(c->name, s, n);
    c->name[n] = 0;
    c->nargs = 0;
    if (colon) {
        const char *p = colon + 1;
        while (*p && c->nargs < MAXARGS) {
            c->args[c->nargs++] = (uint32_t)strtoul(p, (char **)&p, 0);
            if (*p == ',') p++;
        }
    }
}

static void die(const char *what, const char *msg) {
    printf("ERROR %s: %s\n", what, msg);
    exit(1);
}

#ifdef RT_NATIVE
#define RT_NAME "native"
static uint64_t call(const call_t *c) {
    const uint32_t *a = c->args;
    volatile uint64_t r = 0;
#ifdef PROG_FIB
    if (!strcmp(c->name, "fib_rec")) r = fib_rec(a[0]);
    else if (!strcmp(c->name, "fib_iter")) r = fib_iter(a[0]);
#endif
#ifdef PROG_CRC32
    if (!strcmp(c->name, "init")) init();
    else if (!strcmp(c->name, "fill")) fill(a[0], a[1]);
    else if (!strcmp(c->name, "crc32")) r = crc32(a[0]);
#endif
#ifdef PROG_SHA256
    if (!strcmp(c->name, "fill")) fill(a[0]);
    else if (!strcmp(c->name, "sha256")) r = sha256(a[0]);
#endif
#ifdef PROG_SORT
    if (!strcmp(c->name, "run")) r = run(a[0], a[1]);
#endif
    return r;
}
#endif

#ifdef RT_WAMR
#include "wasm_export.h"
#define RT_NAME RT_WAMR_NAME
static wasm_exec_env_t env;
static wasm_module_inst_t inst;
static char wamr_heap[WAMR_HEAP];

static uint64_t call(const call_t *c) {
    wasm_function_inst_t f = wasm_runtime_lookup_function(inst, c->name);
    if (!f) die(c->name, "no such export");
    wasm_val_t args[MAXARGS], res[1];
    for (int i = 0; i < c->nargs; i++) { args[i].kind = WASM_I32; args[i].of.i32 = (int32_t)c->args[i]; }
    uint32_t nres = wasm_func_get_result_count(f, inst);
    if (nres > 1) die(c->name, "more than one result");
    if (!wasm_runtime_call_wasm_a(env, f, nres, res, c->nargs, args))
        die(c->name, wasm_runtime_get_exception(inst));
    if (nres == 0) return 0;
    return res[0].kind == WASM_I64 ? (uint64_t)res[0].of.i64 : (uint32_t)res[0].of.i32;
}

// WAMR's pool (module, instance, exec env and its Wasm stack) plus malloc: the
// platform's os_mmap, where WAMR puts linear memory
static uint32_t heap_used(void) {
    mem_alloc_info_t m;
    if (!wasm_runtime_get_mem_alloc_info(&m)) return 0;
    return m.total_size - m.total_free_size + (uint32_t)mallinfo().uordblks;
}
#endif

#ifdef RT_WASM3
#include "wasm3.h"
#define RT_NAME "wasm3"
static IM3Runtime runtime;

static uint64_t call(const call_t *c) {
    IM3Function f;
    M3Result r = m3_FindFunction(&f, runtime, c->name);
    if (r) die(c->name, r);
    const void *argp[MAXARGS];
    for (int i = 0; i < c->nargs; i++) argp[i] = &c->args[i];
    r = m3_Call(f, c->nargs, argp);
    if (r) die(c->name, r);
    if (m3_GetRetCount(f) == 0) return 0;
    uint64_t v = 0;
    const void *resp[1] = {&v};
    r = m3_GetResults(f, 1, resp);
    if (r) die(c->name, r);
    return m3_GetRetType(f, 0) == c_m3Type_i64 ? v : (uint32_t)v;
}

static uint32_t heap_used(void) { return (uint32_t)mallinfo().uordblks; }
#endif

#ifdef RT_NATIVE
static uint32_t heap_used(void) { return 0; }
#endif

static void unused(void) { (void)heap_used; (void)die; }

int main(void) {
    (void)unused;
    call_t calls[NCALLS];
    for (int i = 0; i < NCALLS; i++) parse_call(CALLS[i], &calls[i]);
    uint64_t t0, t_load, t_inst, t_setup;
    uint32_t heap_load = 0, heap_inst = 0;

    t0 = cycles();
#ifdef RT_WAMR
    RuntimeInitArgs init;
    memset(&init, 0, sizeof init);
    init.mem_alloc_type = Alloc_With_Pool;
    init.mem_alloc_option.pool.heap_buf = wamr_heap;
    init.mem_alloc_option.pool.heap_size = sizeof wamr_heap;
    if (!wasm_runtime_full_init(&init)) die("wamr", "init failed");
    char err[128];
    uint32_t heap0 = heap_used();
    t0 = cycles();
    wasm_module_t mod = wasm_runtime_load(WASM, sizeof WASM, err, sizeof err);
    if (!mod) die("load", err);
    t_load = cycles();
    heap_load = heap_used() - heap0;
    inst = wasm_runtime_instantiate(mod, WASM_STACK, 0, err, sizeof err);
    if (!inst) die("instantiate", err);
    env = wasm_runtime_create_exec_env(inst, WASM_STACK);
    if (!env) die("exec env", "failed");
    t_inst = cycles();
    heap_inst = heap_used() - heap0;
#elif defined(RT_WASM3)
    uint32_t heap0 = heap_used();
    t0 = cycles();
    IM3Environment e = m3_NewEnvironment();
    runtime = m3_NewRuntime(e, WASM_STACK, NULL);
    IM3Module mod;
    M3Result r = m3_ParseModule(e, &mod, WASM, sizeof WASM);
    if (r) die("parse", r);
    r = m3_LoadModule(runtime, mod);
    if (r) die("load", r);
    r = m3_CompileModule(mod);
    if (r) die("compile", r);
    t_load = cycles();
    t_inst = t_load;
    heap_load = heap_inst = heap_used() - heap0;
#else
    t_load = t_inst = t0;
#endif

    for (int i = 0; i < NCALLS - 1; i++) call(&calls[i]);
    t_setup = cycles();
    uint64_t cyc[REPS], ins[REPS], result = 0;
    for (int k = 0; k < REPS; k++) {
        uint64_t c0 = cycles(), i0 = instret();
        result = call(&calls[NCALLS - 1]);
        uint64_t i1 = instret(), c1 = cycles();
        cyc[k] = c1 - c0;
        ins[k] = i1 - i0;
    }
    printf("RESULT {\"runtime\": \"%s\", \"result\": %llu, \"load_cycles\": %llu, "
           "\"inst_cycles\": %llu, \"setup_cycles\": %llu, \"heap_load\": %lu, "
           "\"heap_inst\": %lu, \"cycles\": [",
           RT_NAME, (unsigned long long)result, (unsigned long long)(t_load - t0),
           (unsigned long long)(t_inst - t_load), (unsigned long long)(t_setup - t_inst),
           (unsigned long)heap_load, (unsigned long)heap_inst);
    for (int k = 0; k < REPS; k++) printf("%s%llu", k ? ", " : "", (unsigned long long)cyc[k]);
    printf("], \"instret\": [");
    for (int k = 0; k < REPS; k++) printf("%s%llu", k ? ", " : "", (unsigned long long)ins[k]);
    printf("]}\n");
    return 0;
}
