# WPU roadmap: where we are, where we are going

Updated 26 Dec 2026, with R3 built and R4 under way. The order of work is agreed in D-055 (DDR, then core
features, then parallel cores, then the clock) and cut into releases, each ending in
something a user can run (D-061). Every decision is in [decisions.md](decisions.md).

## 1. Where we are

**R1 and R2 are done.** Unmodified C and Rust programs (WASI preview 1), threaded
ones included, run on the WPU as `./prog.wasm`, isolated by the hardware, many at
once, while the ARM cores stay free. Since 22 Dec programs that share the core also
cannot see each other through it: the core runs one program's domain at a time in
slots it times itself, empties the caches between them, and swaps contexts with a
save engine (VERSION 12). How it works: [r1.md](r1.md), [r2.md](r2.md). The demo:
[demo.md](demo.md).

```mermaid
timeline
  title From nothing to R1 (Dec 2026)
  11 Dec : M0 toolchain and hello PL
         : M1 ISA, converter, reference model
         : M2 core RTL, every check
         : M3 core on the board
         : M4 eight contexts, isolation proofs
  12 Dec : M5 fast path, 1.2 cycles per instruction
         : R1 linear memory in DDR behind a cache
         : profile v1, WASI preview 1
  13 Dec : floats in hardware
         : native manager in Rust, sandboxed workers
         : code in DDR, tables, tail calls
  14 Dec : ./prog.wasm through wpu-mgrd
         : Ctrl-Z, a buffer per program, swapping
         : daemon without root, host calls 26 to 16 us
  15 Dec : R2 atomics, wait and notify in the core
         : wasi-threads, pthreads and Rust std thread
  16-17 Dec : VERSION 10, PARK, the notify filter
          : threads take turns as a program
  17-18 Dec : isolation, one program at a time
            : a fixed rotation, clients gated to their turns
  21-22 Dec : VERSION 11, domains and slots in the core
            : VERSION 12, the save engine, PORT_DOM
  23-24 Dec : R3 begins, WASI 0.2 and 0.3 programs
            : components of several programs, async calls
```

| Milestone | What it gave | Status |
|---|---|---|
| M0 | Toolchain, a first PL design on the board | done |
| M1 | The instruction set, the converter, the reference model (agrees with Wasmtime and the spec tests) | done |
| M2 | The core in RTL, every safety check, lockstep with the model | done |
| M3 | The core on the board at 100 MHz | done |
| M4 | Eight hardware contexts, eight tenants at once, formal proofs of isolation | done |
| M5 | Speed: from ~10.8 to ~1.2 cycles per instruction | done |
| **R1** | Memory in DDR, profile v1, floats, WASI p1, native manager, `./prog.wasm`, swapping | **done** |
| **R2** | Threads on one core: atomics, wait/notify, wasi-threads (VERSION 9, 10) | **done** |
| — | Isolation between programs on a shared core: slots in the core, the save engine (D-089 to D-093, VERSION 11, 12) | **done** (board; simulation, proof and 88 mutants, 24 Dec) |
| R3 | Component model, WASI 0.2/0.3, signals | **built** (board and simulation, 24 Dec; D-095 to D-102): WASI 0.2 programs ([r3.md](r3.md) §4), compositions of several programs (§5) and WASI 0.3 programs (§6) run, with async calls between programs (§7); signals end a program cleanly (§8) |
| R4 | Several cores | **under way** ([r4.md](r4.md)): calls between programs in hardware, copies in the core and two cores on the Ultra96, with the threads of a program on both, are built and measured on the board (26 Dec; D-105 to D-114); next: calls between cores |
| R5 | Clock: 250–300 MHz | planned |
| R6 | AWS EC2 F2 instances (D-094) | planned |

## 2. What comes next

