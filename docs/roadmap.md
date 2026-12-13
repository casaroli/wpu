# WPU roadmap after M5 step 3 (2026-12-12)

This document gives the order of the remaining work, cut into releases that each end
in something usable (D-055 agreed, D-061 proposed). It records the few design seams
we fix up front so that later releases add to the design rather than redo it. It
also plans WASI, the component model and threads (D-056 to D-060, proposed). For
everything after step 3, this replaces the order in D-053.

## 1. Where we are

M0 to M4 are done. M5 steps 1 to 3 made the core fast:

- **1.06–1.23 cycles per Wasm instruction** at -O2 on the board (M4: ~10.8).
- At 100 MHz, the WPU is **1.1–1.5× faster than WAMR classic** on the A53 at 1.2 GHz.
  It is within 1.2–2.5× of Wasm3 and WAMR fast, and 11–12× behind Wasmtime
  (`benchmarks.md`).
- Timing is met at 100 MHz with 0.48 ns spare. The design uses 20.3 k LUTs and
  188 of 216 BRAM36.

Cycles per instruction no longer limit the WPU. What limits it now:

- **memory:** linear memory lives in BRAM, 512 KiB shared by all contexts;
- **features:** what real toolchains emit, and what programs need from a host;
- **clock and core count.**

## 2. Releases (D-055, D-061)

The big order (D-055, agreed) is DDR, then the core features, then cores in parallel,
then the clock, which comes last. Each step is cut into releases. Every release ends
with something a user can run, and is tested, proven and measured on the board like
the milestones so far.

| Release | Contents | Usable when | Milestone |
|---|---|---|---|
| **R1** | Linear memory in DDR (§4); profile v1, floats emulated at first (§5.1); WASI preview 1 (§5.2); native manager (§5.3) | **Unmodified C (wasi-sdk) and Rust `wasm32-wasip1` programs run, isolated, many tenants at once** | M5 step 4 + M6 |
| **R2** | Threads on one core: shared memory, atomics, wait/notify, wasi-threads (§5.4) | Threaded programs (`-pthread`) run, still deterministic and replayable | M6 |
| **R3** | Component model + WASI 0.2/0.3; calls between components in software, measured (§5.5) | Components run, each core module in its own hardware context | M6 |
| **R4** | Cores in parallel, hardware calls between components, atomics across cores, designed together (§6) | Real parallelism: tenants, threads and components on several cores | M7 |
| **R5** | Clock speed: a deeper pipeline, 250–300 MHz (§7) | One instance runs 2.5–3× faster | M8 |
| later | Port to board #2 | Same tests pass on the new board | M9 |

**Not tied to a release:**

- **Compact encodings** and the expander (D-006) come when code size matters.
- The **GDB remote stub** (D-021) comes when debugging real programs needs it,
  probably during R1.

**Why the clock comes last:** the reachable clock depends on the final logic and its
placement. Closing timing once, on the finished design, is cheaper than closing it
again after every feature.

**Rule until R5:**

- Keep each new feature's logic shallow between registers, so it is never the
  critical path at 100 MHz.
- Run Vivado at every step and record WNS.

**Cores and single-instance speed:** one Wasm instance (or one thread) runs on one
core. More cores raise throughput, not the speed of one instance. One instance gets
faster only through cycles per instruction (done) and the clock (R5).

## 3. Seams fixed up front (D-061)

Most of the plan adds to what exists. Three things would force a redesign if we
chose them wrong. We decide them now and build only the minimum in R1.

1. **The memory side.**
   - DDR access sits behind an **arbiter with room for several masters**. R1 has
     one; R4 adds the other cores and the copy engine.
   - **Atomics execute at the shared memory side**, not in a per-core cache.
   - A memory region can be **cacheable** (private to one context) or **shared**
     (uncached, or kept coherent later).

   Retrofitting any of these means redoing the cache, the AXI path and their proof.
