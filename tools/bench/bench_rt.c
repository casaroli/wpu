// Benchmark driver for software Wasm runtimes on the board's A53 (M5, D-053).
// Built twice from this file: -DRT_WAMR (WAMR interpreter, classic or fast build)
// or -DRT_WASM3. Same protocol as bench_native.c and tools/bench/wpu_bench.py:
//
//   bench_<rt> <module.wasm> <reps> <call> [<call> ...]
//   call = name[:arg,arg,...]     (all arguments i32)
//
// Every call but the last runs once (setup); the last runs <reps> times.
// Prints one JSON object: load (parse + validate + compile), instantiate, setup and
// per-repetition times in microseconds, and the last call's result.
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef RT_WAMR
#include "wasm_export.h"
#define RT_NAME "wamr"
#endif
#ifdef RT_WASM3
#include "wasm3.h"
#define RT_NAME "wasm3"
#endif

#define MAXARGS 8

static double now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static uint8_t *read_file(const char *path, uint32_t *size) {
    FILE *f = fopen(path, "rb");
    if (!f) { fprintf(stderr, "%s: %s\n", path, strerror(errno)); exit(2); }
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *buf = malloc(n);
    if (fread(buf, 1, n, f) != (size_t)n) { fprintf(stderr, "short read\n"); exit(2); }
    fclose(f);
    *size = (uint32_t)n;
    return buf;
}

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
    fprintf(stderr, "%s: %s\n", what, msg);
    exit(1);
}

#ifdef RT_WAMR
static wasm_exec_env_t env;
static wasm_module_inst_t inst;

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
#endif

#ifdef RT_WASM3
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
#endif

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: %s module.wasm reps call [call ...]\n", argv[0]);
        return 2;
    }
    uint32_t size;
    uint8_t *wasm = read_file(argv[1], &size);
    int reps = atoi(argv[2]);
    int ncalls = argc - 3;
    call_t *calls = calloc(ncalls, sizeof *calls);
    for (int i = 0; i < ncalls; i++) parse_call(argv[3 + i], &calls[i]);
    char err[256];
    double t0, t_load, t_inst, t_setup;

#ifdef RT_WAMR
    RuntimeInitArgs init;
    memset(&init, 0, sizeof init);
    init.mem_alloc_type = Alloc_With_System_Allocator;
    if (!wasm_runtime_full_init(&init)) die("wamr", "init failed");
    t0 = now_us();
    wasm_module_t mod = wasm_runtime_load(wasm, size, err, sizeof err);
    if (!mod) die("load", err);
    t_load = now_us();
    inst = wasm_runtime_instantiate(mod, 64 * 1024, 0, err, sizeof err);
    if (!inst) die("instantiate", err);
    env = wasm_runtime_create_exec_env(inst, 64 * 1024);
    if (!env) die("exec env", "failed");
    t_inst = now_us();
#endif
#ifdef RT_WASM3
    IM3Environment e = m3_NewEnvironment();
    runtime = m3_NewRuntime(e, 64 * 1024, NULL);
    IM3Module mod;
    t0 = now_us();
    M3Result r = m3_ParseModule(e, &mod, wasm, size);
    if (r) die("parse", r);
    r = m3_LoadModule(runtime, mod);
    if (r) die("load", r);
    r = m3_CompileModule(mod);     // compile every function now, not lazily at first call
    if (r) die("compile", r);
    t_load = now_us();
    t_inst = t_load;                // instantiation is part of LoadModule
    (void)err;
#endif

    for (int i = 0; i < ncalls - 1; i++) call(&calls[i]);
    t_setup = now_us();
    double *rep = calloc(reps, sizeof *rep);
    uint64_t result = 0;
    for (int k = 0; k < reps; k++) {
        double a = now_us();
        result = call(&calls[ncalls - 1]);
        rep[k] = now_us() - a;
    }
    printf("{\"runtime\": \"%s\", \"load_us\": %.1f, \"inst_us\": %.1f, \"setup_us\": %.1f, "
           "\"result\": %llu, \"call_us\": [", RT_NAME, t_load - t0, t_inst - t_load,
           t_setup - t_inst, (unsigned long long)result);
    for (int k = 0; k < reps; k++) printf("%s%.1f", k ? ", " : "", rep[k]);
    printf("]}\n");
    return 0;
}