| Release | Contents | Usable when |
|---|---|---|
| R2 (done) | Threads on one core: shared memory, atomics, wait/notify, wasi-threads (§5.1). In the same RTL build: the host call handed over in one read (§3) | Threaded programs (`-pthread`, `wasm32-wasip1-threads`) run, still deterministic and replayable |
| **R3** | Component model + WASI 0.2/0.3; calls between components in software, measured (§5.2); signals to programs (D-071) | Components run, each core module in its own hardware context |
| **R4** | Cores in parallel, hardware calls between components, atomics across cores, designed together (§5.3) | Real parallelism: tenants, threads and components on several cores |
| **R5** | Clock speed: a deeper pipeline, 250–300 MHz (§5.4) | One program runs 2.5–3× faster |
| **R6** | The WPU on AWS EC2 F2 instances (§5.6, D-094) | Anyone with an AWS account runs programs on a WPU in the cloud, many cores on one card |
| later | A second board; checkpoint, restore and migration (D-073) | The same tests pass elsewhere; a program moves between WPUs |

**Why the clock comes last:** the reachable clock depends on the final logic and its
placement. Closing timing once, on the finished design, is cheaper than after every
feature. Until R5, each feature's logic stays shallow between registers, and every
Vivado run records its timing slack.

**Before R4 and R5:** the WPU was measured against a small RISC-V core (Ibex) running
Wasm interpreters on the same FPGA, per cycle, per call and per LUT
([benchmarks.md](benchmarks.md#the-wpu-against-a-small-risc-v-core-on-the-same-fpga-15-dec-2026));
R4 and R5 are planned in detail from those numbers.

**Cores and the speed of one program:** one program (or one thread) runs on one
core. More cores raise throughput, not the speed of one program. That comes from
cycles per instruction (done) and the clock (R5).

## 3. Smaller items, not tied to a release

| Item | Why | When |
|---|---|---|
| **Host call in one read** | A host call costs 16 µs; 5.8 µs of it are ~17 register reads at 270 ns. The core writes the call (index, counts, arguments) where the daemon reads it at once. Target 3–5 µs | with R2's RTL build |
| **Faster divider** | Integer division takes 68 cycles (one bit per cycle, 64-bit even for i32): trial division is 10× slower than WAMR | with R2's RTL build, if cheap |
| Compact encodings (D-006) | Smaller code in DDR | when code size matters |
| GDB remote stub (D-021) | Source-level debugging of real programs | when needed |
| Checkpoint, restore, migrate (D-073) | Swapping already saves a program; add its memory and WASI state | after R2 or with R3 |
| A bigger FPGA | Faster builds and simulations; room for many cores | AWS F2: R6 (§5.6) |

## 4. Seams fixed up front (D-061)

Most of the plan adds to what exists. Three things would force a redesign if we
chose them wrong, so they were decided before R1. R1 built only what it needed: one
DDR master, no shared regions, no blocked state. R2 and R4 fill them in.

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

   R1 did not need it (a DDR miss stalls the core). Built as four mechanisms, it
   would be rewritten.

Each seam is a few lines in the R1 design and a field or a state in the RTL. The
proofs cover them from the start.

## 5. The releases in detail

### 5.1 R2: threads on one core (D-060)

The detailed design, with what real programs need, is in [r2.md](r2.md) (D-074 to
D-078, agreed 15 Dec 2026).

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
  number of contexts per core is the limit, and the daemon's swapping (D-072) lets
  more threads live than there are contexts.
- **Determinism (D-019):** on one core, our own scheduler decides the interleaving.
  The manager records the switch points by retired-instruction count, and replay
  repeats them exactly. Threaded programs therefore stay replayable in R2.
- Threads inside the component model are still evolving. Track them; do not build
  on them yet.

### 5.2 R3: the component model (D-056)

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
  need more contexts. Swapping (D-072) helps, and R4 adds cores.

### 5.3 R4: cores in parallel, designed together with calls and atomics (D-059, D-060)

These three share logic between cores, so they are designed as one. What fits on which
board, measured, and the order of work (D-103): [r4.md](r4.md).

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
    manager can run a threaded instance on one core (§5.1).
- **Placement policy:** a chatty pair of components, or a set of threads, may do
  better on one core (local switches, no coherence traffic) than across cores (more
  parallel, slower calls). The manager decides, using the R3 measurements.
- **Proofs:** per core, plus three more:
  - no core reaches another core's regions;
  - a call or copy reaches only the contexts and regions its capability names;
  - only the contexts granted a shared region reach it.

### 5.4 R5: clock speed

- Split the paths that are critical by then. Today the critical path is stack read
  → ALU → stack or memory write enable, at 16–20 logic levels.
- Add pipeline stages, with forwarding.
- Target 250–300 MHz on the Ultra96, then measure.

### 5.6 R6: AWS EC2 F2 instances (D-094)

After R5, so the design that goes to the cloud has its cores (R4) and its clock (R5).

- **The part:** f2.6xlarge, a Virtex UltraScale+ VU47P with 16 GB of HBM, the same
  family as the Ultra96's; about 20 to 25 cores by the estimate in
  [ideas.md](ideas.md) (cores and cards), and the 16 nm parts reach about 250 to
  300 MHz after R5's pipeline. About $2 an hour on demand, $0.70 spot; AWS's build
  image includes the Vivado licence these parts need (D-004).
- **The shell:** AWS's shell takes the place of the Ultra96's PS: the WPU's AXI port
  and DDR window go through it, and the bitstream is loaded as an AFI.
- **The host:** an x86 server across PCIe, with no Arm core next to the fabric. A
  register read costs about 1 µs there (estimate) against 270 ns on the board, so the
  daemon's reads per host call matter more than ever: the host call in one read
  (§3), and the mailbox kept in host memory where the card writes it.
- **No physical access:** no JTAG or UART; every check goes through the shell's
  interfaces, so the board stays the place to debug.
- **What it gives:** a WPU anyone can rent, many cores on one card, and the numbers
  for a data-centre card (V80, U55C) before buying one.

### 5.5 WASI flavours (D-056)

WASI is host software in the WPU: an import ends in HOSTCALL and the manager serves
it. A tenant gets only the imports granted in its capability bitmap; any other
traps IMPORT_DENIED in hardware. So each WASI flavour below is mostly a manager
feature.

| Interface | Status (2026-12) | Plan |
|---|---|---|
| **WASI preview 1** (`wasi_snapshot_preview1`) | Frozen; still what wasi-sdk C and Rust `wasm32-wasip1` produce | **Done in R1.** Served by the program's own process (wpu-run, D-069); each function is a separately grantable import (D-010). |
| **WASI 0.2 / 0.3** (component model) | 0.3 stable since June 2026 (native async: `stream`, `future`, async functions); Wasmtime runs it; Rust `wasm32-wasip2`, wasip3 on the way | **R3**, on top of the component model. |
| **wasi-threads** (`thread-spawn`) | What clang `-pthread` and Rust `wasm32-wasip1-threads` target | **R2** (§5.1). |
| **WASIX** (Wasmer's superset of preview 1: threads, fork, signals) | Mainly one vendor's ecosystem | **Not planned.** Revisit after R2, which provides the threads it needs. If it comes, it is a shim over the same host layer. |
| **WALI** (Linux syscalls passed through to the host; CMU research, EuroSys 2025) | Research; Rust target at tier 3 | **Not planned.** It exposes the host kernel's whole syscall surface, which works against the small trusted base. If ever, only with a per-syscall allowlist. |

## 6. Open questions

- R2: how threads are created and scheduled (one context per thread; the limit is
  the contexts per core and the daemon's swapping); the wait table.
- R4: coherence or uncached shared regions; one shared call fabric or point-to-point
  between cores; whether a component's modules or an instance's threads stay on one
  core.
- XMPU or SMMU as a second fence for the DDR window under PYNQ (D-016).
- Timing side channels between programs through the shared caches: R2 threads can
  build a fine-grained timer; partition, flush or gang-schedule (`r2.md` §6,
  `r1.md` §6.1). Answered on one core by the core's slots (`r2.md` §10), across cores
  by one user's programs at a time (`--isolate users`, `r4.md` §8).
- How many contexts per core (block RAM; swapping makes this less pressing).