2. **Descriptors and capabilities.**
   - The context descriptor can say a memory region is **shared** with other
     contexts. The manager grants this, and only to contexts of one instance (one
     trust domain).
   - The format has room for **call capabilities** (target context and entry) and
     for more regions.

   R1 fills in only what it uses. A format change later would touch the core, the
   manager and the proofs at once.
3. **One "blocked" state in the scheduler.**
   - A context waits on an event, and something else wakes it.
   - The same mechanism serves wait/notify (R2), calls between components and async
     futures (R3, R4), and a DDR miss (R1, if the scheduler switches on a miss).

   R1 needs only the DDR-miss case, if any. Built as four mechanisms, it would be
   rewritten.

Each seam is a few lines in the R1 design and a field or a state in the RTL. The
proofs cover them from the start.

## 4. R1, part 1: linear memory in DDR

Design in `prototype-plan.md` §2.8 (D-014 to D-016). The plan:

- **Path:** an AXI4 master on HP0 (128-bit, non-coherent), behind the arbiter of §3.
  Tenant memory comes from a CMA buffer (`pynq.allocate`), later from a
  `reserved-memory` carve-out.
- **Cache** in BRAM in front of DDR, for cacheable regions:
  - a hit costs what a load costs now;
  - a miss stalls the context for ~100–200 ns, or the scheduler switches to another
    context.
- **Isolation is still checked first, in the core:**
  - the address is checked against the context's `mem_bytes` before the cache;
  - the cache is tagged by physical address within the context's DDR region;
  - XMPU and/or the SMMU fence the PL master to the carve-out (second barrier, to
    configure and verify);
  - the formal proof extends to the cache and the AXI request path: no request
    outside the active context's regions.
- **Dirty-page bits** per page (D-020), for cheap checkpoints.
- **Host access:** the manager reads and writes tenant memory directly in DDR,
  flushing and invalidating its caches. This is faster than going through the host
  port, and WASI needs it.
- **Measure:** hit rate, miss cost, and the benchmarks again. Lift the corpus limits
  ("initial memory too large").

**Status (2026-12-12).** Built: `wpu_mcache` (D-062), write-through with a merging
write buffer, 64 KiB direct-mapped; the PL-side window `DDR_BASE`/`DDR_SIZE` as the
second barrier (formal: no AXI address outside it); host and FILL go through the
cache, so the host port stays the manager's path for now. Freed BRAM: the code pool
grows to 512 KiB (wasip1 programs convert to 130–360 KB). Not yet: the arbiter for
several masters (one master today), dirty-page bits, direct host access to DDR,
XMPU/SMMU, the measurements on the board.

**Status of §5.1/§5.2 (2026-12-12).** Profile v1 in the converter (D-063): floats via
the manager, multi-value, typed select, saturating conversions, bulk copy/fill;
spec suite 26,421 assertions pass. WASI preview 1 in the Python manager
(`sw/wpu/wasi.py`): stdio, args, environ, clocks, random, poll on clocks, exit; no
file system yet. An unmodified C program (wasi-sdk 35, `-O2`, libc, malloc, qsort,
printf of floats) and a Rust program (1.100, `wasm32-wasip1`, std, HashMap, f64) give
Wasmtime's output.

**Floats in hardware (2026-12-13, D-064).** The core's float unit runs every f32/f64
operation; the manager's float import stays as an option (`host_float=True`). On the
board (BUILD 0eb06366, WNS +0.013 ns, 28,347 LUTs) the R1 demo passes and 4,000 f64
operations take 1.6 ms instead of 614 ms (`benchmarks.md`). The native manager in
Rust (D-065, `docs/mgr.md`) runs the R1 demo on the board with direct DDR access: a
host call costs 13 µs instead of 305 µs. Next: split it into a broker and one sandboxed worker per
tenant (D-066), then the file system in the workers.

