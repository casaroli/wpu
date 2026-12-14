# WPU prototype plan: Ultra96-v2 first, portable to the next board

> **History.** This is the original plan (M0–M6), drafted on 11 Dec 2026. Its
> milestones are done or were replaced by releases R1–R5. For the current state read
> [roadmap.md](roadmap.md) and [r1.md](r1.md); for decisions, [decisions.md](decisions.md).

*Drafted 2026-12-11.*
*Companion documents: `decisions.md` (every decision, D-xxx), `converter.md`,
`debugging.md`, `toolchain.md`, `hardware/ultra96-v2.md`.*

## 1. What we will demonstrate

**"Many untrusted Wasm programs, one chip, isolated by hardware."**

The demo runs on the Ultra96-v2, driven from a Jupyter notebook on the board's
PYNQ. It loads **6–8 different Wasm modules at the same time** into the WPU,
each in its own hardware context.

| Module | Behaviour | What the audience sees |
|---|---|---|
| `fib.wasm`, `crc32.wasm`, `sort.wasm`, `sha256.wasm` | well-behaved compute | correct results, matching Wasmtime |
| `evil_oob.wasm` | stores outside its linear memory | **trapped by hardware** (`OOB_MEMORY`); neighbours unaffected |
| `evil_spin.wasm` | `loop br 0 end` forever | **preempted by fuel**; others keep running |
| `evil_import.wasm` | calls a host function it wasn't granted | **denied by the capability check**, never reaches the host |
| `evil_indirect.wasm` | `call_indirect` with the wrong signature | **trapped** (`INDIRECT_TYPE`) |
| `hello.wasm` | calls `host.print` (granted) | text appears via the host-call mailbox |

A live table shows each context's state, retired instructions, fuel left, trap
code and PC. A second notebook cell runs the same modules on Wasm3, WAMR and
Wasmtime on the board's own Cortex-A53 for comparison.

**This is the gap no existing project fills** (see `research/prior-art.md`).
Every native Wasm core so far runs one trusted program.

## 2. Architecture at a glance

```
            ┌──────────────── Ultra96-v2 (ZU3EG) ────────────────┐
            │  PS: 4× Cortex-A53, Linux/PYNQ = TRUSTED HOST      │
            │   ┌──────────────────────────────────────────────┐ │
            │   │ wpu (Python pkg): parse → validate → predecode│ │
            │   │ → allocate → load → run → service host calls │ │
            │   └──────────────┬───────────────────────────────┘ │
            │        AXI-Lite (ctrl) │ AXI4 (bulk load) │ IRQ     │
            │  ──────────────────────┼──────────────────┼──────── │
            │  PL:          ┌────────▼──────────────────▼──────┐  │
            │               │ board shell (AXI ↔ generic ports)│  │
            │               └────────┬─────────────────────────┘  │
            │               ┌────────▼─────────────────────────┐  │
            │               │ wpu_top (vendor-neutral SV)      │  │
            │               │  context table (host-only)       │  │
            │               │  scheduler (round-robin, N ctx)  │  │
            │               │  core: fetch→exec→LSU(bounds)    │  │
            │               │  code mem │ value stacks │ call  │  │
            │               │  stacks │ linear-mem pool        │  │
            │               │  host-call mailbox + cap check   │  │
            │               └──────────────────────────────────┘  │
            └─────────────────────────────────────────────────────┘
```

### 2.1 Trust split (D-008)
- **Trusted:** the WPU hardware, the board shell, and a small **manager** on the
  host (allocates regions, writes context descriptors, grants capabilities,
  services host calls).
- **Not trusted for isolation:** the **converter**. The hardware must be safe with
  *any* image, even garbage. A buggy converter can only make its own tenant
  compute wrong results.
- **Untrusted:** every Wasm module and its inputs.
- **Guest-visible state:** only its own value stack (through Wasm semantics), its
  linear memory, its globals and its own function table entries. Context
  descriptors, call stacks, code memory and the capability bitmap are **not
  addressable by guest instructions at all**. This is structural isolation, not
  checked isolation.

