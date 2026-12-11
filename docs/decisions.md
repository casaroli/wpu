# Decision log

Every agreed decision, with its reasoning. New decisions are appended. A decision
that is replaced is marked *superseded* and points to its replacement; it is
never deleted. Details live in the linked documents.

Status values: **agreed**, **proposed** (awaiting agreement),
**open**.

## Project and scope

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-001 | 2026-12-11 | Goal: a **WPU** that executes WebAssembly natively in FPGA fabric and **isolates mutually untrusted modules in hardware** (multi-tenancy). Isolation is the differentiator; raw speed is not the main argument | agreed | No existing native Wasm core does multi-tenant isolation (`research/prior-art.md`). Jazelle/picoJava history: direct bytecode execution alone loses to JITs |
| D-002 | 2026-12-11 | Develop and demonstrate on the **Ultra96-v2** first, keeping the design **portable** so it can move to another board later | agreed | `prototype-plan.md` §3 |
| D-003 | 2026-12-11 | **Demo target (M4):** 6–8 different modules in hardware contexts at once. Well-behaved ones give correct results; `evil_*` modules are stopped by hardware (OOB memory, endless loop via fuel, denied import, wrong `call_indirect` type) without affecting their neighbours. Live status table, plus comparison with Wasm3/WAMR/Wasmtime on the A53 | agreed | `prototype-plan.md` §1 |
| D-004 | 2026-12-11 | **Next board: Kria KR260** (decided 2026-12-11; was open). Earlier candidates: Candidates: Kria **KV260/KR260** (recommended: same PS + PYNQ, about a day to port, 1.7× LUTs, URAM, 4 GB DDR), ZCU104 (3.3× LUTs), Alveo (PCIe/HBM, later). Memory (from the Vivado `kr260_som` 1.1 board preset): **4 GB DDR4-2400, 64-bit, non-ECC, on the PS DDR controller** (Ultra96: 2 GB LPDDR4-2133, 32-bit, also on the PS). No PL-attached DRAM, so the PL reaches DDR through the PS AXI ports (HP/HPC), as on the Ultra96. The A53 cores are not in the data path, but the DDR is shared with them. PL on-chip memory: 64 URAM (≈2.25 MB) + 144 BRAM36 (≈0.6 MB) | **agreed** | **Licensing (tested 2026-12-11):** ZU3EG, K26 and ZU7EV all synthesize with **no license** (free Vivado ML Standard). A full **K26 bitstream was also generated with no license** (Vivado reports "Got license for feature 'Implementation' and/or device 'xck26'" with no license file). So no license is needed for Ultra96, Kria or ZCU104. **KR260 product page (amd.com, checked 2026-12-11):** "What's Inside" lists only a 12 V 36 W power supply with regional plugs, a USB-A to micro-B cable (UART), an Ethernet cable, and a microSD card with SD adapter. The page mentions **no license or voucher**. The kit itself is SOM + carrier card + active cooling. **$349 MSRP, part SK-KR260-G, lead time 26 weeks** (plan ahead). No voucher is needed anyway (see the test results). By contrast, the **Ultra96-v2 kit includes a voucher** (SDSoC / Vivado Design Edition, node- and device-locked to the ZU3EG), which is where our `~/.Xilinx/Xilinx.lic` comes from (`ap_sdsoc`, `board_vivado_design_edition`). AMD's licensing changes from 2026.1 (BASIC/PRO/ENTERPRISE/GOLD tiers) don't affect our 2025.1 install. Alveo U55C/V80 parts are not installed and likely need a paid (Enterprise) license: check before buying. The existing `~/.Xilinx/Xilinx.lic` is a node-locked Design Edition voucher (updates to 2026.08, plus video/MIPI IP), and nothing depends on it |

