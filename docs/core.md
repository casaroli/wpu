# The WPU core: the hardware in detail

*Built up over M2 (core v0), M3 (on the board), M4 (eight contexts), M5 (fast path)
and R1 (DDR, floats, code in DDR, swapping support). An overview with diagrams is
in [r1.md](r1.md).*

`rtl/core/wpu_core.sv`: one multi-cycle core shared by **NCTX hardware contexts**
(8 on the board), full-form instructions, profile v1 (integers and floats). It executes WPU images
(`isa.md`) exactly like the reference model `sw/wpu/model.py`: same state, the same
checks in the same order, the same trap codes. It is verified against the model in
lockstep, one commit-log line per retired instruction (D-024), with every context's
log compared to that context's own model.

M5 added a fast path (§2): cached top of stack and fetch-ahead, about 2.7 cycles per
instruction; with later work, about 1.2 at -O2. Linear memory and code moved to DDR
in R1 (§1.1). Not built: compact forms and fusion ([roadmap.md](roadmap.md) §3).

| File | What |
|---|---|
| `rtl/core/wpu_isa_pkg.sv` | Opcodes, classes and trap codes; **generated** from `sw/wpu/isa.py` by `tools/gen_isa_sv.py` (`--check` in the tests) |
| `rtl/core/wpu_ram2.sv` | True dual-port RAM: port A for the core, port B for the host and the fill engine (infers BRAM) |
| `rtl/core/wpu_core.sv` | The core: context banks, scheduler, control FSM, datapath, fence, debug units, host port, commit log |
| `rtl/core/wpu_core_props.svh` | Formal properties (included under `FORMAL`) |
| `formal/` | SymbiYosys setup: `wpu_core.sby`, a RAM with free read data; `make formal` |
| `rtl/shell/axi/axil_wpu.sv` | Board shell (M3): the core behind an AXI4-Lite slave |
| `boards/ultra96v2/wpu/` | Ultra96-v2 overlay: Verilog wrapper for IP Integrator, Vivado build script |
| `sw/wpu/device.py` | The manager: `Wpu` (pools, allocator, debug units), `Device` (one context: load, call, host calls), `Session` (checkpoints, reverse stepping), `Program`, `run_parallel`, the replayer |
| `sw/wpu/tenants.py` | The M4 isolation scenario (eight tenants at once), shared by tests, board test and notebook |
| `tests/rtl/wpu_core_tb.sv`, `wpu_shell_tb.sv` | Simulation tops: the core, or the shell with the board's sizes |
| `tests/common/simcore.py` | `PortSim` (the manager on the core's port in cocotb), `TraceDemux`, `run_jobs` |
| `tests/rtl/test_core.py`, `test_shell.py` | cocotb tests (core lockstep on 8 contexts; the board manager through AXI) |
| `tools/board/wpu_board.py`, `notebooks/wpu_m4.ipynb` | Board test and demo notebook (`tools/gen_m4_notebook.py` writes it) |

## 1. Structure

**Pools.** Each kind of memory is one RAM, a *pool*, shared by all contexts:

| Pool | Width | Size (parameter) | Region of context c | Bounded by |
|---|---|---|---|---|
| code (**in DDR**, §1.1) | 32 | 2^`CODE_AW`-byte area at the top of the DDR window | `code_base` .. +`code_len` | `code_len` |
| operand stack (params, locals, operands) | 64 | 2^`STACK_AW` slots | `stack_base` .. +`stack_limit` | `stack_limit` |
| call stack `{nloc, fp, return pc}` | 64 | 2^`CSTACK_AW` entries | `cstack_base` .. | `cstack_limit` |
| globals | 64 | 2^`GLOBALS_AW` | `globals_base` .. | `n_globals` |
| indirect-call table `{type id, entry pc}` | 64 | 2^`TABLE_AW` | `table_base` .. | `table_len` |
| linear memory (**in DDR**, §1.1) | 32 | the DDR window below the code area | `mem_base` .. | `mem_bytes` |

**Contexts.** Each context has an *architectural-state bank* (`pc, sp, fp, nloc,
csp, retired, fuel`, trap, host-call mailbox, signature, ...) and a *descriptor
bank* (bases and limits above, import capabilities, the debug bit). Both are
NCTX-entry LUT RAMs; the host writes descriptors, the core never does. The running
context's copies (`a`, `d`) sit in flip-flops. Per context there are also
flip-flops for its state, how it resumes, a halt request and its generation.

**Switch (one cycle, `U_SWITCH`).** The core saves `a` into the old context's bank
and loads the next context's state together with its descriptor **sanitized**
(every limit clamped to pool − base), so a bad descriptor never reaches the
datapath.

**Scheduler.** Round-robin over RUNNING contexts. A context leaves the core when it
stops (DONE, TRAPPED, HOSTCALL, HALTED, PREEMPTED), when a wait blocks (WAITING, R2)
or after `QUANTUM` instructions (default 64; the managers set 256) if another context
is RUNNING. Since VERSION 10 (D-081) a slice also ends, if another context is RUNNING
and QUANTUM is not 0, after an atomic read-modify-write or compare-exchange that
leaves memory unchanged (a failed compare-exchange; musl's spin hint, a
compare-exchange of 0 with 0): the thread waits for another, which cannot run while
it keeps the core. With one RUNNING context there is no switch. A WAITING context is
never scheduled.

**Fence.** The datapath computes *offsets* inside the region. Every port-A access
is enabled only if `offset < limit` and goes to `base + offset`. The instruction
checks (the model's traps) come first, so the fence never blocks anything in a
correct core; it is the second, independent layer, and the property the formal
proof covers (§5). The FENCE counter counts blocked accesses; in simulation a
block is an `$error` (`ESCAPE ...`).

### 1.1 Linear memory in DDR (R1, D-061)

Linear memory is a window of DDR (`DDR_BASE`, `DDR_SIZE`, set once by the manager;
2^`MEM_AW` bytes at most) behind a cache in block RAM, `wpu_mcache.sv`. The code
area is the window's top 2^`CODE_AW` bytes; the top is the end of the buffer the
manager gives (`DDR_SIZE`), not of 2^`MEM_AW`, so one bitstream works with whatever
contiguous buffer the kernel can give (D-069; `MEM_MAX` reads what is left below the
code area). `CODE_OFF` can move the code area anywhere in the window; a linear-memory
region may then also lie above it, never across it (`mem_lim`, formal `p2_mem`). The
window registers are locked while any context runs, so the window never changes under
a descriptor the core already checked. The host port shows 128 MiB of the window, from PORT_BASE (D-072), so `MEM_AW` ≤ 28 (256 MiB).

- **Cache:** direct-mapped, 2^`CACHE_AW` lines of 64 bytes (board: 1024 lines,
  64 KiB), physically tagged by the offset in the window, four 32-bit data banks.
  **Write-through** with no allocation on a write miss; a merging write buffer of
  four 16-byte beats. DDR is therefore current as soon as the buffer drains
  (`MCACHE.idle`).
- **Timing:** the core's port is unchanged: a word the cycle after the request. A
  hit keeps that. A read miss waits for the write buffer to drain, then reads the
  line (one 4-beat INCR burst). A request the cache cannot take this cycle (a fill
  or the host has it, the write buffer is full) waits too. Meanwhile `a_stall`
  **freezes the core's state machine** and **disables the core's other RAM ports**,
  so their outputs keep what the frozen state uses (U_X executes from `code_rdata`
  while it fetches the next words; found by the corpus replay, where fetching again
  replaced the next instruction). The cycle repeats, requests included, when the
  cache lets go.
- **Host and fill engine** go through the same cache, on a second port with lower
  priority (FILL: one word per two cycles), so every access is coherent. The host
  map is unchanged: linear memory at `0x800_0000`.
- **Window = second barrier inside the PL:** the AXI master (`m_axi`, to
  S_AXI_HP0_FPD on the board) addresses only `[DDR_BASE, DDR_BASE + DDR_SIZE)`. A
  request outside it reads zero, drops the write and counts in `MCACHE.err`.
  `DDR_SIZE` resets to 0, so nothing reaches DDR before the manager sets the window.
  The formal proof covers it (`p_axi_ar`, `p_axi_w`). XMPU/SMMU would be a third
  barrier outside the PL (D-016, open).
- **Cost:** about 1 % more cycles on the perf programs (1.259 against 1.257 cycles
  per instruction), with 4–24-cycle DDR latency in simulation.

**Code in DDR (R1, D-067).** The code area is the top 2^`CODE_AW` bytes of the
window (board: 8 MiB of 128 MiB). Linear memory is the rest: the core clamps every
memory region below the code area (`MEM_MAX` = window − code area), so no tenant can
write code, its own or another's (formal: `p2_mem`). `wpu_icache.sv`:

- **Cache:** direct-mapped, 2^`IC_AW` lines of 64 bytes (board: 1,024 lines,
  64 KiB), read-only, tagged by the line's place in the code area. Even and odd
  32-bit banks, each with its own tags: a fetch reads two words, which may lie in two
  lines (the last word of one and the first of the next).
- **Timing:** as before, the words arrive the cycle after the fetch. A miss holds the
  core with the same freeze as the data cache. Each cache takes requests only while
  the other one does not hold the core, and keeps its output until its next request,
  so the core finds its words whichever cache held it last. A fill is one 4-beat
  burst, written into the banks two words per cycle, then the request is read again.
- **AXI:** both caches share the read channel (`wpu_rd_arb`: whoever raises `arvalid`
  first keeps the channel until its last beat). A fill starts only once the data
  cache has no write outstanding (`drained`), so code written through the host port
  is in DDR before it is read. The instruction cache addresses only lines of the
  code area inside the window (formal: `p_ic_ar`).
- **Host port:** the code region (`0x100_0000`) still works. A write goes through the
  data cache to DDR, then drops the line from the instruction cache (never during a
  fill, which could bring the old words back). `MCACHE` = 1 invalidates both caches;
  `ICACHE` and `IC_FILLS` report its state and the lines it has read.

### 1.2 Float unit (R1, D-064)

`wpu_fpu.sv` runs the FLT class (arithmetic and comparisons; op bit 5 selects f64)
and the FCV class (conversions, trapping and saturating). U_X pops the operands and
starts the unit; U_FPU waits for it, then pushes the result. A float-to-integer
conversion of a NaN traps `BAD_CONVERSION`, and one out of range traps
`INT_OVERFLOW`.

**A build option** (`FPU`, on by default; VERSION 14, D-107). Without the unit every
FLT and FCV instruction traps `ILLEGAL_OP`, so an image with floats is still safe to
run, and the global register FEATURES (0x0F4) reads bit 0 as 0. The manager then
refuses an image whose header says that it has float instructions, and the converter
makes one with software floats instead (D-108, `converter.md` §3).

- **Rounding:** round to nearest even, with subnormals. Results round once,
  straight to their own format, so f32 never rounds twice.
- **NaNs:** every arithmetic result that is a NaN is the canonical NaN; abs, neg
  and copysign keep the bits. This is the same rule as `sw/wpu/flt.py`, the model's
  reference.
- **One of each:** all operations share one 64-bit shifter, one leading-zero count, one
  adder and one comparator. Only one operation runs at a time, so they never compete
  for them, and the unit is a third of the size of the first one, which had these per
  operation ([benchmarks.md](benchmarks.md), "a smaller float unit").
- **Steps**, each one registered:
  1. compare the magnitudes, then unpack;
  2. dispatch: special values, comparisons, min/max and abs/neg/copysign finish here;
  3. the operation:
     - add: align the smaller operand, add;
     - multiply: 53×53 on DSPs, a 4-cycle pipeline like the integer multiplier;
     - divide and square root: subtract, one bit per cycle, 54 bits for f64 and 25 for f32;
     - to an integer, ceil/floor/trunc/nearest: shift the fraction out, negate or round;
  4. count the leading zeros, shift, round and pack. Subnormal results are shifted less
     far; subnormal operands of a multiply, divide or square root are normalised by the
     same shifter first.
- **Latency:** 8–10 cycles for add and multiply, about 62 for an f64 divide or square
  root and 33 for f32, 4 for what finishes at dispatch, 7–8 for conversions and rounding
  to an integral value. A float operation through the manager costs about 15,000 cycles.
- **Tests:** `tests/rtl/test_fpu.py` compares the unit with `flt.py`, bit for bit
  and traps included (special values, random bit patterns, close operands), and with
  the floats of the machine it runs on, at millions of cases a minute
  (`tests/rtl/fpu_native.cpp`, `FPU_M`; 270 M cases on 25 Dec 2026, none wrong; 21
  deliberate faults in the unit all caught). The formal proof uses a stub with free outputs (`formal/wpu_fpu_stub.sv`):
  isolation must hold whatever the unit answers.

## 2. Execution (M5 fast path and pipeline)

Three stages: F fetch, D decode, X execute. For straight-line code they overlap:
while X executes instruction *i*, it also decodes *i+1* (fetched in the previous
cycle) and fetches *i+2*, so **a simple instruction takes one cycle**.

```
F   fetch pc: both words of the instruction in one cycle (code cache = even and odd
    32-bit banks). Checks: breakpoint, alignment, code_len -> CODE_OOB
D   decode: length code, opcode, 128-bit form -> ILLEGAL_OP / CODE_OOB; fuel (FUEL);
    index and capability checks (LOCAL_OOB, GLOBAL_OOB, IMPORT_DENIED); BRK,
    UNREACHABLE, HOSTCALL stop here. Reads the operand for X: the local of
    LOCAL_GET, else stack[sp-2]; the global of GLOBAL_GET. Fetches the next
    instruction. (F2/D2: the imm64 of I64_CONST.)
X   execute: pops (underflow), the ALU/compare/convert result, at most one stack or
    global write, the new tos and sp; retire. Then, in the same cycle:
    - pipeline: if i continues in sequence and i+1 passes every check D would make,
      decode i+1, read its operand, fetch i+2, and stay in X;
    - else i+1 (or a branch target, fetched now) goes through D.
```

**Pipeline conditions.** X decodes *i+1* itself only when *i* completes in X and
does not branch, and *i+1* is a valid 64-bit instruction inside the code region,
has no breakpoint, will still have fuel, passes its local/global index check, and
is not BRK, UNREACHABLE, ENTER or HOSTCALL. Otherwise *i+1* takes the D cycle, with
its words kept in `dl_w`, and D makes the checks in the model's order. So every
trap and stop happens exactly where it did before. A taken branch costs one cycle
more (its target goes through D).

**Stack ports.** X writes the stack (port B; the host waits for a cycle without a
core write) while the decode of *i+1* reads it (port A). If the read hits the slot
being written (e.g. `local.set $x` then `local.get $x`), the written value is
forwarded (`fw_v`, `fw_d`). The next instruction cannot read a global in the cycle
its predecessor writes one (one globals port): that pair goes through D.

**Top-of-stack cache.** `tos` holds a copy of `stack[sp-1]` whenever the frame
has operands. The stack RAM is always complete: every push writes through. So host
reads, context switches and the debugger see the same stack as before. Slow paths
that move values (calls, returns, branches with keep/drop, stores, host-call
completion) and every context load end with a reload of `tos` (TR, TRW).

**Simple instructions** finish in X: ALU, compare and convert (except mul and
div/rem), local/global get/set/tee, constants, drop, nop, br and br_if without
keep/drop, memory.size. In the pipeline they cost **1 cycle**; after D, 2. A
fetch-ahead is skipped, costing a U_F cycle, when the target is unaligned or outside
the code (the trap then comes from F). If the next instruction has a breakpoint, D
stops at it.

**Slow paths** leave X for their own states:

| | States after D | Cycles, with D |
|---|---|---|
| load or store within one 32-bit word | X, LW or SW | 2 (3 when the next instruction goes through D) |
| load (2–3 words) | X, MR ×(words+1), F | 6–7 |
| store (2–3 words) | X, MW ×words, TR, TRW, F | 7–8 |
| mul | X, MUL ×5, F | 8 |
| div/rem | X, DIV ×65, F | 68 |
| select | X, SEL, F | 4 |
| call, call_indirect | X, (CI, CIW,) CF1, CZ ×locals, D | 3 + locals (+2) |
| return, one result | X, RET1, D | 3 |
| return, no result | X, RET1, RET2, D | 4 |
| return, more results (not in profile v0), or to the host | X, MVR/MVW ×results, MVDONE, RETPOP, RETW, TR, TRW, F | 8 + 2·results |
| br with keep/drop, br_table | X, (BT1, BT2,) MV…, TR, TRW, F | 8+ |

Memory is accessed by 32-bit words: an access needs 1–3 words (3 only for an
unaligned 8-byte access), and the store byte enables come from the address. An
access within one word (any aligned access up to 4 bytes) starts in X: the load's
value or the store's write and its tos reload (`stack[sp-3]`, on the other stack
port) complete in LW/SW. LW and SW decode the next instruction (already fetched,
kept in `dl_w`) under the same conditions as X and continue in X; else it goes to D.
A store starts in X only when X cannot trap.

**Calls** fetch the target's ENTER in X (direct) or CIW (indirect), when it is
aligned and inside the code; else CF0 traps BAD_CALL_TARGET as before. CF1 makes the
checks in the model's order and, only if all pass, pushes the frame on the call
stack in the same cycle; CZ zeroes one local per cycle and the last step fetches the
body. **Returns** with at most one result to a caller frame: X writes the result
(it is `tos`) to `fp` and reads the call-stack entry; RET1 pops the frame and
fetches the return pc; with no result RET2 reloads `tos` from the caller's stack. A
return to the host (end of INVOKE) takes the general path.

**Commit record.** Retire captures the commit (pc, opcode, sp, tos, store) and
folds it into the signature, and writes it to the trace log, one cycle later. A
context saved in that cycle is saved with the folded signature (`sig_f`).

The checks happen in the model's order. A failed pop leaves sp where the model's
one-value-at-a-time pops leave it (the frame base). Measured (`perf` test, one
context): **2.66 cycles per instruction** over the demo programs, from 2.05
(fib_iter -O2) to 3.42 (fib_iter -O0) without the pipeline; **1.86 with it**, from
1.10 (fib_iter -O2) and 1.21 (sha256 -O2) to 2.81 (fib_iter -O0); **1.52 with the
one-word loads and stores**, from 1.10 (fib_iter -O2) to 2.52 (fib_iter -O0). M4
needed about 10.8. Fast calls and returns: **1.41**, fib_rec -O2 1.23 (from 1.66). Loads and stores
continuing in the pipeline: **1.26**, sha256 -O2 1.06, sha256 -O0 1.22.

## 3. Host port and register map (VERSION 16)

A 32-bit request/acknowledge bus. The host holds `h_valid` until `h_ready`; on the
board the AXI-Lite shell wraps it (M3). Address bits [27:24] select the region:

| Address | Region |
|---|---|
| `0x000_0000` | registers (below) |
| `0x100_0000` | code area (32-bit words; DDR, through the data cache, §1.1) |
| `0x200_0000` | operand-stack pool (slot i at 8·i, low word first) |
| `0x300_0000` | call-stack pool |
| `0x400_0000` | globals pool |
| `0x500_0000` | table pool (`{16'b0, type_id[15:0], entry_pc[31:0]}`; null = pc `0xFFFFFFFF`; a context's gates after its table, below) |
| `0x800_0000`–`0xFFF_FFFF` | linear memory: 128 MiB of the DDR window from PORT_BASE, through the cache; bytes; 32-bit little-endian words |

Pool addresses are **physical**: the manager adds the context's base
(`Device.CODE` ... `Device.MEM` point at its regions). The core's port A and the
host's port B are separate RAM ports, so the host can read and write pools while
contexts run; keeping to regions of stopped contexts is the manager's job. Since
VERSION 11 nothing of the host's waits for a FILL: pool accesses never did need to
(their ports are their own), and a linear-memory or code access takes the cache's
port between two of the fill's words.

**Global registers** (`0x000`–`0xFFF`):

| Offset | Register | | Offset | Register |
|---|---|---|---|---|
| 0x000 | ID `0x57505531` ("WPU1") | | 0x030 | QUANTUM (instructions per slice, rw) |
| 0x004 | VERSION (16 = the link between two cores, D-114; 15 = copy, fill and lent lists, D-106, D-110; 14 = FEATURES, D-107; 13 = calls through gates, D-105; 12 = the save engine and PORT_DOM, D-093; 11 = domains and the core's slots, D-089, D-092; 10 = R2 complete: PARK, grow by region, the notify filter, D-081; 9 = atomics, WAITING, wait/notify, D-075, D-076; 8 = R1) | | 0x034 | CUR (context in the core) |
| 0x008 | NCTX | | 0x038/03C | STATES0/1: 4 bits per context |
| 0x00C | BUILD (git hash of the bitstream) | | 0x040 | FENCE (accesses the fence blocked; must stay 0) |
| 0x010–0x024 | CODE/STACK/CSTACK/GLOBALS/TABLE/MEM_MAX (pool sizes; MEM_MAX: DDR window below the code area) | | 0x044 | SWITCHES |
| 0x028/02C | CYCLES lo/hi | | 0x048 | FILL_BUSY (bytes left, of every context's fill) |
| | | | 0x04C | NDBG: breakpoints [15:0], watchpoints [31:16] |
| 0x050 | DDR_BASE (physical, 64-byte aligned, rw) | | 0x054 | DDR_SIZE (bytes, rw; 0 = no DDR) |
| 0x058 | MCACHE: read [0] idle (no write buffered, no invalidate pending), [31:16] AXI errors; write [0] = invalidate both caches; with [1] (VERSION 11) only if slots are off or the slot's domain, [7:4], is running | | 0x05C | MEM_WIN (2^`MEM_AW`) |
| 0x060 | ICACHE: read [0] idle, [31:16] AXI errors | | 0x064 | IC_FILLS (lines read from DDR) |
| 0x068 | IRQ_EN: bit c enables context c's stop interrupt (rw) | | 0x06C | IRQ_PEND: bit c set when context c stops for the host (o_run falls: it leaves RUNNING, except into a wait without a timeout); write 1s to clear |
| 0x070 | CODE_OFF: the code area's offset in the window (rw, 64-byte aligned; set to the window's top by a DDR_SIZE write) | | 0x074 | PORT_BASE: where the host port's linear-memory region starts in the window (rw, 64-byte aligned, reset 0) |
| 0x078 | SWAIT: bit c = context c's notifies also stop to the host when waiters may be left, on any address (the manager's fallback when the filter is full, D-076; rw, reset 0) | | 0x07C | NKW: kept-wait addresses in the notify filter (8) |
| 0x080 + 4·i | KW i (i < NKW): the notify filter (VERSION 10): bit 0 valid, [MEM_AW-1:2] a physical address in the window (as WAIT_PA) where the manager keeps waits; rw, reset 0 | | | |
| 0x0C0 | SLOTS (VERSION 11): write [0] on (1: the grid starts, the switch first) or off; read [0] on, [1] the slot's domain runs (its run window, the switch done), [2] (VERSION 12) a pad whose switch is done, [7:4] the slot's domain, [11:8] its index in the schedule | | 0x0C4 | SLOT_LEN: cycles per slot (rw; taken at the next slot) |
| 0x0C8 | SLOT_PAD: the slot's last cycles, the switch's (rw; taken at the next slot) | | 0x0CC | SCHED_N: slots in a round, 1 to 16 (rw, clamped) |
| 0x0D0/0D4 | SCHED0/1: the schedule, a domain (4 bits) per slot, slot 0 in [3:0] of SCHED0 (rw; read at each slot's start) | | 0x0D8/0DC | SLOT_AT lo/hi: CYCLES at the slot's start |
| 0x0E0 | SLOT_LATE: slots that started late, the switch not done when they were due (must stay 0; write clears) | | 0x0E4 | SW_MAX: the longest switch, in cycles from the pad's start to both caches idle (write clears) |
| 0x0E8 | PORT_DOM (VERSION 12): [3:0] a domain (0 none, reset): with slots on, a host access to linear memory that would start outside that domain's run window is dropped (a read gives 0, a write is lost) and sets [8]; an access already in the cache ends; any write clears [8] | | 0x0EC | ENGINE (VERSION 12, read): [0] the save engine is busy, [7:4] its context, [31:16] copies finished (a command it ignored leaves them as they were) |
| 0x0F0 | CALLS (VERSION 13, read): the calls the core made through gates | | 0x0F4 | FEATURES (VERSION 14, read): [0] the float unit is there; [1] (VERSION 16) the core can be linked to another; [7:4] how many more cores the build has (`r4.md` §8) |
| 0x0F8 | XLINK (VERSION 16): [0] the link to the other core on (rw, reset 0); read [1] it is on: the bit is set in either core | | | |
| | DDR_BASE, DDR_SIZE, CODE_OFF ignore writes while a context is RUNNING or in the core, or a fill or the save engine runs | | | |
| 0x100 + 16·i | breakpoint i: CTRL (bit 0 enable, [11:8] context), +4 PC | | 0x180 + 16·i | watchpoint i: CTRL (bit 0 loads, bit 1 stores, [11:8] context), +4 LO, +8 HI (inclusive bytes) |

**Context registers** at `0x1000 + 0x100·c`:

| Offset | Register | | Offset | Register |
|---|---|---|---|---|
| 0x000 | CTX (= c) | | 0x050 | N_GLOBALS |
| 0x008 | STATE | | 0x054 | TABLE_LEN |
| 0x00C | TRAP | | 0x058 | MEM (bytes) |
| 0x010 | TRAP_PC | | 0x060/064 | IMPORT_CAP lo/hi |
| 0x014 | CMD (write; [31:16] = GEN for RESUME) | | 0x068–0x074 | HC_KIND, HC_IDX, HC_NARGS, HC_NRES |
| 0x018 | CTRL: bit 0 step, 1 fuel, 2 stop, 3 yield | | 0x090/094 | CYCLES lo/hi (cycles in the core) |
| 0x01C | ENTRY | | 0x098/09C | FILL_ADDR / FILL_LEN (relative to its memory) |
| 0x020–0x030 | PC, FP, NLOC, SP, CSP | | 0x0A0/0A4 | SIG lo/hi: commit signature |
| 0x034/038 | RETIRED lo/hi | | 0x0A8/0AC | STOP lo/hi |
| 0x03C/040 | FUEL lo/hi | | 0x0B0 | WAIT_PA: the wait's (or the notify's) physical address in the window |
| | | | 0x0B4 | WAIT_INFO: [0] the wait has a timeout, [12:8] waiters the core woke (HC_NOTIFY) |
| | | | 0x0B8 | HC: a host call in one read (R2): [1:0] HC_KIND, [7:2] HC_IDX, [11:8] HC_NRES, [15:12] HC_NARGS (15: read HC_NARGS), [31:16] SP (0xFFFF: read SP) |
| | | | 0x0BC | GROW (write, VERSION 10): a size in bytes for every context whose MEM_BASE is this context's, the one in the core too, where it is larger than its MEM; clamped as MEM is; in any state |
| | | | 0x0C0–0x0D4 | CODE/STACK/CSTACK/GLOBALS/TABLE/MEM_BASE |
| 0x044 | CODE_LEN | | 0x0D8 | DEBUG (the debug capability) |
| 0x048 / 0x04C | STACK_LIM / CSTACK_LIM | | 0x0DC | DBG: why it halted (low nibble 1 BRK, 2 STEP, 3 STOP, 4 HALT, 5 breakpoint, 6 watchpoint, 7 entry; high nibble the unit); since VERSION 11 0 at a host call, 4 when a HALT sent an answered one back to HOSTCALL |
| | | | 0x0E0 | GEN (generation) |
| | | | 0x0E4 | DOM (VERSION 11): the context's domain, 4 bits (reset 0); written as the other registers, while it is not RUNNING or in the core |
| | | | 0x0E8 | FILL_LEFT (VERSION 11, read): bytes left of the context's fill |
| | | | 0x0EC | IMG (VERSION 12): the context's image for the save engine, a window offset (8-byte aligned; reset 0); written as DOM |
| | | | 0x0F0 | GATES (VERSION 13): how many gates follow the context's table in the table pool, 6 bits, one for each import from import 0 on; clamped to the pool, cleared by a TABLE_BASE write |
| | | | 0x0F4 | LINK (VERSION 13): [31:16] the context's tag (rw), which gates name it by; read [0] open, [1] entered through a gate and not returned to its caller, [11:8] that caller's context |
| | | | 0x0F8 | GROUP (VERSION 16): the program's number while its threads run on both cores, 4 bits (reset 0: on one core); written as DOM. Without the link always 0 |

Writes to a context's registers (and commands other than HALT) are ignored while
it is RUNNING or in the core, or (VERSION 12) while the save engine copies it, but GROW, which the core takes in any state (it waits
out a cycle in which the core may load a context); while a context is WAITING, its
INVOKE and STATE writes are ignored too (only a notify, WAKE or PARK ends a wait);
reads always work (a running context's values are from its last switch). Every
limit is **clamped to its pool from the region's base** when written, and writing
a base clears that region's limit. STATE can only be written to READY, to HALTED
(restoring a checkpoint, then RESUME continues at PC), or to HOSTCALL (restoring a
context saved in a host call, D-072: RESUME then completes the call from HC_NRES, as
for one the core stopped in). HC_KIND/IDX/NARGS/NRES are writable for that.

**States:** READY 0, RUNNING 1, DONE 2, TRAPPED 3, HOSTCALL 4, HALTED 5, PREEMPTED 6,
WAITING 7 (R2), CALLING 8 (VERSION 13: in a call the core made itself, below).

**Commands** (write to a context's CMD):

| CMD | Effect |
|---|---|
| 1 INVOKE | Call ENTRY: the host first writes the arguments to stack slots 0..n−1 of the region, SP = n, FP = NLOC = CSP = 0. Normal call sequence with return address "host": a bad ENTRY traps `BAD_CALL_TARGET` with TRAP_PC = `0xFFFFFFFF`. Returning from the outermost frame → DONE, results in slots 0..k−1. Increments GEN. With CTRL.step (or a stop at the current RETIRED) the context halts at the entry |
| 2 RESUME | Only with the current GEN in [31:16]. From HALTED or PREEMPTED: continue (stepping over a breakpoint at PC). From HOSTCALL: the host has written the results at stack[SP..SP+HC_NRES−1]; the core pushes them (overflow-checked) and retires the HOSTCALL |
| 3 HALT | Stop after the current instruction (→ HALTED); works without the debug capability. Since VERSION 11 at once for a RUNNING context that is not in the core and not loading (→ HALTED; one RUNNING since a RESUME from HOSTCALL goes back to HOSTCALL, its results still to push, with DBG HALT: a host call proper stops with DBG 0, so the manager does not answer it twice, and a RESUME pushes the results), so the manager can stop a context outside its domain's slots |
| 4 FILL | Zero FILL_LEN bytes of the context's linear memory from FILL_ADDR (must lie within MEM), one word per cycle in the background; acknowledged at once. The manager uses it at instantiation, for `memory.grow` and when a context is released. Since VERSION 11 each context has a fill of its own: ignored while the context's own runs (FILL_LEFT ≠ 0); no context whose MEM_BASE is a filling region's is loaded meanwhile (they wait, nothing else does); with slots on a fill runs only in the run windows of the domain its context had at the FILL, so one domain's fill never holds another's (the engine takes a word of the lowest context's fill of the slot's domain) |
| 5 WAKE | Only with the current GEN in [31:16], from WAITING: the context runs on after its wait (a timeout: the manager first writes 2 over the result at stack[SP−1]; a notify the manager finishes: the result stays 0) |
| 7 SAVE, 8 LOAD | VERSION 12 (D-093). The save engine copies the context's pool regions to its image (IMG, in DDR) or back: the stack's slots 0 to SP + the larger of HC_NARGS and HC_NRES (a host call's arguments and results above SP), the call stack's 0 to CSP, all N_GLOBALS globals and TABLE_LEN table entries (and, VERSION 13, the GATES gates after them), each at most its limit, in that order, a slot as two words, low first; LOAD takes as many as the context's registers say then (the manager restores them first). One copy at a time (ENGINE), of a context that is neither RUNNING nor WAITING nor in the core, and only if the image lies in the window out of the code area (below it, or above it as linear memory may); ignored otherwise. The context is busy until the copy ends (its registers and commands are ignored). The engine goes through the memory cache's port b, after the host's accesses and before the fill's words, a word every two cycles or so; with slots on it takes words only while slots are off, in a pad once the switch is done, or in the run window of its context's domain, so it never takes another domain's time. A slot's domain starts only once no host or engine word is in the cache and the write buffer is drained |
| 6 PARK | VERSION 10. Only with the current GEN in [31:16], from WAITING, and only if a notify on the wait's address reaches the host from then on (the address in the filter, KW, or the context's SWAIT bit set): HALTED, with WAIT_PA and WAIT_INFO kept; RESUME continues after the wait, in this context or, restored, another. Decided against a notify in the same cycle (the notify waits it out), so STATE read after it says which came first: HALTED, parked; WAITING, the address is not covered; anything else, woken |

| 9 OPEN | VERSION 13. A READY or DONE context may be entered through a gate from now on, until anything else is written to its registers or its CMD |

**Calls through gates** (VERSION 13, D-105; the design is `r4.md` §7). A HOSTCALL of an
import may go to another program without the host. The caller's gate for import *i* is the
table pool's entry TABLE_BASE + TABLE_LEN + *i*, which only the host writes:

| Bits | Field |
|---|---|
| [23:0] | the callee's entry pc |
| [27:24], [30:28] | list 1 (VERSION 15): 1 + the argument with its address, 0 for none; log2 of an element's bytes |
| [47:32] | the callee's tag |
| [51:48] | the number of arguments |
| [55:52], [58:56] | list 0 (VERSION 15), as list 1 |
| [63] | valid |

- **The call.** With GATES > *i*, a valid gate, as many arguments as the HOSTCALL has (at
  most 15) and at most one result, the core looks for an **open context with the gate's
  tag and the caller's domain**. It starts that one at the gate's entry as an INVOKE
  would, the arguments in its slots 0 to n − 1 (stack limit checked), GEN + 1. The caller
  is CALLING; the callee is no longer open.
- **The return** of the callee's outermost frame, with as many results as the caller
  expects, pushes the result for the caller and retires its HOSTCALL. The callee is DONE
  and open again. Neither step raises an interrupt.
- **Whatever does not fit is an ordinary host call:** no gate, no such context, one that is
  in use or shut. The caller stops in HOSTCALL, as if there were no gates.
- **The callee stops otherwise** (a host call of its own, a trap, HALT): the caller becomes
  an ordinary HOSTCALL one cycle later. The callee stays entered (LINK [1]); when it
  returns after that, it stops in DONE. HALT of a CALLING context turns it into HOSTCALL at
  once, and its callee runs on, on its own.
- **Lists** (VERSION 15, D-110). The argument after a list's address is its length in
  elements. The core works out where the list ends and checks that it is in the caller's
  memory; if not, the call is the host's. It keeps start, end and the caller's memory
  base for the callee, whose `LENT_COPY` reads there while the caller is CALLING.
  Afterwards a `LENT_COPY` stops as a host call of kind 3: HC_IDX is the list, the
  operands are its three arguments, and the host does all that is left. In a context that
  was not entered through a gate every `LENT_COPY` is the host's.
- The two share one quantum, so programs that call each other get no more of the core than
  one program. A CALLING context's registers are the core's, as a RUNNING one's.
- The global register CALLS (0x0F0) counts the calls the core made.

**Two linked cores** (VERSION 16, D-114; the build option `LINK`; the design is `r4.md` §9). With
XLINK on, each core writes to memory in its own cycles of two, and the other one takes the bytes over into its
cache two cycles later. For a context with a GROUP:

- **Its writes reach DDR in one order with those of the other core,** and a miss first waits for the writes of
  the other core that were under way when it began.
- **An atomic write and `atomic.fence`** end once the other core has every write before them. A read-modify-write, a
  compare-exchange, a wait, a notify, and an atomic load or store of 8 bytes hold the link: the other core's writes
  for the same GROUP wait meanwhile.
- **A notify** wakes waiters of both cores, up to its count. If either core has some that the manager keeps, the rest
  goes to the host, as on one core.

The host's writes to linear memory, FILL and the save engine go over the link too while it is on. Before the
manager turns it on for a program, or off, the program is in no context of either core and its writes are drained.

**Domains and slots** (VERSION 11, D-089, D-092). Each context has a domain (DOM).
With SLOTS off every RUNNING context may be loaded, as before. With it on, time is cut
into slots of SLOT_LEN cycles on a grid of the core's own (SLOT_AT is the slot's
start), and the schedule (SCHED0/1, SCHED_N slots in a round) names each slot's
domain. In a slot only contexts of its domain are loaded, and only in its run
window: the slot's first SLOT_LEN − SLOT_PAD cycles. At the pad the context in the
core leaves at its next instruction (as a quantum's end); once none is loaded, both
caches are emptied (the write buffer drained, every line invalidated), and the next
slot starts when due, on its grid cycle whatever the switch took (SLOT_LATE counts
the slots whose switch was not done by then; SW_MAX holds the longest). So the
caches never hold lines of another domain, no context of another domain runs, and a
slot's start depends on no one's work, as long as SLOT_PAD covers the switch. The
switch is bounded: from the pad until both caches are idle no host access to DDR
starts (one in the cache ends), so it is the context's last instruction, at most one
host access and the walks. In the pad's last 512 cycles (SL_TAIL) no host or engine
word starts in DDR either, so one that misses has ended when the next slot is due (a
slot whose window is shorter than that has no such tail). The longest instruction is a call, which zeroes its
locals one a cycle before it can leave, at most the context's stack limit (the call
checks the frame fits first); a branch's or return's value move is at most 15 or the
function's results. So SLOT_PAD = the largest stack limit + 4,096 (the walks, 1,027
cycles, the write buffer, a miss, one host access; at most 1,864 measured) keeps
every slot on its grid; the daemon sets that (`wpu-mgrd --slot-pad` raises it). The
host's accesses are otherwise not slotted (pools,
registers; a linear-memory access through the port fills lines in whichever slot it
comes): the manager keeps another domain's to DDR and its pools, and empties the
cache after its own direct writes with MCACHE [1]. Since VERSION 12 it may name the
domain of a port access to linear memory (PORT_DOM): the access then happens only in
that domain's run window and is dropped otherwise, so the manager updates a program's
lines in place (bytes a worker wrote in DDR) without emptying the cache, and never
brings them into another domain's slot.

**Fuel.** With CTRL.fuel the context traps FUEL when FUEL reaches 0; with CTRL.yield
as well it stops PREEMPTED instead, and the manager may add fuel and RESUME.

**Host calls** (D-019): `HOSTCALL` checks the capability bit, pops the
arguments (they stay at stack[SP..]), and stops in HOSTCALL with HC_KIND = 0,
HC_IDX/NARGS/NRES. `MEMORY_GROW` stops with HC_KIND = 1 and the page delta at
stack[SP]. The manager applies its own policy and writes the old page count or
−1 back. Every outside input is therefore a logged host-call response.

**Wait and notify** (R2, D-076). `ATOM` and `RMW` instructions (atomic loads,
stores, read-modify-write, `cmpxchg`, `fence`, `wait`, `notify`) run in the core;
an unaligned address traps `UNALIGNED_ATOMIC`, before the bounds check. A `wait`
whose value matches and whose timeout is not 0 retires with result 0 and puts the
context in WAITING with WAIT_PA = the physical address (region base + address, so
programs that do not share memory never match). Without a timeout (timeout < 0) the
context stays live (o_run high, no interrupt) and only a `notify` wakes it; with a
timeout, o_run falls and the manager keeps the deadline (WAKE). `notify` wakes up
to count WAITING contexts without a timeout whose WAIT_PA matches, oldest first, one
per cycle (`U_NTF`); like INVOKE, RESUME and WAKE, a wake waits for fills to finish. If count is left and a waiter with a timeout matches, the
address is in the notify filter (KW, VERSION 10: the waits the manager keeps) or the
notifier's SWAIT bit is set, the notifier stops in HOSTCALL with HC_KIND = 2
(HC_NARGS 2, HC_NRES 1): address and count at stack[SP], stack[SP+1], WAIT_PA the
address, WAIT_INFO[12:8] the number the core woke. The manager wakes what it
chooses, writes the total at stack[SP] and RESUMEs; the notify retires with it.
Otherwise the notify retires with the number the core woke.

**Debug** (D-017, D-048), only on contexts with DEBUG set: CTRL.step stops after
each retired instruction; CTRL.stop stops when RETIRED reaches STOP; breakpoints
stop before the instruction at their pc, watchpoints after a load or store that
touches their byte range, each for one context; `BRK` stops before executing (and
traps ILLEGAL_OP without the capability). HALT stops any running context. While a
context is stopped, its registers and regions are readable and writable by the
manager.

**Commit signature** (M3, D-039): at every commit the core folds the commit-log
line (pc, opcode, sp, top of stack if any, store address/size/value if any) into
the context's 64-bit SIG register (`sig_next` in the RTL, `commit_sig` in
`model.py`). The manager zeroes it before a call. Equal signatures after a call
mean equal commit logs (up to a 2^-64 collision), so the board is checked per
instruction without streaming a log out.