### 2.2 Execution model: predecoded Wasm (agreed: D-005, D-006, D-007; full spec in `converter.md`)
The converter validates the module and **predecodes it 1:1** into WPU
instructions. That removes LEB128 parsing and block-end searching from the
hardware.

- One WPU instruction per Wasm instruction (`block`/`loop`/`end` and dead code
  are dropped), so metering, traps and PCs map exactly back to the original
  bytecode. Fusion comes later (M5).
- **Encoding:** every instruction has a **full form** (64-bit; 128-bit for
  `i64.const`). Common ones also have **compact forms** (32-bit, maybe 16-bit
  later), with the length in the leading bits. The **converter chooses per
  instruction**. The hardware fetches aligned 64-bit chunks, and a front-end
  **expander** turns compact forms into full ones. Full forms first.
- **Branches carry everything precomputed.** `br L` becomes
  `{target_pc, keep, drop}` (D-031). Wasm validation
  gives exact stack heights, so **the hardware needs no control stack and no
  skip-walk**, unlike Kim et al.'s design. `br_table` points to a jump table in
  code memory.
- **Calls:** every function starts with an `ENTER params, locals, results`
  landing pad (D-032); a direct `call` carries its address, and a call to
  anything else traps. Indirect-table entries are `(entry_pc, type_id)`.
  **Stack overflow and underflow are checked by hardware on every push/pop**
  (one comparator, D-009). This superseded an earlier "check once per call using
  `max_stack`" idea, which would have trusted the converter.
- We keep the option to fetch raw `.wasm` bytes in hardware later, if we want to
  show that. The datapath after decode would be unchanged.

### 2.3 Feature profile v0
wasm32 MVP integer subset: i32/i64 arithmetic, comparisons, conversions between
i32 and i64, shifts and rotates, clz/ctz/popcnt, div/rem (iterative, with traps
for divide-by-zero and overflow); `local.*`, `global.*`, `drop`, `select`;
block/loop/if/else/br/br_if/br_table/return; `call`/`call_indirect` (with type
check); and memory load/store of all widths with sign/zero extension, plus
`memory.size` and `memory.grow` (host-assisted). It also includes `unreachable`,
`nop`, and **imports as host calls**.

Not in v0: floats, SIMD, bulk memory, reference types, multi-value, threads, GC.
The loader **rejects** unsupported modules with a clear message. Guests are built
with `clang --target=wasm32 -mcpu=mvp -nostdlib`, or with Rust
`wasm32-unknown-unknown` and `target-cpu=mvp`.

### 2.4 Isolation mechanisms (the point of the project)

| Mechanism | Hardware |
|---|---|
| Linear-memory bounds | `ea = zext(addr) + offset` (33-bit); trap unless `ea + size ≤ mem_bytes`; `phys = mem_base + ea` |
| Stack bounds | overflow **and underflow** checked on every push/pop; local index checked against the frame; call-stack depth limit |
| Control-flow integrity | every fetch/jump checked against `[code_base, code_base+len)` (targets come from the *untrusted* converter, so the hardware checks them); illegal opcodes trap; function/table indices range-checked; return addresses on a hardware-only call stack |
| Typed indirect calls | table entry type_id must equal the expected type_id |
| Capability-checked imports | a 64-bit `import_cap` bitmap per context; denied calls trap *before* reaching the host |
| Fuel / preemption | per-context fuel counter, decremented per retired instruction; trap `FUEL` or yield `PREEMPTED` (host can top up and resume) |
| Stale-completion defence | a generation number per context; host-call completions must match it |
| Clean reuse | memory and stack zeroization when a context is freed (zeroing engine or host-driven) |
| Debug access | per-context debug capability bit; debug writes bounds-checked; compile-time removable (D-018) |
| DDR protection (defence in depth) | XMPU and/or SMMU restrict the PL's AXI masters to the WPU carve-out (D-016, details to verify) |