## Execution model and converter (`converter.md`)

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-005 | 2026-12-11 | **Predecode on the trusted side** (option C): the converter validates and rewrites each Wasm instruction into a fixed-format WPU instruction, with branch targets and stack adjustments resolved. Not a translation to another ISA. Raw-bytes options A/B are kept on record | agreed | Simpler and faster hardware, no skip-walk, no LEB128 in hardware; validation is required anyway |
| D-006 | 2026-12-11 | **Strict 1:1 in v0** (except `block`/`loop`/`end`, which have no run-time effect and are dropped, and dead code). **Instruction fusion later (M5)**; the encoding reserves room for it, fused ops carry their Wasm instruction count, and fusion is off in debug builds | agreed | Exact fuel/trap/PC mapping; measure before optimizing |
| D-007 | 2026-12-11 | **Encoding:** every instruction has a **full form** (64-bit; 128-bit for `i64.const`). Common ones also have **compact forms** (32-bit, maybe 16-bit later). The length is in the leading bits. The **converter chooses per instruction** (no per-region modes). The hardware fetches aligned 64-bit chunks; an **expander** turns compact forms into full ones. The expander can be omitted by a build parameter, advertised by a capability register. Full forms are implemented first (M2) | agreed | Optional compression, the converter's choice, per instruction rather than as a mode. Reasons: forward-branch relaxation, loop alignment, debugging, measurement |
| D-008 | 2026-12-11 | **The converter is untrusted.** The hardware must be safe with *any* image. Only a small **manager** (region allocation, descriptors, capabilities, host calls) plus the hardware are trusted for isolation. The converter can run anywhere; image signing is optional, later | agreed | The hardware enforces, so even the converter need not be trusted. The parser/validator is the biggest and most bug-prone component |
| D-009 | 2026-12-11 | Hardware checks at run time: illegal opcode, code bounds, **stack overflow and underflow on every push/pop**, local index, function/table index, `call_indirect` type ID, linear-memory bounds, import capability, call depth, fuel. Return addresses are on a hardware-only call stack | agreed | **Supersedes** the earlier proposal of one stack check per call using the converter's `max_stack` (that trusted the converter) |
| D-010 | 2026-12-11 | Converter / manager / reference model language: **Python first**, **Rust later** | agreed | Runs on PYNQ, shares the test harness; Rust for speed and for embedding in host runtimes |
| D-011 | 2026-12-11 | **Our own validator** (it must compute stack heights anyway), cross-checked against `wasm-tools validate` during development | agreed | |
| D-012 | 2026-12-11 | **Feature profile v0:** wasm32 MVP integer subset (no float, SIMD, bulk memory, reference types, multi-value, threads, GC, exceptions, tail calls, memory64). Unsupported modules are rejected with a clear message | agreed | `converter.md` §8 |
| D-013 | 2026-12-11 | **Bit layouts and opcode map defined** (`isa.md`, source of truth `sw/wpu/isa.py`): length code in bits [1:0] (size = 16 << len: 16/32/64/128 bits); full form = `class[5:2] op[11:6] K[15:12] A[31:16] B[63:32]`; `I64_CONST` = 128 bits with imm64 in [127:64]; PC = byte offset in the code region, 4-byte alignment; 7 classes (CTRL, VAR, LOAD, STORE, CMP, ALU, CONV), 8 reserved for floats/fusion/extensions; integer `op` bits decode width/sign/size directly. **Compact form (M5):** same 10-bit opcode + a 20-bit field, so the compact "subset" is every opcode whose operand fits: **measured ≈94 % of instructions** on the demo programs; size vs Wasm ≈2× compact, ≈3.5–4× full | **proposed** (implemented in M1, awaiting review) | Was open. Frequencies measured on fib/crc32/sort/sha256 -O2: LOCAL_GET 28 %, I32_CONST 17 %, I32_ADD 13 %, LOCAL_SET 9 %, LOCAL_TEE 8 % of retired instructions |

