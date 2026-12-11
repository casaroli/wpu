# WPU prototype plan: Ultra96-v2 first, portable to the next board

*Drafted 2026-12-11. A living document: update it as decisions are made.*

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

### 2.1 Trust split
- **Trusted:** the host loader (validation, predecode, allocation), the board shell,
  and the WPU hardware.
- **Untrusted:** every Wasm module and its inputs.
- **Guest-visible state:** only its own value stack (through Wasm semantics), its
  linear memory, its globals and its own function table entries. Context
  descriptors, call stacks, code memory and the capability bitmap are **not
  addressable by guest instructions at all**. This is structural isolation, not
  checked isolation.

### 2.2 Execution model: predecoded Wasm (decision: proposed)
The host validates the module and **predecodes it 1:1** into fixed-width
"pWasm" words. That removes LEB128 parsing and block-end searching from the
hardware.

- One pWasm instruction per Wasm instruction, so metering, traps and PCs map
  exactly back to the original bytecode. Fusion is an optional later optimization.
- Word format (64 bits): `op[7:0] | aux[15:8] | a[31:16] | imm[63:32]`. An
  `i64.const` takes one extra word.
- **Branches carry everything precomputed.** `br L` becomes
  `{target_pc, keep (arity 0/1), target_sp (frame-relative)}`. Wasm validation
  gives exact stack heights, so **the hardware needs no control stack and no
  skip-walk**, unlike Kim et al.'s design. `br_table` points to a jump table in
  code memory.
- **Calls:** a function table entry holds `{entry_pc, n_params, n_locals,
  max_stack, type_id}`. Validation knows each function's maximum operand-stack
  depth, so **stack overflow is checked once per call** (`fp + n_locals +
  max_stack ≤ stack_limit`), not on every push.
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
| Stack bounds | checked at call using static `max_stack`; call-stack depth limit |
| Control-flow integrity | code only from the context's `[code_base, code_base+len)`, targets precomputed by the trusted loader; return addresses on a guest-inaccessible call stack |
| Typed indirect calls | table entry type_id must equal the expected type_id |
| Capability-checked imports | a 64-bit `import_cap` bitmap per context; denied calls trap *before* reaching the host |
| Fuel / preemption | per-context fuel counter, decremented per retired instruction; trap `FUEL` or yield `PREEMPTED` (host can top up and resume) |
| Stale-completion defence | a generation number per context; host-call completions must match it |
| Clean reuse | memory and stack zeroization when a context is freed (zeroing engine or host-driven) |

Trap codes: `UNREACHABLE, DIV_ZERO, INT_OVERFLOW, BAD_CONVERSION, OOB_MEMORY,
INDIRECT_OOB, INDIRECT_TYPE, STACK_OVERFLOW, CALL_DEPTH, FUEL, IMPORT_DENIED,
CODE_OOB`.

### 2.5 Context descriptor (host-writable only)
`state, generation, code_base, code_len, ftab_base, ftab_len, ttab_base, ttab_len,
types_base, globals_base, n_globals, mem_base, mem_bytes, mem_max_bytes,
stack_base, stack_limit, cstack_base, cstack_limit, import_cap[63:0], fuel,
pc, fp, sp, trap_code, trap_pc, retired, cycles, hostcall{idx,args,ret}`.

States: `FREE → LOADED → READY ⇄ RUNNING → {DONE | TRAPPED | HOSTCALL | PREEMPTED}`.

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
| **M0** | Infrastructure | Toolchain installed (Verilator, cocotb, wabt/wasm-tools, wasmtime, clang wasm32); repo skeleton; **"hello PL"** AXI-Lite register block built in Vivado, loaded through a PYNQ Overlay, read and written from Python on the board; scripted, repeatable build |
| **M1** | Loader + reference model | Python parses, validates (subset) and predecodes `.wasm` to pWasm; the reference interpreter of pWasm matches **Wasmtime** on the corpus and the selected spec tests |
| **M2** | Core v0 in simulation | Single context, multi-cycle core; integer profile, calls, BRAM memory, traps; passes the M1 tests in Verilator with cocotb driving it through `SimTransport` |
| **M3** | Core v0 on the board | Runs on Ultra96 at ≥100 MHz from Jupyter; LUT/BRAM/Fmax recorded; same tests pass on hardware |
| **M4** | **Isolation + multi-tenancy (the demo)** | N=4–8 contexts, round-robin; descriptors, fuel/preemption, capability-checked host calls, typed `call_indirect`; isolation test suite (each `evil_*` traps, neighbours bit-exact); **demo notebook** |
| **M5** | Performance + DDR | Linear memory in DDR over AXI HP; top-of-stack caching and pipelining; benchmarks against Wasm3, WAMR and Wasmtime on the A53 (compute-only *and* end-to-end) |
| **M6** | Port to board #2 | New shell; same tests pass; scaled-up contexts/cores and measurements |

M4 is the first point where we can demonstrate something nobody else has shown.
M0–M3 are prerequisites, kept as small as possible.

## 5. Verification strategy
- **Golden reference:** Wasmtime runs the original `.wasm`. Our Python pWasm
  model must agree, and the RTL must agree with the model (differential testing,
  including trap kind).
- **Spec tests:** the subset of the official `spec/test/core/*.wast` that our
  profile supports. Converted with `wast2json` (wabt).
- **Isolation tests:** adversarial modules, plus randomized fuzzing of pointers
  and offsets against the bounds checker.
- **Formal (later):** SymbiYosys properties for "no access outside
  `[mem_base, mem_base+mem_bytes)`" and "guest cannot write the descriptor
  table".

## 6. Open decisions
1. Predecoded pWasm (proposed) vs raw-bytecode fetch. Can revisit after M4.
2. Next board: KV260/KR260 (recommended) vs ZCU104 vs Alveo.
3. Host language: Python first (fast to iterate on PYNQ), then Rust (for
   embedding in host runtimes).
4. Rename? "WPU" collides with Kim et al. 2026. Fine internally.