## 4. Commit log and "no escape" checks (simulation only)

With `WPU_TRACE` defined and `+WPU_TRACE=<file>`, the commit record writes one line per
retired instruction, in the model's format (`debugging.md`) with the context in
front:

```
@<ctx> <retired> <pc hex> <MNEMONIC> sp=<sp> tos=<hex|-> [M[<ea hex>]/<size>=<value hex>]
```

Wakeups have lines of their own, in the order they happen: `@<woken> WAKE
<notifier>` when a notify wakes a context, `@<woken> WAKE host` for the manager's
WAKE. So do the manager's GROW (`@<ctx> GROW <bytes>`: the size the region has from
there on, at least; the replay grows the model's memory there, and that context's
memory.grow, when it retires, returns the size before) and PARK (`@<ctx> PARK`).
The log is flushed whenever a context stops; `TraceDemux` hands each job its
own context's lines, and the threads replay (`wpu.threads.Replay`, D-078) reads it
whole, in order.

Outside synthesis, a core access that the fence blocks is an `$error`
(`ESCAPE: ...` with the context and every request), so any test in which a check
fails to stop an out-of-range access fails, even though the fence contained it.

## 5. Verification

`make test-rtl` runs `tests/rtl/test_core.py` and `test_shell.py` (Verilator 5 +
cocotb 2). The core tests run with NCTX = 8; jobs run in **eight lanes at once**,
one manager thread per context (`run_jobs`), so every lockstep test also exercises
switching, sharing the pools and the host port under load. Each test has a simulation
of its own, up to three at once (`WPU_JOBS`), with its log in
`build/sim/core/run-<test>/sim.log`; `WPU_TESTCASE` picks some:

1. **Corpus replay (lockstep).** `WPU_RECORD=<file> pytest tests/sw` records
   every model context the M1 suite creates: image, manager configuration, calls
   with their fuel, and the host-call log (`tests/common/record.py`). Each is
   replayed on the model and on its own hardware context; every commit-log line,
   outcome, retired count, commit signature, memory size and global must match.
   The log holds only what host calls returned, so a context whose host also writes
   its memory or calls back into it (WASI) is left out; `wasi` and `wasi_p2` run
   those in lockstep with their real host. `WPU_LANES`, `WPU_CORPUS_FILTER`, `WPU_CORPUS_LIMIT` narrow a run.
2. **Random hostile images** (`tests/common/randimg.py`), eight contexts at once:
   fields that stray past every limit, and raw garbage words. The fence must never
   fire. Most instructions fit the operand height (one in ten is hostile); atomics
   are one in twenty. 1000 images run about 3000 calls and 23,000 instructions.
3. **Single step** and 4. **halt and inspect**, as in M2, on several contexts.
5. **Isolation** (`wpu.tenants`): three well-behaved and five hostile tenants at
   once; each hostile one is stopped by its own check (OOB_MEMORY, fuel → yield →
   stopped by the manager, IMPORT_DENIED, INDIRECT_TYPE, CALL_DEPTH); every tenant's
   outcome, signature and memory equal that module alone on the model.