**On the board (2026-12-13, BUILD 07a86583, 100 MHz, WNS +0.096 ns, 23,639 LUTs,
13,793 FFs, 188.5 of 216 BRAM36).** `make board-wasi`: seven tenants at once, one per
hardware context:
- the C program twice and the Rust program twice (unmodified, wasi-sdk 35 / Rust 1.100);
- the hand-written `hello.wat`;
- `snoop`, which walks out of its memory: trapped `OOB_MEMORY`;
- `spin`, which never stops: stopped by its fuel (200 M instructions, 4.0 s).

Every well-behaved tenant printed exactly what it prints alone. Fence blocks 0, DDR
window errors 0. The 512 KiB code pool needed `cascade_height = 2` on the block RAMs
(eight-deep cascades missed timing by 0.96 ns). **Still open for R1:** file system,
exact replay of WASI, direct DDR access for the manager, the native manager.

## 5. R1 to R3: core features

### 5.1 Profile v1: what toolchains emit by default (D-057)

We build guests with `-mcpu=mvp` today. Current clang and Rust enable these by
default:

- multi-value;
- bulk memory (`memory.copy`, `memory.fill`, data and element segments);
- reference types (`ref.null`, `ref.func`, `table.*`, more than one table);
- sign-extension operators;
- non-trapping float-to-int conversions;
- mutable globals.

Profile v1 covers this set, so unmodified toolchain output loads. The converter
rejects multi-value today, which is one reason the test corpus skips some modules.

- **Bulk memory** needs a copy and fill engine. The fill engine already exists, for
  host fills.