Trap codes (numbered in `isa.md` §5, D-034): `UNREACHABLE, DIV_ZERO,
INT_OVERFLOW, BAD_CONVERSION, OOB_MEMORY, INDIRECT_OOB, INDIRECT_NULL,
INDIRECT_TYPE, STACK_OVERFLOW, STACK_UNDERFLOW, LOCAL_OOB, GLOBAL_OOB,
BAD_CALL_TARGET, CALL_DEPTH, FUEL, IMPORT_DENIED, CODE_OOB, ILLEGAL_OP` (plus
debug stops: `BREAKPOINT, WATCHPOINT, STEP`).

### 2.5 Context descriptor (host-writable only)
`state, generation, code_base, code_len, ttab_base, ttab_len, globals_base,
n_globals, mem_base, mem_bytes, mem_max_bytes, stack_base, stack_limit,
cstack_base, cstack_limit, import_cap[63:0], fuel, debug_en, pc, fp, nloc, sp,
trap_code, trap_pc, retired[63:0], cycles, hostcall{idx,args,ret}`.
(No function table: `ENTER` landing pads replace it, D-032.)

States: `FREE → LOADED → READY ⇄ RUNNING → {DONE | TRAPPED | HOSTCALL | PREEMPTED | HALTED}`.
`HALTED` is the debugger's stop state (breakpoint, watchpoint, step, host request);
see `debugging.md`.

**Determinism rule (D-019):** an instruction's result depends only on the
context's own state and host-call responses, never on timing, scheduling or
other tenants. All outside input comes through the logged host-call path. This
enables record/replay and reverse stepping (D-020).

### 2.6 Multithreading
Context state lives in per-context banks of RAM, **from day one** (N=1 at first),
so going to N contexts is a parameter change rather than a redesign. The
scheduler is round-robin over READY contexts. A context waiting on DDR, a
divider or a host call does not block the others. Targets: 4 contexts on
Ultra96 v1, then 8.

### 2.7 Memory plan on Ultra96 (no URAM, 216 BRAM36)

| Store | v0 (BRAM) | Size | ≈BRAM36 |
|---|---|---|---|
| Code memory (shared, partitioned) | 64-bit × 8K | 64 KiB | 16 |
| Value stacks (N ctx) | 64-bit × 1K × 8 | 64 KiB | 16 |
| Call stacks | 64-bit × 256 × 8 | 16 KiB | 4–8 |
| Linear-memory pool (partitioned) | 32-bit | 256 KiB | 64 |
| **Total** | | | **~100 of 216** |

v1 moves linear memory to **PS DDR via an AXI HP port**, which gives megabytes
per tenant. Memory latency is then hidden by switching contexts. That is the
realistic path for every later board.

### 2.8 DDR access from the PL (D-014, D-015, D-016)
- The DDR controller is in the PS. The PL reaches it as an **AXI master** through
  PS slave ports:
  - **HP0–HP3:** 128-bit, straight to the DDR controller, not cache-coherent. The
    main path.
  - **HPC0/1:** coherent with the A53 caches, a bit slower.
  - **ACP:** into the A53 L2 cache. Not useful for us.
- **Expected latency** (to be measured): on the order of 100–200 ns per read,
  which is tens of PL cycles. Bandwidth is several GB/s, shared with Linux.
  Hidden by a small per-core cache plus context switching.
- **Where tenant memory comes from:** `pynq.allocate()` (CMA, 128 MB available on
  the board) during development. Later a device-tree **`reserved-memory`
  carve-out** that Linux never uses.
- **Non-coherent HP ports:** the host must flush/invalidate caches around host
  reads and writes of tenant memory (`buffer.flush()` / `buffer.invalidate()` in
  PYNQ), or use HPC.
- **Risk:** a PL master can address **all** DDR, including the Linux kernel's
  memory. The WPU's bounds check is the first barrier. **XMPU and/or SMMU** are
  the second (to configure and verify).
- **Dirty-page bits** per linear-memory page (set on store) make snapshots cheap
  for record/replay (D-020, M5).

## 3. Portability: how we change boards without rewriting