6. **Debug units**: breakpoints and watchpoints are per context and need the
   debug capability; BRK traps without it; a RESUME with a stale GEN is ignored.
7. **Scheduling**: quantum, switch counts, PREEMPTED and HALT on running contexts.
   **Threads** (R2, D-078): wasi-threads programs on several contexts under the
   manager's loop (`wpu.threads.DeviceThreads`), then replayed on the model in the
   order the core ran them, from the commit log with its WAKE lines
   (`wpu.threads.Replay`): wait/notify with wakes oldest first, timeouts, a notify
   that wakes a timed and an untimed waiter (HC_NOTIFY), the thread limit,
   `memory.grow` while threads run, C pthreads and Rust `std::thread`.
   **VERSION 10** (`version10`): PARK only for a wait the filter or SWAIT covers,
   with GEN, and a WAITING context ignoring INVOKE and STATE; notifies on a kept
   address going to the host and on others not; a grow by region reaching a running
   context and no other region, never shrinking; a failed compare-exchange and an
   `rmw.or` of 0 ending the slice beside a spinner (QUANTUM 64: about 200 switches
   for 100 of them), a compare-exchange that writes not (about 50).
   **VERSION 11** (`version11`, D-092): three contexts in two domains, slots of
   6,000 cycles with a 1,500-cycle pad, watched every cycle: only the slot's domain
   in the core and only in its run window, both caches walked and idle before the
   next slot, every slot started on its grid cycle (SLOT_LATE 0), a fill moving only
   in its domain's windows (one per context: a context of each domain filling at
   once, a second FILL on the same context ignored), MCACHE [1] acting only in its
   domain's window, HALT
   taking a context of the other domain at once (from a resumed host call: back to
   HOSTCALL, its results still pushed), the switch's time the same beside a domain
   that touches the cache, spins or is halted. `slots_corpus`: the corpus in
   lockstep with slots on, the lanes in three domains (`WPU_SLOTS_LIMIT` records).
   **VERSION 12** (`version12`, D-093): a context stopped in a host call, with values
   on its stack and call stack, in a global and its table, saved by CMD_SAVE (the
   image in DDR is its regions in order), refused for an image past the code area
   (ENGINE's count unchanged), loaded by CMD_LOAD into a context whose regions lie
   elsewhere, its call answered there with the same result, retired count and
   signature as an unswapped run; then PORT_DOM dropping and flagging a write in
   another domain's window and letting one land in its own.
   **VERSION 13** (`gates`, `gates_random`, D-105): programs calling each other through
   gates, every commit of both as the model's; then each way a call goes to the host
   instead (shut, another tag, another domain, no gate, another count, no gates, the
   callee's host call, `memory.grow`, trap and stack limit, HALT of either). The random
   one halts and shuts programs at any moment, with slots off and on.
   **VERSION 15** (`blocks`, D-106; `gates`, `gates_random`, D-110): copies and fills of
   random addresses and lengths, with preemption, fuel, single steps and watchpoints, as
   the model's; lists lent to a callee, two at a time, at the end of the caller's memory
   and past it, read past their end, and copies that the host finishes.
   **Without the float unit** (`WPU_FPU=0`, D-107; a build of its own beside the
   other): the same tests with the model's float instructions illegal, `profile_v1`
   with the image that has the unit's instructions (`ILLEGAL_OP` at the first), with
   software floats and with the host's. In the daemon's simulation, `float_unit` runs a
   program that computes floats from its `.wasm` (converted a second time, by itself, on
   a core without the unit) and from images of both kinds.
   `make wpu FPU=0 WPU_OUT=build/ultra96v2/wpu-nofpu` builds such a bitstream.
   **Perf** (not in the default run's pass criteria): cycles per instruction of the
   demo programs, written to `build/sim/core/perf.json`.
8. **Mutation check** (`make mutate`, `tools/mutate_core.py`): each of 103 safety
   checks is removed in turn and must be caught by the check named for it: the
   random-image test (instruction checks, the fast-path overflow, and the fast-path
   guards: fetch-ahead and operand-read bounds, tos reload), the formal proof (the
   fences, clamping, host gating, fills), the debug-unit test (generation, debug
   capability, breakpoint after a fetch-ahead) or **host-edited state** (a directed
   test: an SP past the limit and a CODE_LEN that cuts an instruction, states only the
   host can create). The memory fence alone is a survivor by design: P1 holds without
   it (the bounds check already keeps every access in region), so its mutant also
   removes the bounds check and the proof must fail. The pipeline and the one-word
   memory path and the fast calls and returns add 12 (forwarding, the next instruction's checks, the one globals
   port, the second stack read's fence, the store's tos reload and byte enables,
   the return's result write and tos reload, the frame push only on success, the
   operand read of the instruction after a load); R2 adds 6 (atomic alignment and
   bounds, caught by random images; notify's address match, its leaving timed
   waiters alone and a wait leaving the core, caught by the proof; oldest first,
   caught by the threads test); VERSION 10 adds 9 (PARK only for covered waits, a
   waiter ignoring STATE and INVOKE, a grow's own region, only up, clamped, and the
   loaded copy's region, caught by the proof; the notify filter and D-081's rule,
   caught by `version10`); VERSION 11 adds 12 (only the slot's domain loads, only in
   its run window, the next domain waits for the switch, the switch waits for both
   caches, a fill only in its domain's windows and none of its region's contexts
   loaded meanwhile, DOM written only while stopped, an immediate HALT only out of
   the core and not as the core loads it, caught by the proof; the context leaving
   at the pad, the switch emptying the caches and a resumed host call staying one,
   caught by `version11`; the switch holding host accesses and a HALT of an answered
   host call marking DBG, caught by the proof); VERSION 12 adds 9 (the engine's
   context busy, never a WAITING one, its image out of the code area, the stack only
   to its limit, words only where it may, after a fill's word in flight, and
   PORT_DOM's drop, caught by the proof; the slot it saves and the high word it
   writes, caught by `version12`); VERSION 13 adds 15 (a gate beyond the program's or the
   pool, not valid, with another tag or domain, a callee shut since or by a write, OPEN of a
   stopped context, the callee's stack limit, a return to a caller that does not wait or
   is of another domain, a callee that stops, caught by the proof; the counts of arguments
   and results and where the caller goes on, caught by `gates`). The switch waiting for both caches
   survived the first full run on VERSION 12: no property said the caches were
   empty, only idle; P9 now states that each walked every line since the switch
   asked (`p9_switch_emptied`);
   **hazards**, a directed test, runs the pairs random images rarely produce
   against the model.
9. **Formal** (`make formal`, D-049). SymbiYosys with yosys-slang; RAMs replaced by
   free read data, the host port unconstrained. The k-induction proof (NCTX = 3,
   small pools) shows, for every reachable state: every core access is inside the
   running context's region of its pool; the active descriptor fits the pools; a
   context's descriptor and number are constant while it runs; a descriptor in the
   bank changes only by a host write to that context while it is neither RUNNING
   nor in the core; a context's state changes only by the host or while that
   context is in the core, except that a notify makes a WAITING context RUNNING
   (P5), and an immediate HALT stops a RUNNING context out of the core; a WAITING
   context is never in the core, a wait's address lies in the
   waiter's region, and a notify wakes only a WAITING context without a timeout on
   its own address, in its own region (P7, R2); a context leaves WAITING only by a
   notify, WAKE or PARK, and PARK only while the filter or its SWAIT bit covers its
   address (P7, VERSION 10); a context's memory size changes only by a write to it
   while it is stopped or by a grow of its own region, which only raises it, the
   active copy included (P3, P8); with slots on (VERSION 11) only a context of the
   slot's domain is loaded and only in its run window, the core is empty and both
   caches idle when a slot starts, a switch is done only once each cache has walked
   every line in an invalidation it asked for, a fill runs only in its domain's windows, no
   context of a fill's region is loaded while it runs, no host DDR access starts in a
   switch, and a context's domain
   changes only by a host write while it is stopped (P6, P9); the save engine (VERSION
   12) copies only between the regions its context had at the command and that
   context's image, which lies in the window out of the code area, its context never
   RUNNING, WAITING or in the core meanwhile nor its regions changed, words only in a
   pad once the switch is done or in its context's domain's window, one user of the
   memory cache's port b at a time; and with PORT_DOM set a host access to linear
   memory starts only in that domain's window (P10); a context that is READY or DONE
   starts only by an INVOKE, or by a call of its own domain through a gate of the
   caller's with its tag, at that gate's entry with no frame, while it is open; only OPEN
   and its own return open it; a CALLING context goes on only by its callee's return, and
   is the host's as soon as that one stops; no two wait for one (P11, VERSION 13); the one
   access outside the active context's memory is a read by `LENT_COPY`, inside a list that
   the call's gate lends, in the memory of the caller, which waits for this context (P12,
   VERSION 15). A cover task shows stores,
   preemption, two RUNNING contexts, a fill beside a guest, a wait that blocks, an
   immediate HALT, a slot switch, the engine saving and loading, and PORT_DOM dropping
   an access are reachable (the proof is not vacuous); `cover_r2` (two contexts) reaches a
   notify that wakes a waiter, 24 cycles from reset. The covers use Bitwuzla, the
   proof Yices. `prove_link` proves all of it again for a core with the link to another one
   (VERSION 16), which may send anything in any cycle: its notify wakes only a context that
   waits, without a timeout, at the address it gives (P13); `cover_link` reaches such a wake-up.
   What the two caches make of each other's writes is a proof of its own
   (`formal/wpu_link.sby`, r4.md §9).

Results: see `prototype-plan.md` §5.

## 6. On the board (M3, M4)

`axil_wpu` bridges AXI4-Lite to the host port: the AXI byte address *is* the
host-port address, so the 256 MiB window at `0xA000_0000` (M_AXI_HPM0_FPD) holds
the registers at offset 0, code at `0x0100_0000` ... linear memory from
`0x0800_0000`. Only 32-bit accesses: a write with a partial WSTRB is acknowledged
and dropped, and the shell never answers SLVERR (a bus error can be fatal on the
PS). One transaction at a time; the manager's threads share it.

Board pools (Ultra96-v2, 216 BRAM36, no URAM), NCTX = 8:

| Pool | Parameter | Size | Per context, carved 8 ways | BRAM36 |
|---|---|---|---|---|
| code | `CODE_AW` 23 | 8 MiB area in DDR (a C or Rust wasip1 program converts to 130–360 KB) | any | 16 (64 KiB instruction cache, `IC_AW` 10) + tags |
| operand stack | `STACK_AW` 14 | 16 K slots (128 KiB) | 2 K slots | 32 |
| call stack | `CSTACK_AW` 10 | 1 K frames | 128 | 2 |
| globals | `GLOBALS_AW` 10 | 1 K | 128 | 2 |
| table | `TABLE_AW` 12 | 4 K entries | 512 | 8 |
| linear memory | `MEM_AW` 27 | 128 MiB window in DDR (PYNQ CMA buffer, `cma=256M`), 120 MiB below the code area | any | 16 (64 KiB cache) + tags |
| **total** | | | | **~78** (was ~189 with the code in block RAM) |

The demo programs are linked for one page (`-Wl,-z,stack-size=8192
-Wl,--initial-memory=65536 -Wl,--max-memory=65536`), so eight fit side by side.

`make wpu` builds the overlay (Vivado 2025.1, batch; `PL_MHZ`, default 100) into
`build/ultra96v2/wpu/` with utilization and timing reports. `make board-test`
copies the overlay, the manager (`sw/wpu`), the corpus and the programs to the
board and runs `tools/board/wpu_board.py` there; `make board-notebook` installs
and executes `notebooks/wpu_m4.ipynb` in the board's Jupyter.

The manager on the board is `sw/wpu/device.py`: synchronous, pure Python 3.10,
one thread per context. `tests/rtl/test_shell.py` runs the same code against the
simulated shell (with the board's sizes) through a cocotb AXI4-Lite master and
cocotb's `bridge`/`resume`, so the board driver is tested before it reaches hardware.

Results: see `prototype-plan.md` §5.

**RTL rule (found in M4):** no member select on a function's result
(`f(x).field`). Vivado 2025.1 synthesized `sanitize(hd).mem_bytes` wrongly: FILL never
started on the board while Verilator, the shell simulation and the formal proof all
passed. Assign the function's result to a signal first.

## 7. Known limits

- Speed: about 1.26 cycles per instruction; simple instructions take 1 cycle in the
  pipeline, one-word loads and stores 2, taken branches 2, calls 3 + locals, returns 3–4.
- One core: contexts interleave, they do not run in parallel (more cores: D-005).
- The instruction checks are complete for the converter's code and for the
  manager's register values; with arbitrary code words *and* arbitrary host-written
  state (e.g. an SP beyond the stack limit at INVOKE) a bounded proof finds
  accesses only the fence stops (D-049). The fence is
  proved; a trap code may then be missing (the access is silently dropped and
  counted in FENCE).
- Pools are host-accessible at physical addresses: keeping to the regions of
  stopped contexts is the manager's job.
- Linear memory is on-chip (512 KiB on the Ultra96) until DDR in M5.
- Host-call results beyond `HC_NRES` and other manager errors are the manager's
  responsibility; the core only checks what it pushes.
