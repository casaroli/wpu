# WPU core v0 (M2; on the board in M3)

`rtl/core/wpu_core.sv`: one context, multi-cycle, full-form instructions,
integer profile. It executes WPU images (`isa.md`) exactly like the reference
model `sw/wpu/model.py`: same state, the same checks in the same order, the same
trap codes. It is verified against the model in lockstep, one commit-log line per
retired instruction (D-024).

v0 is deliberately simple. Speed comes in M5: compact forms, top-of-stack
caching, pipelining, fusion and DDR.

| File | What |
|---|---|
| `rtl/core/wpu_isa_pkg.sv` | Opcodes, classes and trap codes; **generated** from `sw/wpu/isa.py` by `tools/gen_isa_sv.py` (`--check` in the tests) |
| `rtl/core/wpu_ram.sv` | Single-port RAM: synchronous read, byte-enable writes (infers BRAM) |
| `rtl/core/wpu_core.sv` | The core: control FSM, datapath, host port, commit log, "no escape" assertions |
| `tests/rtl/wpu_core_tb.sv` | Simulation top: the core with a clock generated inside the simulator |
| `rtl/shell/axi/axil_wpu.sv` | Board shell (M3): the core behind an AXI4-Lite slave |
| `boards/ultra96v2/wpu/` | Ultra96-v2 overlay: Verilog wrapper for IP Integrator, Vivado build script |
| `sw/wpu/device.py` | The manager over the host port (`Device`), checkpoints and reverse stepping (`Session`), `Program`, the board replayer |
| `tests/rtl/wpu_core_tb.sv`, `wpu_shell_tb.sv` | Simulation tops: the core, or the shell with the board's sizes |
| `tests/common/simcore.py` | `SimCore`: the manager side on the bare core's port in cocotb, plus the lockstep replayer |
| `tests/rtl/test_core.py`, `test_shell.py` | cocotb tests (core lockstep; the board driver through AXI) |
| `tools/board/wpu_board.py`, `notebooks/wpu_m3.ipynb` | Board test and demo notebook |

## 1. Structure

Each region has its own RAM; the descriptor registers bound every access:

| RAM | Width | Size (parameter) | Bounded by |
|---|---|---|---|
| code | 32 | 2^`CODE_AW` bytes | `code_len` |
| operand stack (params, locals, operands) | 64 | 2^`STACK_AW` slots | `stack_limit` |
| call stack `{nloc, fp, return pc}` | 64 | 2^`CSTACK_AW` entries | `cstack_limit` |
| globals | 64 | 2^`GLOBALS_AW` | `n_globals` |
| indirect-call table `{type id, entry pc}` | 64 | 2^`TABLE_AW` | `table_len` |
| linear memory | 32 | 2^`MEM_AW` bytes | `mem_bytes` |

The context registers (`pc, sp, fp, nloc, csp, retired, fuel`, trap, host-call
mailbox) are flip-flops in v0 (N = 1). Banking them for N contexts is part of
M4, together with the scheduler (D-036).

## 2. Execution

A control FSM steps through micro-states:

```
F0  fetch word 0         (check alignment and code_len -> CODE_OOB)
F1  decode word 0        (length code, opcode, 128-bit form -> ILLEGAL_OP / CODE_OOB)
F2  word 1 = B           (F3/F4: imm64 for I64_CONST)
DISP fuel check (FUEL); index checks (LOCAL_OOB, GLOBAL_OOB, IMPORT_DENIED); pops
POP/POPW xN              (each pop checks sp > fp + nloc -> STACK_UNDERFLOW)
EXEC                     (ALU/CMP/CONV in one cycle; DIV/REM: 64-cycle restoring divider)
...                      (LG/GG local/global read, MR/MW byte-serial memory, BT br_table,
                          MV keep/drop moves, CF/CZ/CPUSH call sequence, RET return)
PUSH                     (sp < stack_limit -> STACK_OVERFLOW)
RETIRE                   (retired++, fuel--)
COMMIT                   (commit-log line; pc <- next pc; stop if step/halt requested)
```

Typical costs: `LOCAL_GET` 10 cycles, `I32_ADD` 12, a 4-byte load about 17,
a division about 76. The average on the test corpus is about 11 cycles per
instruction.

The checks happen in the model's order. The model's helper calls
(`_pop`, `_push`, `_need`, `_call`, `_branch`) map one to one onto micro-states.

## 3. Host port and register map

A 32-bit request/acknowledge bus. The host holds `h_valid` until `h_ready`
(one cycle); on the board the AXI-Lite shell wraps it (M3). The top byte of
the address selects the region:

| Address | Region |
|---|---|
| `0x00xx_xxxx` | registers (below) |
| `0x01xx_xxxx` | code (32-bit words) |
| `0x02xx_xxxx` | operand stack (slot i at 8·i, low word first) |
| `0x03xx_xxxx` | call stack |
| `0x04xx_xxxx` | globals |
| `0x05xx_xxxx` | table (`{16'b0, type_id[15:0], entry_pc[31:0]}`; null = pc `0xFFFFFFFF`) |
| `0x08xx_xxxx` | linear memory (bytes; 32-bit little-endian words) |

The memories are host-accessible only while the context is not RUNNING (reads
return 0 and writes are ignored while it runs). Registers can always be read,
but only written while it is not running.

| Offset | Register | | Offset | Register |
|---|---|---|---|---|
| 0x000 | ID `0x57505531` ("WPU1") | | 0x050 | N_GLOBALS |
| 0x004 | VERSION (3 = M3) | | 0x054 | TABLE_LEN |
| 0x008 | STATE | | 0x058 | MEM (bytes) |
| 0x00C | TRAP | | 0x060/064 | IMPORT_CAP lo/hi |
| 0x010 | TRAP_PC | | 0x068 | HC_KIND (0 import, 1 memory.grow) |
| 0x014 | CMD (write) | | 0x06C | HC_IDX |
| 0x018 | CTRL: bit 0 step, bit 1 fuel enable, bit 2 stop enable | | 0x070 | HC_NARGS |
| 0x01C | ENTRY (pc of an ENTER) | | 0x074 | HC_NRES |
| 0x020 | PC | | 0x078–0x08C | CODE/STACK/CSTACK/GLOBALS/TABLE/MEM_MAX (capacities) |
| 0x024 / 0x028 / 0x02C | FP / NLOC / SP | | 0x090/094 | CYCLES lo/hi |
| 0x030 | CSP | | 0x098 | FILL_ADDR |
| 0x034/038 | RETIRED lo/hi | | 0x09C | FILL_LEN |
| 0x03C/040 | FUEL lo/hi | | | |
| 0x044 | CODE_LEN | | 0x0A0/0A4 | SIG lo/hi: commit signature (M3) |
| 0x048 / 0x04C | STACK_LIM / CSTACK_LIM | | 0x0A8/0AC | STOP lo/hi: halt when RETIRED reaches it (M3) |
| | | | 0x0B0 | BUILD: git hash of the bitstream (M3) |

The limit registers are **clamped to the physical RAM sizes** when written, as
defence in depth. STATE can only be written to READY, or to HALTED (restoring a
checkpoint, then RESUME continues at PC).

**States:** READY 0, RUNNING 1, DONE 2, TRAPPED 3, HOSTCALL 4, HALTED 5.

**Commands** (write to CMD):

| CMD | Effect |
|---|---|
| 1 INVOKE | Call ENTRY. The host first writes the arguments to stack slots 0..n−1, SP = n, FP = NLOC = CSP = 0. This runs the normal call sequence with return address "host", so a bad ENTRY traps `BAD_CALL_TARGET` with TRAP_PC = `0xFFFFFFFF`. Returning from the outermost frame → DONE, results in stack slots 0..k−1. With CTRL.step (or a stop at the current RETIRED) the core halts at the entry, before the first instruction |
| 2 RESUME | From HALTED: continue. From HOSTCALL: the host has written the results at stack[SP..SP+HC_NRES−1]; the core pushes them (overflow-checked) and retires the HOSTCALL |
| 3 HALT | Stop after the current instruction (→ HALTED) |
| 4 FILL | Zero FILL_LEN bytes of linear memory from FILL_ADDR, one word per cycle; the write is acknowledged when the fill completes. The manager uses it to clear memory at instantiation and for `memory.grow` |

**Host calls** (D-019): `HOSTCALL` checks the capability bit, pops the
arguments (they stay at stack[SP..]), and stops in HOSTCALL with HC_KIND = 0,
HC_IDX/NARGS/NRES. `MEMORY_GROW` stops with HC_KIND = 1 and the page delta at
stack[SP]. The manager applies its own policy and writes the old page count or
−1 back. Every outside input is therefore a logged host-call response.

**Debug** (D-017): CTRL.step stops after each retired instruction; CTRL.stop
stops when RETIRED reaches STOP (run to instruction N); HALT stops a running
context; `BRK` stops before executing. While HALTED, every register and memory is
readable (and writable by the manager).

**Commit signature** (M3, D-039): at every commit the core folds the commit-log
line (pc, opcode, sp, top of stack if any, store address/size/value if any) into
the 64-bit SIG register (`sig_next` in the RTL, `commit_sig` in `model.py`). The
manager zeroes it before a call. Equal signatures after a call mean equal commit
logs (up to a 2^-64 collision), so the board is checked per instruction without
streaming a log out. The simulation checks SIG against the model on every call of
the corpus as well.

