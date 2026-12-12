# WPU roadmap after M5 step 3 (2026-12-12)

The order of the remaining work (D-055, agreed on 2026-12-12) and the
plan for WASI and the component model (D-056 to D-059, proposed). This replaces the
order in D-053 for everything after step 3.

## 1. Where we are

M0 to M4 are done. M5 steps 1 to 3 made the core fast:

- **1.06–1.23 cycles per Wasm instruction** at -O2 on the board (M4: ~10.8).
- At 100 MHz, the WPU is **1.1–1.5× faster than WAMR classic** running on the A53 at
  1.2 GHz. It is within 1.2–2.5× of Wasm3 and WAMR fast, and 11–12× behind
  Wasmtime (`benchmarks.md`).
- Timing is met at 100 MHz with 0.48 ns spare. The design uses 20.3 k LUTs and
  188 of 216 BRAM36.

What limits the WPU now is not cycles per instruction. It is three things:

- **memory:** linear memory lives in BRAM, 512 KiB shared by all contexts;
- **features:** what real toolchains emit, and what programs need from a host;
- **clock and core count.**

## 2. Order (D-055)

| Step | What | Why here |
|---|---|---|
| **M5 step 4** | **Linear memory in DDR** | Removes the biggest limit, and frees most BRAM for later cores. Loads and stores were just reworked, so the cache goes in while that path is fresh. |
| **M6** | **Core features**: profile v1, WASI preview 1, native manager, component model + WASI 0.2/0.3, compact encodings, GDB stub | Makes the WPU run real programs. Each feature changes the logic and its placement, so they all come before the clock work. |
| **M7** | **Cores in parallel** (D-005) **and hardware calls between components** (D-059), designed together | Cores multiply whatever one core does, for many tenants. They come after the features, so each core already has every feature, and they change placement, so they come before the clock work. Calls between components share logic with the cores: a call may cross cores, and the copy engine sits at the shared memory side. |
| **M8** | **Clock speed**: a deeper pipeline, aiming at 250–300 MHz | **Last**, because the reachable clock depends on the final logic and its placement. Closing timing once on the finished design is cheaper than closing it again after every feature. |
| **M9** | Port to board #2 (KR260 or a larger part) | Was M6; same shell approach (§3 of `prototype-plan.md`). |

**Rule until M8:** keep every new feature's logic shallow between registers, so it
is never the critical path at 100 MHz. Run Vivado at every step and record WNS. The
deeper pipeline in M8 should then reshuffle a design that is already balanced.

A single Wasm instance runs on one core. More cores raise throughput, not the speed
of one instance. One instance gets faster through cycles per instruction (done) and
the clock (M8).

## 3. M5 step 4: linear memory in DDR

Design in `prototype-plan.md` §2.8 (D-014 to D-016). The plan:

- **Path:** an AXI4 master on HP0 (128-bit, non-coherent). Tenant memory comes from
  a CMA buffer (`pynq.allocate`), later from a `reserved-memory` carve-out.
- **Cache** in BRAM in front of DDR:
  - a hit costs what a load costs now;
  - a miss stalls the context for ~100–200 ns, or the scheduler switches to another
    context (the context machinery is already there).
- **Isolation stays first in the core:**
  - the address is checked against the context's `mem_bytes` before the cache;
  - the cache is tagged by physical address within the context's DDR region;
  - XMPU and/or the SMMU fence the PL master to the carve-out (second barrier, to
    configure and verify);
  - the formal proof extends to the cache and AXI request path: no request outside
    the active context's region.
- **Dirty-page bits** per page (D-020), for cheap checkpoints.
- **Host access:** the manager reads and writes tenant memory directly in DDR,
  flushing and invalidating its caches. This is faster than going through the host
  port and is needed for WASI (§4).
- **More than one master later:** the DDR side goes behind an arbiter with room for
  several masters: the cores of M7 and the copy engine of D-059. One fixed master
  would be redone in M7.
- **Measure:** hit rate, miss cost, the benchmarks again. Lift the corpus limits
  ("initial memory too large").

## 4. M6: core features

### 4.1 Profile v1: what toolchains emit by default

We build guests with `-mcpu=mvp` today. Current clang and Rust enable these by
default:

- multi-value;
- bulk memory (`memory.copy`, `memory.fill`, and data and element segments);
- reference types (`ref.null`, `ref.func`, `table.*`, more than one table);
- sign-extension operators;
- non-trapping float-to-int conversions;
- mutable globals.

Profile v1 covers that set, so unmodified toolchain output loads. The converter
rejects multi-value today; this is also why the test corpus skips some modules.

- **Bulk memory** needs a copy and fill engine. The fill engine already exists, for
  host fills.
- **Floats** are the open question (D-057):
  - full f32/f64 in hardware is large;
  - a trap-and-emulate path, or floats in software (soft-float compiled into the
    guest), is cheap;
  - many WASI programs touch floats only in `printf`.

  Decide with measurements on real programs.