```
rtl/core/        vendor-neutral SystemVerilog; inferred RAMs only (no XPM/IP);
                 generic interfaces: ctrl_if (reg rd/wr), hostmem_if (bulk),
                 extmem_if (req/resp, for DDR later), irq
rtl/shell/axi/   generic AXI4-Lite / AXI4 adapters (still vendor-neutral)
boards/ultra96v2/  Vivado Tcl: Zynq MPSoC block design + wpu IP, clocks, build → .bit/.hwh
boards/<next>/     new shell + build script only
sw/wpu/          Python: wasm parser, validator subset, predecoder, allocator,
                 reference model, driver with *transports*:
                   SimTransport   (Verilator/cocotb)
                   PynqTransport  (MMIO + pynq.allocate on Zynq boards)
                   XdmaTransport  (later: PCIe/Alveo)
tests/           .wat corpus, spec-test subset, differential + isolation tests
demo/            Jupyter notebooks for the demo
```

The **same test suite** runs against the Python reference model, RTL simulation
and the real board. Only the transport changes.

### Candidate next boards (resources from Vivado 2025.1 part data)

| Board | Device | LUTs | BRAM36 | URAM | DSP | Port effort | What it adds |
|---|---|---|---|---|---|---|---|
| **Ultra96-v2** (now) | ZU3EG | 70,560 | 216 | 0 | 360 | — | bring-up and demo |
| **Kria KV260 / KR260** | K26 (ZU5EV-class) | 117,120 | 144 | **64** | 1,248 | **tiny** (same PS, PYNQ, board files installed) | 1.7× logic, URAM for big stacks and code, 4 GB DDR; KR260 adds Ethernet |
| ZCU104 | ZU7EV | 230,400 | 312 | 96 | 1,728 | tiny (same PS, board files installed) | 3.3× logic: scaling study |
| Alveo U55C / V80 | UltraScale+ / Versal + HBM | large | — | — | — | big (PCIe/XDMA shell, host driver; parts not installed) | the real "accelerator card next to a server" story |

**Recommendation:** develop on Ultra96. Then port to **KV260/KR260** (about a day
of shell work) to scale contexts and cores, and go to PCIe (Alveo) only once the
isolation and density story holds up. Every Zynq-family board reuses
`PynqTransport` unchanged.

## 4. Milestones

| # | Milestone | Done when |
|---|---|---|
| **M0** | Infrastructure | **Done 2026-12-11.** Toolchain installed (`toolchain.md`); repo skeleton; **"hello PL"** AXI-Lite register block built in Vivado, loaded through a PYNQ Overlay, read and written from Python on the board; scripted, repeatable build |
| **M1** | Converter + reference model | **Done 2026-12-11** (`isa.md`; results in §5). Bit layouts and opcode map defined (D-013). Python converter parses, validates (cross-checked with `wasm-tools`) and emits images (full forms; PC → Wasm-offset map). The reference model executes images, emits the **commit log**, and matches **Wasmtime** (results + trap kinds) on the corpus and the selected spec tests |
| **M2** | Core v0 in simulation | **Done 2026-12-11** (`core.md`; results in §5; context banking moved to M4, D-036). Single context (state banked for N), multi-cycle core; full-form decode; integer profile, calls, BRAM memory; all hardware safety checks and traps (D-009); halt/step/inspect; passes the M1 tests in Verilator + cocotb via `SimTransport`, with **lockstep commit-log comparison** against the model; random-image fuzzing shows no escapes |
| **M3** | Core v0 on the board | **Done 2026-12-11** (`core.md` §6; status below). Runs on Ultra96 at ≥100 MHz from Jupyter; LUT/BRAM/Fmax recorded; same tests pass on hardware; basic checkpoint + host-call log + **reverse step** from Python |
| **M4** | **Isolation + multi-tenancy (the demo)** | **Done 2026-12-12** (`core.md`; status in §5). N=4–8 contexts, round-robin; descriptors, fuel/preemption, capability-checked host calls, typed `call_indirect`; hardware breakpoints/watchpoints + debug capability; isolation test suite (each `evil_*` traps, neighbours bit-exact); **SymbiYosys proofs** of the memory-bounds and descriptor-protection properties; **demo notebook** |
| **M5** | Performance + DDR | Steps 1–3 **done 2026-12-12**: fast core, benchmarks against Wasm3, WAMR and Wasmtime on the A53, 1.06–1.23 cycles per instruction at -O2. Step 4: linear memory in DDR over AXI HP (cache, dirty-page bits, XMPU/SMMU fence), part of release R1 (`roadmap.md`) |
| **M6** | Core features (releases R1–R3, `roadmap.md`) | R1 (with M5 step 4): profile v1 (what toolchains emit by default; floats accepted, emulated by the host at first), WASI preview 1, native manager. R2: threads on one core (shared memory, atomics, wait/notify, wasi-threads). R3: component model with each core module in its own context, calls between components in software (measured), WASI 0.2/0.3. When needed: compact encodings + expander; GDB-remote stub, source-level and reverse debugging |
| **M7** | Release R4: cores in parallel + hardware calls between components + atomics across cores | N cores, own code and stack pools each, linear memory in DDR; contexts pinned to a core; a capability-gated cross-context call (same core or across cores) and a shared copy engine, designed together (D-059); proofs per core and for calls and copies |
| **M8** | Release R5: clock speed | Deeper pipeline, 250–300 MHz target; last, because the clock depends on the final logic and placement (D-055) |
| **M9** | Port to board #2 | New shell; same tests pass; scaled-up contexts/cores and measurements |