### Added while implementing M1 (2026-12-11)

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-031 | 2026-12-11 | Branches carry **`keep` (K) and `drop` (A) relative to `sp`** instead of a frame-relative target height. Taken branch: move the top `keep` values down by `drop` slots. `keep = drop = 0` is the plain jump. `BR_TABLE` entries are BR-format words that follow the instruction | **proposed** | Needs no frame-base arithmetic in hardware; equally checkable (underflow check on the dropped range) |
| D-032 | 2026-12-11 | **`ENTER` landing pads instead of a run-time function table.** Every function starts with `ENTER params, locals, results`; `CALL`/`CALL_INDIRECT` trap `BAD_CALL_TARGET` unless the target is an `ENTER`; executing `ENTER` in sequence traps. Indirect-table entries hold `(entry pc, type ID)` directly. Frames are `fp`/`nloc`/`sp`; the hardware call stack holds `(return pc, fp, nloc)`; underflow is checked against the **frame's** operand base `fp + nloc` | **proposed** | A direct call needs no table lookup (`converter.md` §3), the callee's frame shape arrives with its first fetch, and a forged call target can't land mid-function (like CET `ENDBR`). Replaces the descriptor's `ftab_base/ftab_len` and the `FUNC_OOB` trap |
| D-033 | 2026-12-11 | The manager applies **element segments, then data segments, then the start function** at instantiation, bounds-checked (Wasm 2.0 semantics: out of range → instantiation trap). The image carries element segments; the table starts all-null | **proposed** | Found by fuzzing: the converter had rejected such modules. Matches Wasmtime |
| D-034 | 2026-12-11 | **Trap codes** (`isa.md` §5): adds `INDIRECT_NULL` (uninitialized table entry), `GLOBAL_OOB`, `BAD_CALL_TARGET` (replaces `FUNC_OOB`); `CODE_OOB` also covers misaligned PCs | **proposed** | Wasm distinguishes null from out-of-range table entries; globals need an index check like locals |
| D-035 | 2026-12-11 | **Verification set for the converter + model (M1):** Wasmtime differential tests (every operator on edge/random values, control flow, calls, host calls, real C programs), the **official spec test suite** (pinned commit, all 259 core files via `wasm-tools json-from-wast`, zero failures, a pass-count floor: 4,317 assertions), and **`wasm-tools smith` differential fuzzing** (integer-only modules). A **permissive converter mode, for tests only**, turns functions with unsupported features into trapping stubs so spec files that mix floats with integer code still test the integer code; the runner detects at run time when a call reaches a stub, skips only that assertion, and invalidates the instance only if the call may have written state (call-graph analysis) | **proposed** | The fuzzer found two real bugs the hand-written tests missed (return arity of `br` to the function label; element segments out of range) |

## Memory system and isolation (`prototype-plan.md` §2)

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-014 | 2026-12-11 | **Code, operand stacks and call stacks on-chip** (BRAM). **Linear memories in PS DDR** via the **AXI HP ports** (PL as AXI master), with a **small cache per core**. **Context switching hides DDR latency.** v0 may start with a BRAM linear-memory pool before moving to DDR in M5 | agreed | The ZU3EG has no URAM and only 216 BRAM36 |
| D-015 | 2026-12-11 | DDR regions: `pynq.allocate()` (CMA, 128 MB on the board) during development; later a **device-tree `reserved-memory` carve-out** that Linux never uses | agreed | |
| D-016 | 2026-12-11 | **Defence in depth:** configure the Zynq US+ **XMPU** (memory protection unit in front of DDR) and/or the **SMMU** on the HP ports so the PL can only reach the WPU carve-out, even if the WPU has a bug | agreed (details **to verify** for Ultra96/PYNQ) | A PL master can otherwise reach any DDR address, including the Linux kernel's memory |
| D-023 | 2026-12-11 | **Every cross-tenant boundary is enforced in the datapath** (bounds-checked linear memory, protected descriptors and call stacks, capability-checked imports, fuel/preemption, typed indirect calls, generation IDs, zeroization on reuse) | agreed | `prototype-plan.md` §2.4 |