### 4.2 WASI (D-056)

WASI is host software in the WPU: an import ends in HOSTCALL and the manager serves
it. A tenant gets only the imports granted in its capability bitmap; any other
traps IMPORT_DENIED in hardware. So every WASI flavour below is mostly a manager
feature.

| Interface | Status (2026-12) | Plan |
|---|---|---|
| **WASI preview 1** (`wasi_snapshot_preview1`) | Frozen; still what wasi-sdk C and Rust `wasm32-wasip1` produce | **First.** Implement it in the manager, with each function a separately grantable import. This runs real C and Rust programs. |
| **WASI 0.2 / 0.3** (component model) | 0.3 stable since June 2026 (native async: `stream`, `future`, async functions); Wasmtime runs it, Rust `wasm32-wasip2`, with wasip3 on the way | **Second**, on top of the component model (§4.4). |
| **WASIX** (Wasmer's superset of preview 1: threads, fork, signals) | Mainly one vendor's ecosystem | **Not planned.** Threads and fork need shared memory and threads in the core. If ever, as a shim over the same host layer. |
| **WALI** (Linux syscalls passed through to the host; CMU research, EuroSys 2025) | Research; Rust target at tier 3 | **Not planned.** It exposes the host kernel's whole syscall surface, against the small trusted base. If ever, only with a per-syscall allowlist. |

### 4.3 Native manager (D-058)

The Python manager costs ~45 ms per module before anything runs, and tens of µs per
host call. With WASI, host calls become frequent, so the manager becomes the
bottleneck.

- Write a native manager in C or Rust: loader, scheduler service, host calls,
  WASI.
- Cache converted images, so the converter runs once per module, not once per load.
- Python stays for tests, notebooks and the reference model.

### 4.4 Component model (D-056)

The manager unpacks a component and **runs each inner core module in its own hardware
context**. This is the WPU's strength: components that do not trust each other get
isolation from the hardware, not from a runtime.

- **Calls between components** follow the canonical ABI: lift and lower, copy
  between memories, call the callee's `cabi_realloc`. At first the manager does this
  in software. A context in HOSTCALL calls another context, which is already
  possible because they are separate contexts.
- **Resources** (handles) live in host tables, per component instance.
- **WASI 0.3 async:**
  - tasks waiting on a `future` or `stream` map to contexts that suspend and
    resume;
  - the scheduler and the PREEMPTED and HOSTCALL states already do this.
- **Limits:** a component uses one context per core module. With 8 contexts per
  core, large compositions need more contexts. DDR frees BRAM for more state banks,
  and M7 adds cores.

### 4.5 Calls between components: software first

In M6 the manager does the canonical ABI in software. Every call between
components goes through the A53 and costs microseconds. This is enough to run and
test components, and it measures what the hardware must make fast: how often
components call each other, how much they copy, and how much of the cost is the
switch and how much the copy. The hardware comes in M7, together with the cores
(§5).

### 4.6 The rest of M6

- **Compact encodings** and the expander (D-006): smaller code, more code per BRAM.
- **GDB remote stub** (D-021): source-level and reverse debugging over the existing
  debug units and checkpoints.

## 5. M7 and M8 in short

**M7, cores and calls between components, designed together (D-059).**

- **Cores:** N cores, each with its own code and stack pools in BRAM. Linear memory
  is in DDR, behind per-core caches. Contexts are pinned to a core; a migration
  moves the state bank.
- **Cross-context call:** an instruction allowed only by a capability (which
  context, which entry). It switches to the callee without the host:
  - on the same core, as a context switch;
  - on another core, as a message that wakes the callee there while the caller
    waits.

  The return goes the same way back. This is the shared logic: a call fabric between
  the cores' schedulers.
- **Copy engine** between two contexts' memories, for the canonical ABI's copies.
  It sits on the shared DDR side (behind the arbiter of step 4), serves every core,
  and checks both regions with the same fence as the cores.
- **Placement policy:** a chatty pair of components may do better on one core (a
  local switch) than across cores (more parallel, slower calls). The manager
  decides, using the M6 measurements.
- **Proofs:** per core, plus "no core reaches another core's regions", plus "a call
  or copy reaches only the contexts and regions its capability names".
- **M8, clock:**
  - split the paths that are critical then (today: stack read → ALU → stack or
    memory write enable, 16–20 logic levels);
  - add stages, with forwarding;
  - target 250–300 MHz on the Ultra96, then measure.

## 6. Open questions

- Floats: hardware, emulation, or soft-float (§4.1).
- XMPU or SMMU for the DDR fence under PYNQ (D-016).
- How many contexts per core once BRAM is freed (M5 step 4, M7).
- Calls between components (M7): one shared call fabric or point-to-point between
  cores; whether a component's modules should stay on one core.
- WASI preview 1 details: which functions to grant by default (none, by D-010's
  least-privilege rule), how files and sockets map to the host.
