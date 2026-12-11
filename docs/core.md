# WPU core v0 (M2)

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
| `tests/common/simcore.py` | `SimTransport` (`SimCore`): the manager side over the host port, plus the lockstep replayer |
| `tests/rtl/test_core.py` | cocotb tests |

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
| 0x004 | VERSION (2 = M2) | | 0x054 | TABLE_LEN |
| 0x008 | STATE | | 0x058 | MEM (bytes) |
| 0x00C | TRAP | | 0x060/064 | IMPORT_CAP lo/hi |
| 0x010 | TRAP_PC | | 0x068 | HC_KIND (0 import, 1 memory.grow) |
| 0x014 | CMD (write) | | 0x06C | HC_IDX |
| 0x018 | CTRL: bit 0 step, bit 1 fuel enable | | 0x070 | HC_NARGS |
| 0x01C | ENTRY (pc of an ENTER) | | 0x074 | HC_NRES |
| 0x020 | PC | | 0x078–0x08C | CODE/STACK/CSTACK/GLOBALS/TABLE/MEM_MAX (capacities) |
| 0x024 / 0x028 / 0x02C | FP / NLOC / SP | | 0x090/094 | CYCLES lo/hi |
| 0x030 | CSP | | 0x098 | FILL_ADDR |
| 0x034/038 | RETIRED lo/hi | | 0x09C | FILL_LEN |
| 0x03C/040 | FUEL lo/hi | | | |
| 0x044 | CODE_LEN | | | |
| 0x048 / 0x04C | STACK_LIM / CSTACK_LIM | | | |

The limit registers are **clamped to the physical RAM sizes** when written, as
defence in depth. STATE can only be written back to READY.

**States:** READY 0, RUNNING 1, DONE 2, TRAPPED 3, HOSTCALL 4, HALTED 5.

**Commands** (write to CMD):

| CMD | Effect |
|---|---|
| 1 INVOKE | Call ENTRY. The host first writes the arguments to stack slots 0..n−1, SP = n, FP = NLOC = CSP = 0. This runs the normal call sequence with return address "host", so a bad ENTRY traps `BAD_CALL_TARGET` with TRAP_PC = `0xFFFFFFFF`. Returning from the outermost frame → DONE, results in stack slots 0..k−1 |
| 2 RESUME | From HALTED: continue. From HOSTCALL: the host has written the results at stack[SP..SP+HC_NRES−1]; the core pushes them (overflow-checked) and retires the HOSTCALL |
| 3 HALT | Stop after the current instruction (→ HALTED) |
| 4 FILL | Zero FILL_LEN bytes of linear memory from FILL_ADDR, one word per cycle; the write is acknowledged when the fill completes. The manager uses it to clear memory at instantiation and for `memory.grow` |

**Host calls** (D-019): `HOSTCALL` checks the capability bit, pops the
arguments (they stay at stack[SP..]), and stops in HOSTCALL with HC_KIND = 0,
HC_IDX/NARGS/NRES. `MEMORY_GROW` stops with HC_KIND = 1 and the page delta at
stack[SP]. The manager applies its own policy and writes the old page count or
−1 back. Every outside input is therefore a logged host-call response.

**Debug** (D-017): CTRL.step stops after each retired instruction; HALT stops a
running context; `BRK` stops before executing. While HALTED, every register and
memory is readable (and writable by the manager).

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

`make test-rtl` runs `tests/rtl/test_core.py` (Verilator 5 + cocotb 2):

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

## 6. Known limits of v0

- Speed: about 11 cycles per instruction; one pop or push per cycle pair; byte-serial memory (M5).
- One context; context registers are flip-flops (banking for N: M4).
- The host port has no AXI wrapper yet (M3); `FILL` holds the bus until it completes.
- Host-call results beyond `HC_NRES` and other manager errors are the manager's
  responsibility; the core only checks what it pushes.