## Debugging, record/replay (`debugging.md`)

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-017 | 2026-12-11 | **Debug support is designed in now:** `HALTED` state, single-step via fuel, `BRK` opcode (full and compact), hardware PC breakpoints and data watchpoints tagged by context, host access to all context state, optional trace buffer, per-context counters | agreed | Cheap if designed in, painful to bolt on |
| D-018 | 2026-12-11 | **Debug is a per-context capability** granted by the manager; debug writes are bounds-checked; debug support can be compiled out of production builds | agreed | Debugging must not bypass isolation |
| D-019 | 2026-12-11 | **Determinism rule (architecture):** an instruction's result depends only on the context's own state and host-call responses, never on timing, scheduling or other tenants. **All outside input arrives through the logged host-call path**, including host writes into linear memory and `memory.grow` results | agreed | Enables record/replay |
| D-020 | 2026-12-11 | **Reverse stepping via record/replay:** periodic checkpoints + host-call log + replay to instruction N−k (64-bit retired counter, stop-at-count via fuel). **Dirty-page bits** on linear memory for cheap snapshots (M5). A hardware undo log is **not planned** unless replay is too slow | agreed | Also gives production record/replay and snapshot/migrate |
| D-021 | 2026-12-11 | Remote/source-level debugging through a **GDB remote-protocol stub** on the host, using DWARF from `.wasm` | agreed (client support in LLDB/GDB **to check**) | WAMR does this with LLDB + Wasm extensions |
| D-022 | 2026-12-11 | The converter emits a **PC → Wasm-offset map** in every image; debug images use **full forms only, no fusion** | agreed | Traps, debugging, source mapping |
| D-024 | 2026-12-11 | **Lockstep commit-log comparison** between RTL and the Python reference model (one line per retired instruction) is the primary hardware-verification tool | agreed | |

## Tools and process

| ID | Date | Decision | Status | Why / notes |
|---|---|---|---|---|
| D-025 | 2026-12-11 | **Toolchain policy: latest stable releases.** Use apt only when it is current; otherwise official vendor apt repos or source builds into `/usr/local` | agreed | Not old versions just because apt has them: quality and speed. `toolchain.md` |
| D-026 | 2026-12-11 | Tools: Vivado/Vitis 2025.1 (synthesis, xsim, ILA) **plus** Verilator (fast simulation, lint), cocotb (Python testbenches), Yosys + SymbiYosys + Yices/Bitwuzla/Z3 (formal proofs of isolation), clang/wasm-ld (C → wasm32), wabt + wasm-tools, wasmtime (reference engine). Icarus Verilog dropped | agreed | Vivado covers the hardware flow; the extras add speed (Verilator), Python tests (cocotb; xsim lacks VPI), formal proofs (no formal in Vivado) and the Wasm side |
| D-027 | 2026-12-11 | Python dependencies live in a **project venv** (`.venv`, git-ignored), pinned in `requirements.txt` | agreed | |
| D-028 | 2026-12-11 | Everything is **saved in this repo and committed to `main`**; no remote | agreed | |
| D-029 | 2026-12-11 | Board access over the USB-gadget network: **`ssh xilinx@192.168.3.1`** (key auth). Board rules: **never unbind/rebind the USB gadget UDC; power-cycle instead**; set the clock after each boot (no RTC); recover hangs with xsdb `rst -por`; ModemManager ignores the JTAG/UART pod (udev rule) | agreed | `hardware/ultra96-v2.md` |
| D-030 | 2026-12-11 | Load hardware through **PYNQ Overlays** (`.bit` + `.hwh`) during development; JTAG/ILA for hardware debugging | agreed | No Linux rebuild per hardware change |

## Open items to check (not decisions yet)

- XMPU/SMMU configuration for PL masters on Ultra96 under PYNQ (D-016).
- Upstream LLDB/GDB support for Wasm targets and reverse execution (D-021, D-020).
- Name: "WPU" is also used by Kim et al., ASP-DAC 2026. Fine internally; check before any public use.
- Review the M1 proposals D-013 and D-031 to D-035.