## 4. Commit log and "no escape" assertions (simulation only)

With `WPU_TRACE` defined and `+WPU_TRACE=<file>`, COMMIT writes one line per
retired instruction, in the model's format (`debugging.md`):

```
<retired> <pc hex> <MNEMONIC> sp=<sp> tos=<hex|-> [M[<ea hex>]/<size>=<value hex>]
```

Outside synthesis, every RAM access the core makes while running is asserted
against the descriptor limits: code < `code_len`, stack < `stack_limit`, call
stack < `cstack_limit`, globals < `n_globals`, table < `table_len`, linear memory
< `mem_bytes`. A failure stops the simulation (`ESCAPE: ...`). These are the
properties the M4 SymbiYosys proofs will cover formally.

## 5. Verification (M2)

`make test-rtl` runs `tests/rtl/test_core.py` and `test_shell.py` (Verilator 5 + cocotb 2; about 30 min):

1. **Corpus replay (lockstep).** `WPU_RECORD=<file> pytest tests/sw` records
   every model context the M1 suite creates: image, manager configuration, calls
   with their fuel, and the host-call log (`tests/common/record.py`). The cocotb
   test replays each context on the model and on the RTL side by side. Host-call
   results come from the log (record/replay, D-019/D-020). Every commit-log
   line, call outcome (results, or trap code + pc + retired count), retired
   count, memory size and global must match.
2. **Random hostile images** (`tests/common/randimg.py`). Images built directly,
   not by the converter, with fields that stray past every limit and raw
   garbage words, run in lockstep. The assertions above must never fire.
3. **Single step**: the same commit log with CTRL.step and one RESUME per instruction.
4. **Halt and inspect**: HALT a running loop, read registers and locals, resume,
   then compare all of linear memory word by word with the model.

5. **Mutation check** (`make mutate`, `tools/mutate_core.py`): each of 17 safety
   checks is removed in turn; the random-image test must fail for every mutant.

Results: see `prototype-plan.md` §5.

## 6. On the board (M3)

`axil_wpu` bridges AXI4-Lite to the host port: the AXI byte address *is* the
host-port address, so the 256 MiB window at `0xA000_0000` (M_AXI_HPM0_FPD) holds
the registers at offset 0, code at `0x0100_0000` ... linear memory at
`0x0800_0000`. Only 32-bit accesses: a write with a partial WSTRB is acknowledged
and dropped, and the shell never answers SLVERR (a bus error can be fatal on the
PS). One transaction at a time.

Board sizes (Ultra96-v2, 216 BRAM36, no URAM):

| RAM | Parameter | Size | BRAM36 |
|---|---|---|---|
| code | `CODE_AW` 16 | 64 KiB | 16 |
| operand stack | `STACK_AW` 14 | 16 K slots (128 KiB) | 32 |
| call stack | `CSTACK_AW` 10 | 1 K frames | 2 |
| globals | `GLOBALS_AW` 10 | 1 K | 2 |
| table | `TABLE_AW` 12 | 4 K entries | 8 |
| linear memory | `MEM_AW` 19 | 512 KiB (8 Wasm pages) | 128 |
| **total** | | | **188** |

`make wpu` builds the overlay (Vivado 2025.1, batch; `PL_MHZ`, default 100) into
`build/ultra96v2/wpu/` with utilization and timing reports. `make board-test`
copies the overlay, the manager (`sw/wpu`), the corpus and the programs to the
board and runs `tools/board/wpu_board.py` there; `make board-notebook` installs
and executes `notebooks/wpu_m3.ipynb` in the board's Jupyter.

The manager on the board is `sw/wpu/device.py`: synchronous, pure Python 3.10.
`tests/rtl/test_shell.py` runs the same code against the simulated shell (with
the board's sizes) through a cocotb AXI4-Lite master and cocotb's
`bridge`/`resume`, so the board driver is tested before it reaches hardware.

Results: see `prototype-plan.md` §5.

## 7. Known limits of v0

- Speed: about 11 cycles per instruction; one pop or push per cycle pair; byte-serial memory (M5).
- One context; context registers are flip-flops (banking for N: M4).
- `FILL` holds the bus (and the PS's write) until it completes: about 1.3 ms for all 512 KiB.
- Linear memory is on-chip (512 KiB on the Ultra96) until DDR in M5.
- Host-call results beyond `HC_NRES` and other manager errors are the manager's
  responsibility; the core only checks what it pushes.