- **Floats must be accepted in R1.** Real programs contain float instructions even
  when they never run them (`printf`, Rust's formatting). Today the converter
  rejects such modules.
  - First, the converter accepts f32/f64. An executed float instruction traps to the
    host, which emulates it: slow, but correct and deterministic.
  - Hardware floats, or a soft-float library compiled into the guest, come later.
    Decide by measuring how often real programs execute floats.

### 5.2 WASI (D-056)

WASI is host software in the WPU: an import ends in HOSTCALL and the manager serves
it. A tenant gets only the imports granted in its capability bitmap; any other
traps IMPORT_DENIED in hardware. So each WASI flavour below is mostly a manager
feature.

| Interface | Status (2026-12) | Plan |
|---|---|---|
| **WASI preview 1** (`wasi_snapshot_preview1`) | Frozen; still what wasi-sdk C and Rust `wasm32-wasip1` produce | **R1.** Served by the manager; each function is a separately grantable import, none granted by default (D-010). |
| **WASI 0.2 / 0.3** (component model) | 0.3 stable since June 2026 (native async: `stream`, `future`, async functions); Wasmtime runs it; Rust `wasm32-wasip2`, wasip3 on the way | **R3**, on top of the component model. |
| **wasi-threads** (`thread-spawn`) | What clang `-pthread` and Rust `wasm32-wasip1-threads` target | **R2** (§5.4). |
| **WASIX** (Wasmer's superset of preview 1: threads, fork, signals) | Mainly one vendor's ecosystem | **Not planned.** Revisit after R2, which provides the threads it needs. If it comes, it is a shim over the same host layer. |
| **WALI** (Linux syscalls passed through to the host; CMU research, EuroSys 2025) | Research; Rust target at tier 3 | **Not planned.** It exposes the host kernel's whole syscall surface, which works against the small trusted base. If ever, only with a per-syscall allowlist. |

### 5.3 Native manager (D-058)

The Python manager costs ~45 ms per module before anything runs, and tens of µs per
host call. With WASI, host calls become frequent and the manager becomes the
bottleneck.

- The native manager is written in C or Rust: loader, host calls, WASI.
- Converted images are cached, so the converter runs once per module, not once per
  load.
- Python stays for the tests, the notebooks and the reference model.

### 5.4 Threads on one core (D-060), R2

- **Shared memory:** the threads of one instance are contexts that share one linear
  memory region (seam 2). The proof becomes "only the contexts granted a region
  reach it".
- **Atomics:** read-modify-write, compare-exchange and fences.
  - On one core they are almost free. Contexts switch only between instructions, so
    every instruction is already atomic with respect to the other contexts.
  - They still go to the shared memory side (seam 1), so R4 does not change them.
- **`memory.atomic.wait` / `notify`:** these use the blocked state (seam 3), plus a
  wait table keyed by address.
- **Thread creation:** wasi-threads `thread-spawn`. The manager starts a new context
  on the same memory, with its own stack. Each thread takes a context, so the
  number of contexts per core is the limit; freeing BRAM in R1 raises it.
- **Determinism (D-019):** on one core, our own scheduler decides the interleaving.
  The manager records the switch points by retired-instruction count, and replay
  repeats them exactly. Threaded programs therefore stay replayable in R2.
- Threads inside the component model are still evolving. Track them; do not build
  on them yet.

### 5.5 Component model (D-056), R3

The manager unpacks a component and **runs each inner core module in its own hardware
context**. This is the WPU's strength: components that do not trust each other get
isolation from the hardware, not from a runtime.

- **Calls between components** follow the canonical ABI: lift and lower, copy
  between memories, call the callee's `cabi_realloc`.
  - In R3 the manager does this in software: a context in HOSTCALL calls another
    context. Each call costs microseconds through the A53.
  - R3 measures how often components call each other, how much they copy, and how
    the cost splits between switching and copying. R4's hardware is designed from
    these numbers.
- **Resources** (handles) live in host tables, one per component instance.
- **WASI 0.3 async:** a task waiting on a `future` or a `stream` is a blocked
  context (seam 3).
- **Limits:** a component uses one context per core module, so large compositions
  need more contexts. R1 frees BRAM for more state banks, and R4 adds cores.

## 6. R4: cores in parallel, designed together with calls and atomics (D-059, D-060)

These three share logic between cores, so they are designed as one.

- **Cores:** N cores, each with its own code and stack pools in BRAM. Linear memory
  is in DDR, behind per-core caches for cacheable regions. Contexts are pinned to a
  core; a migration moves the state bank.
- **Cross-context call:** an instruction allowed only by a capability (which
  context, which entry). It switches to the callee without the host:
  - on the same core, as a context switch;
  - on another core, as a message that wakes the callee there while the caller is
    blocked (seam 3).

  The return goes the same way back. This is the shared logic: a call fabric between
  the cores' schedulers.
- **Copy engine** between two contexts' memories, for the canonical ABI's copies.
  It sits on the shared DDR side (seam 1), serves every core, and checks both
  regions with the same fence as the cores.
- **Threads across cores:**
  - shared regions are uncached or kept coherent, and atomics already execute at
    the shared side;
  - wait/notify works across cores through the same fabric as calls.
  - Replay across cores would need the order of shared accesses. For replay, the
    manager can run a threaded instance on one core (§5.4).
- **Placement policy:** a chatty pair of components, or a set of threads, may do
  better on one core (local switches, no coherence traffic) than across cores (more
  parallel, slower calls). The manager decides, using the R3 measurements.
- **Proofs:** per core, plus three more:
  - no core reaches another core's regions;
  - a call or copy reaches only the contexts and regions its capability names;
  - only the contexts granted a shared region reach it.

## 7. R5: clock speed

- Split the paths that are critical by then. Today the critical path is stack read
  → ALU → stack or memory write enable, at 16–20 logic levels.
- Add pipeline stages, with forwarding.
- Target 250–300 MHz on the Ultra96, then measure.

## 8. Open questions

- Floats after R1: hardware, emulation, or soft-float in the guest (§5.1).
- XMPU or SMMU for the DDR fence under PYNQ (D-016).
- How many contexts per core once BRAM is freed (R1, R4).
- R4: coherence or uncached shared regions; one shared call fabric or
  point-to-point between cores; whether a component's modules or an instance's
  threads should stay on one core.
- WASI preview 1 details: how files, clocks and sockets map to the host.