M4 is the first point where we can demonstrate something nobody else has shown.
M0–M3 are prerequisites, kept as small as possible.

## 5. Verification strategy

**M1 status (2026-12-11):** the converter + reference model agree with Wasmtime on
every v0 operator (edge-case and random operands), control flow, calls, tables and
host calls; on fib/crc32/sort/sha256 compiled at -O0 and -O2 (also checked against
Python's zlib/hashlib); on **4,317 official spec-test assertions with 0 failures**
(all 259 core files of the pinned testsuite commit, `tools/spec/COMMIT`, converted
with `wasm-tools json-from-wast`; wabt's `wast2json` could not parse 29 of them,
including `call_indirect.wast`); and on about 6,000 random
integer-only modules from `wasm-tools smith` (all agree). Fuzzing found two converter bugs the
hand-written tests had missed; both are fixed and have regression tests.

**M5 status (in progress, 2026-12-12)** (decisions D-052, D-053 proposed):
- **Step 1, core speed (done in simulation, built, partly on the board).** Fast path
  (`core.md` §2): F/D/X stages, write-through top-of-stack register, operand read in
  D, simple instructions execute + retire + fetch the next one in X, a 64-bit code
  port (two banks), word-wide linear memory, commit signature folded one cycle late.
  **2.66 cycles per instruction** over the demo programs in simulation (M4: ~10.8;
  sha256 -O2 2.15 vs 10.82). Board: `fib_rec(27)` at **2.558 cycles per instruction,
  39 M instructions/s** (M4: 10.19); eight contexts at once at quantum 16 cost 9.3 %
  (a switch now costs ~5 cycles against 2.5-cycle instructions; ~2.5 % at the default
  quantum 64).
- Checks: the whole lockstep suite (corpus 12.0 M instructions, 1,000 random images,
  single step, ...) 8/8; shell register, debug-session and corpus-slice tests; formal
  prove and cover pass unchanged except for the two code banks. Vivado: **WNS
  +1.06 ns at 100 MHz**, 17,893 LUTs (+1.8 k), 11,245 flip-flops, 188 BRAM36.
  **On the board everything passes**: identity, known-answer programs, the isolation
  demo, reverse debugging, and the **M1 corpus: 1,310 contexts, 57,203 calls,
  11,670,559 instructions, 0 failures, 2.81 cycles per instruction** (M4: 11.27).
- **Mutation check: 33/33 caught** (5 new for the fast path, and a directed test of
  host-edited state for the two checks only a host can reach). The memory fence turned
  out redundant under the proof (P1 holds without it); its mutant now also removes
  the bounds check.
- The board powered off once during the first corpus run (JTAG chain unpowered; a
  power cycle brought it back). The rerun, with rail currents and temperature logged
  every 2 s (`~/powerlog.sh` on the board), passed with low currents and the die at
  about 33 °C; the cause is unknown. After the power cycles the USB gadget link did
  not come up (UDC "not attached"); the UART still works.
- **Step 2, benchmarks (done, `benchmarks.md`):** WPU vs Wasmtime 51, WAMR 2.4.6
  (classic, fast), Wasm3 0.9.0 and native gcc -O2 on the A53 at 1.2 GHz; 10
  benchmarks, all results agree. Per cycle the WPU (2.1–2.6 cycles per instruction)
  beats the best interpreters about 3×, but at 100 MHz it is 1.5× slower than WAMR
  classic, ~4× slower than Wasm3/WAMR fast and ~22× slower than Wasmtime in time; end
  to end it pays ~45 ms of Python converter/manager per module. Next levers: clock
  (pipelining), cores in parallel, D/X overlap and fusion, a native manager.
- **Order from here (D-053, agreed):** fewer cycles per instruction, then cores in
  parallel, then clock speed; DDR linear memory, compact encodings and the GDB stub
  after.
- **Step 3, fewer cycles per instruction (in progress):** X decodes the next
  instruction and fetches the one after (D-054): simple instructions take 1 cycle.
  Loads and stores within one word start in X and take 3; calls take 3 + locals,
  returns 3–4 (from 7 + locals and 10). Simulation: **1.41 cycles per instruction**
  overall (from 2.66), 1.08–1.25 on the -O2 programs; lockstep corpus,
  random images, formal proof and cover pass; **mutation check 46/46** (a new
  directed test, `hazards`, catches the three pairs random images missed).
  **Board** (BUILD 092b71a0; Vivado: **WNS +0.106 ns at 100 MHz**, 19,557 LUTs, 11,290
  flip-flops, 188 BRAM36): board test PASS, corpus at **1.59 cycles per instruction**
  (2.81 before), `fib_rec(25)` -O2 1.23 (80.9 M instructions/s). Benchmarks: the WPU is
  now faster than WAMR classic at -O2 and within 1.2–2.4× of Wasm3 and WAMR fast
  (`benchmarks.md`). The timing margin is nearly gone: the critical path is the
  stack read → ALU → stack write enable (20 levels), the job of step 5.
  Then loads and stores continue in the pipeline (LW/SW decode the next
  instruction): **1.26 cycles per instruction** in simulation. On the board
  (BUILD 053ed61a, **WNS +0.480 ns**, 20,303 LUTs, 11,300 flip-flops): board test
  PASS, corpus **1.46**, benchmarks 1.06–1.23 at -O2; the WPU is 1.1–1.5× faster than
  WAMR classic, within 1.2–2.5× of Wasm3 and WAMR fast (`benchmarks.md`). Step 3
  ends here: the levers left (taken branches, calls, 64-bit memory) are worth
  about 0.05 cycles per instruction outside call-heavy code.
- **Order from here (D-055, agreed, replaces D-053's order):** step 4 linear memory
  in DDR; then M6 core features (WASI, component model, profile v1), M7 cores,
  M8 clock speed last; cut into releases R1–R5 that each end in something usable,
  with three design seams fixed up front (D-061, `roadmap.md`).

**M4 status (2026-12-12):** eight hardware contexts on one core, on the Ultra96-v2
(`core.md`; decisions D-043 to D-051):
- **Resources** (xczu3eg, Vivado 2025.1): **16,131 LUTs (23 %), 11,015 flip-flops,
  188 of 216 BRAM36, 10 DSPs**; **timing met at 100 MHz, WNS +2.22 ns**. Against
  M3: +8.5 k LUTs and +8.8 k flip-flops for the eight state and descriptor banks,
  the scheduler, the fence and the debug units; the pools are unchanged.
- **Isolation demo on the board** (`wpu.tenants`, `notebooks/wpu_m4.ipynb`): three
  well-behaved and five hostile tenants run **at once** (0.84 M cycles, 1,743 context
  switches). Each hostile one is stopped by its own check (OOB_MEMORY when it walks
  off its page towards a neighbour's, fuel → PREEMPTED → topped up twice → stopped by
  the manager, IMPORT_DENIED, INDIRECT_TYPE, CALL_DEPTH); only granted imports reach
  the host; **every tenant's outcome, commit signature and linear memory equal that
  module run alone on the model**; the address fence never had to block an access.
- **Same tests on hardware:** the M1 corpus on 2 contexts side by side (manager
  threads): **1,310 contexts, 57,203 calls, 11,670,559 instructions, 0 differences**
  (outcomes, signatures, globals, all of memory); known-answer programs; the reverse
  debugging session (218 instructions, forward, backward, 8 jumps).
- **Scheduling cost:** 8 × `fib_rec(27)` at once take 10.205–10.252 cycles per
  instruction against 10.193 for one alone (**0.6 %**, QUANTUM 16): one switch cycle
  per quantum. A tenant can be paused (HALT) and resumed while the others run.
- **Debug capability:** a hardware breakpoint for one context stops only that
  context; a tenant without the capability cannot be stepped or stopped, and its
  `BRK` traps ILLEGAL_OP (simulation and board).
- **Simulation** (Verilator, NCTX = 8, eight manager threads in lockstep, each
  context's commit log against its own model): the whole corpus (1,316 contexts,
  57,297 calls, 11,993,862 instructions, 238,806 context switches), 1,000 hostile
  random images, single step (51,340 calls), halt/inspect, isolation, debug units,
  scheduling; the shell tests run the board manager through AXI.
- **Formal** (`make formal`, D-049): unbounded proofs (k-induction) that every core
  access stays in the running context's region, descriptors fit their pools and are
  written only by the host while their context is stopped, a context's state changes
  only by the host or itself, and the fill engine never writes a running context;
  covers show the proof is not vacuous.
- **Mutation check** (`make mutate`): **27/27 mutants caught**. Each of the 17
  instruction checks is removed in turn and caught by the random images (8 by the
  fence's ESCAPE error, 9 by lockstep); the fence on memory and on the stack, the
  descriptor clamping at load, the host-write gate, the INVOKE-waits-for-fill fix and
  fill alignment are caught by the formal proof; the generation check and the three
  debug-capability gates by the debug-unit test.
- **Bugs found on the way:** the 8-lane lockstep found linear-memory windows of the
  upper contexts aliasing (host map v4, D-051) and a tenant's own background FILL
  overwriting its first stores (INVOKE/RESUME now wait for fills); the new formal
  property found fills of unaligned garbage lengths running past the region; and the
  board found **FILL dead in hardware although every simulation passed**: Vivado
  2025.1 mis-synthesized a member select on a function result
  (`sanitize(hd).mem_bytes`). Fixed with a named signal; the core no longer uses that
  construct.
- **Speed for reference** (v0, no optimization yet; M5): about 10 cycles per
  instruction, ~9.8 M Wasm instructions/s per WPU at 100 MHz. On `fib_rec(27)`,
  Wasmtime 51 (JIT) on one A53 takes 9.3 ms, the WPU 818 ms; the Python model
  manages 38 k instructions/s.

**M3 status (2026-12-11):** core v0 runs on the Ultra96-v2 behind an AXI4-Lite shell
(`make wpu`, `make board-test`, `make board-notebook`):
- **Resources** (xczu3eg, Vivado 2025.1): the WPU uses **7,674 LUTs (11 %), 2,223
  flip-flops, 188 of 216 BRAM36, 10 DSPs**. **Timing met at 100 MHz with WNS +1.76 ns**
  (Fmax ≈ 121 MHz); the critical path is decode → ALU → result (15 logic levels).
  The 64-bit multiplier is pipelined (3 stages); one ALU instance serves all operators.
- **Same tests on hardware:** the whole M1 corpus, replayed on the model (on the A53)
  and the board call by call with the configuration clamped to the board's RAM sizes:
  **1,315 contexts, 57,285 calls, 11,993,543 instructions, 0 differences** in outcomes,
  **commit signatures** (a hash of the commit log, D-039), retired counts, globals,
  memory size and all of linear memory. One context is skipped (its initial memory
  is larger than 512 KiB) besides the 18 that fail instantiation in the manager.
- **Known-answer programs** from C (fib, crc32, sha256, sort at -O0/-O2) equal Python's
  zlib/hashlib; the core runs **~9–10 M Wasm instructions/s (10–12 cycles each)** at
  100 MHz. The model on the A53 manages ~37 k/s.
- **Debugging from Python** (`Session`): halt at entry, step, run to instruction N
  (STOP register), checkpoints, **reverse step** and jumps by restoring a checkpoint
  and re-executing with host calls answered from the log. On the board, all 218
  instruction counts of a host-calling loop, forward, backward and 8 jumps, equal the
  model's SP and commit signature; the host function runs once per call.
- **Jupyter:** `notebooks/wpu_m3.ipynb` (removed in Dec 2026, superseded by `wpu_m4.ipynb`; in git history) (fib, crc32, an out-of-bounds store trapping
  `OOB_MEMORY` with the Wasm offset, a reverse-debugging session) executes on the board.
- In simulation, the same manager code (`sw/wpu/device.py`) runs against the shell
  through a cocotb AXI master (`tests/rtl/test_shell.py`), and the core lockstep now
  also checks the commit signature on every corpus call.

**M2 status (2026-12-11):** the core v0 RTL (`core.md`) runs in Verilator + cocotb
and matches the model **in lockstep, line for line**:
- **every model context the M1 test suite creates** (1,316 contexts, 57,297 calls,
  **11,993,862 retired instructions**: all operator tests, control flow, the C programs
  at -O0/-O2, 1,242 spec-test instances, the smith fuzz modules), with host calls
  replayed from the recorded log;
- **1,000 hostile random images** (built directly, not by the converter): 2,941 calls,
  33,016 instructions, ending in every trap code except `INT_OVERFLOW` (covered by the
  corpus) and `BAD_CONVERSION` (floats only), plus completions, halts and aborted host calls; the "no escape" assertions on every RAM port never fire;
- **single step** (20,799 calls, one RESUME per instruction) and **halt/inspect/resume**
  with a full read-back of linear memory.

A **mutation check** (`make mutate`) removes each of 17 hardware safety checks in turn.
Every mutant is caught: 11 by the escape assertions, 6 by lockstep. The first run found
two coverage gaps (push overflow at the exact limit; `br_table` entries past the end
of code); both are now covered by the random images. 18 recorded contexts fail at
instantiation in the manager (Python, by design) and never reach the core. The
simulation runs at about 0.3 M cycles/s; v0 averages about 11 cycles per instruction.

- **Golden reference:** Wasmtime runs the original `.wasm`. Our Python pWasm
  model must agree, and the RTL must agree with the model (differential testing,
  including trap kind).
- **Spec tests:** the subset of the official `spec/test/core/*.wast` that our
  profile supports. Converted with `wast2json` (wabt).
- **Isolation tests:** adversarial modules, plus randomized fuzzing of pointers
  and offsets against the bounds checker.
- **Lockstep commit log (D-024):** RTL and reference model each emit one line
  per retired instruction; the first divergence pinpoints a bug.
- **Untrusted-converter property:** fuzz the hardware with random and mutated
  images; nothing may escape the context's regions.
- **Record/replay:** replaying a recorded run must give identical traces on the
  model, in simulation and on the board.
- **Formal (M4, done):** SymbiYosys proofs that no core access leaves the running
  context's regions (memory, code fetch, stacks, globals, table), that guests cannot
  write descriptors, and that the fill engine never touches a running context
  (`formal/`, `core.md` §5).

## 6. Decisions and open items
All decisions are logged in **`decisions.md`**. Still open:
1. ~~Next board~~ **decided: KR260** (D-004).
2. Bit layouts, opcode map, compact subset (D-013): in M1.
3. XMPU/SMMU details for PL masters on Ultra96/PYNQ (D-016).
4. LLDB/GDB support for Wasm targets and reverse execution (D-020, D-021).
5. Rename? "WPU" collides with Kim et al. 2026. Fine internally.
