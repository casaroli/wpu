# WPU instruction set (D-013)

*Defined 2026-12-11 in M1. The single source of truth is `sw/wpu/isa.py`; the
opcode and trap tables below are generated from it by `tools/gen_isa_tables.py`.
Related: `converter.md` (how Wasm becomes these instructions), `debugging.md`
(commit log, BRK), `decisions.md` (D-013, D-031 to D-035).*

## 1. Encodings

All instructions are little-endian and **4-byte aligned**. A code address (PC)
is a **byte offset from the start of the context's code region**. The length of
every instruction is in bits [1:0] of its first 32-bit word, so the fetch unit
knows the size in the first cycle and forms can be mixed freely (D-007):

| `len` [1:0] | size | status |
|---|---|---|
| `00` | 16 bits | reserved (possible 16-bit compact forms, M5+) |
| `01` | 32 bits | **compact form**: reserved for M5, see §4 |
| `10` | 64 bits | **full form**: every instruction except `I64_CONST` |
| `11` | 128 bits | **full form of `I64_CONST`** |

An all-zero word has `len = 00` and decodes as `ILLEGAL_OP`, so zero-filled code
memory traps.

### Full form (64 bits)

```
 63           32 31        16 15  12 11     6 5     2 1  0
+--------------+------------+------+--------+-------+----+
|      B       |     A      |  K   |   op   | class | 10 |
+--------------+------------+------+--------+-------+----+
```

| field | bits | use |
|---|---|---|
| `class` | 5:2 | functional unit (§2) |
| `op` | 11:6 | operation within the unit; bits 11:2 together are the 10-bit **opcode** |
| `K` | 15:12 | small count: branch/return *keep* (result arity), host-call result count, `ENTER` result count |
| `A` | 31:16 | 16-bit field: branch *drop* count, parameter counts, memory alignment hint |
| `B` | 63:32 | 32-bit field: immediate, local/global/import index, memory offset, code address, type ID |

The 128-bit form of `I64_CONST` has the same first 64 bits (K = A = B = 0) and
the 64-bit immediate in bits 127:64.

The converter writes unused fields as zero; the hardware ignores them.

## 2. Classes and opcode structure

The class field selects the functional unit, and inside the integer units the
`op` bits select the operation directly (D-005):

| class | unit | `op` structure |
|---|---|---|
| 0 `CTRL` | control flow, calls, stack, memory size/grow | enumerated |
| 1 `VAR` | locals, globals, constants | enumerated |
| 2 `LOAD` | loads | `op[3]` = 64-bit result, `op[2]` = sign-extend, `op[1:0]` = log2 bytes |
| 3 `STORE` | stores | `op[3]` = 64-bit source, `op[1:0]` = log2 bytes |
| 4 `CMP` | integer comparisons | `op[5]` = 64-bit; `op[4:0]` in Wasm order (eqz, eq, ne, lt_s, …) |
| 5 `ALU` | integer arithmetic and logic | `op[5]` = 64-bit; `op[4:0]` in Wasm order (clz, ctz, popcnt, add, …) |
| 6 `CONV` | width conversions, sign extension | enumerated |
| 7 `FLT` | float arithmetic and comparisons (D-064) | `op[5]` = f64; `op[4:0]` enumerated |
| 8 `FCV` | float conversions | enumerated |
| 9 `ATOM` | atomic loads, stores, compare-exchange, wait, notify, fence (D-075) | `op[5:3]` = kind, `op[2]` = 64-bit, `op[1:0]` = log2 bytes |
| 10 `RMW` | atomic read-modify-write (D-075) | `op[5:3]` = function, `op[2]` = 64-bit, `op[1:0]` = log2 bytes |
| 11 `BLK` | copy and fill a block of linear memory (D-106) | enumerated |
| 12–15 | reserved | **fused operations** (D-006), extensions |

## 3. Semantics that differ from plain Wasm

The instructions are 1:1 with Wasm except for the following, which make explicit
what Wasm leaves implicit (`converter.md` §3).

### Stack frames
Each context has one stack of 64-bit slots. An i32 value is stored zero-extended,
and i32 operations read the low 32 bits. A frame is:

```
fp → [ params | declared locals | operand values ... ] ← sp
       \______ nloc slots ____/
```

Hardware registers: `pc`, `fp`, `nloc`, `sp`. A **pop below `fp + nloc`** traps
`STACK_UNDERFLOW` and a **push at the stack limit** traps `STACK_OVERFLOW`, on
every push and pop (D-009). Local index ≥ `nloc` traps `LOCAL_OOB`.

### Branches (D-031)
`BR`, `BR_IF` (pop c, branch if c ≠ 0) and `BR_UNLESS` (pop c, branch if c = 0)
carry `B` = target PC, `K` = **keep** (values carried by the branch) and
`A` = **drop** (values discarded under them). When taken:

```
move the top K values down by A slots; sp -= A; pc = B
```

With K = A = 0 it is a plain jump, which is what compiler output almost always
needs. (Earlier drafts used a frame-relative *height*; a drop count relative to
`sp` needs no frame base and is just as checkable.)

`BR_TABLE` pops an index i and uses entry `min(i, B)` of the B + 1 entries that
follow it in code. Each entry is a 64-bit word in `BR` format (only K, A and B
are used), so a jump into the table by mistake executes harmless `BR`s.
The `if` instruction becomes `BR_UNLESS`; `else` becomes a `BR` to the end.

### Calls (D-032)
- **`ENTER`** (A = params, B = declared locals, K = results) is the first
  instruction of every function. It is a **landing pad**: `CALL` and
  `CALL_INDIRECT` trap `BAD_CALL_TARGET` unless the target is an `ENTER`, and
  executing `ENTER` in sequence traps `ILLEGAL_OP`. The call sequence is:
  check the call depth (`CALL_DEPTH`), check that A arguments are on the stack,
  set `fp = sp − A`, zero B locals (`STACK_OVERFLOW` if they don't fit), push
  `(return pc, fp, nloc)` on the **hardware-only call stack**, set
  `nloc = A + B`, `pc = target + 8`. `ENTER` is not counted as a retired instruction.
- **`CALL`**: B = entry address (no function-table lookup at run time).
- **`CALL_INDIRECT`**: B = expected canonical type ID, A = table (0). Pops i;
  `i ≥ table length` → `INDIRECT_OOB`; null entry → `INDIRECT_NULL`; entry type
  ≠ B → `INDIRECT_TYPE`. Table entries are `(entry pc, type ID)` pairs in the
  context's table region, written only by the manager.
- **`RETURN K`**: the top K values move to `fp`, `sp = fp + K`, and
  `(pc, fp, nloc)` are restored from the call stack. Returning from the
  outermost frame ends the call (state `DONE`).
- **`RETURN_CALL`** (B = entry address, K = arguments) and
  **`RETURN_CALL_INDIRECT`** (B = type ID, A = table 0, K = arguments; the index
  is popped and checked as for `CALL_INDIRECT`): tail calls (D-068). The top K
  values move to `fp` (the `RETURN` move), `sp = fp + K`, then the target is entered
  as by `CALL` in the same frame: the call stack is neither pushed nor checked for
  depth, so a tail-recursive loop runs in constant call depth. The landing-pad,
  argument and stack-overflow checks are those of `CALL`.
- **`HOSTCALL`**: B = import index, A = params, K = results. Traps
  `IMPORT_DENIED` unless bit B of the context's 64-bit capability bitmap is set,
  before anything reaches the host. The host receives the A arguments and
  pushes K results; the call is logged for replay (D-019). Indexes 61 to 63 are the
  manager's own: 63 floats and 62 bulk memory (converter.md), 61 an import from the
  62nd on, its index as the last argument (D-100).
- **Import stubs:** an import reachable through the table, an export or the
  start function gets a stub `ENTER; LOCAL_GET 0..n−1; HOSTCALL; RETURN`.

- **`UNREACHABLE`**: traps. With B = 1 (what software floats end in at a NaN, D-108) the
  trap is `BAD_CONVERSION`, else `UNREACHABLE`.

### Memory
`ea = zext32(addr) + B` (33 bits). The access traps `OOB_MEMORY` unless
`ea + size ≤ mem_bytes`. A is the alignment hint and is ignored.
`MEMORY_GROW` is host-assisted: the manager decides, and the result is logged.

### Copy and fill (VERSION 15, D-106)
`MEMORY_COPY` (operands: destination, source, length) and `MEMORY_FILL` (destination,
value, length) move a block a piece at a time. Each execution

1. checks all that is left: `OOB_MEMORY` unless destination + length and, for a copy,
   source + length are within `mem_bytes`. So the first piece traps before anything is
   written, as Wasm 2.0 asks;
2. moves one piece, at most a 64-byte line of the destination;
3. puts the operands of the rest back and stays at its pc, or goes on when the length
   is 0.

Each piece is one retired instruction and one unit of fuel. Between two pieces the
context can be preempted, stopped, saved and moved like between any two instructions.
Only the operands decide where a piece ends, so the model counts the same.

A copy to a higher address goes from the end down: the pieces end at the end of the
block and only the length changes. A copy to a lower or the same address, and a fill, go
up. A piece may overlap its own source: it is read whole before it is written.

The commit record of a piece has the address of its destination, with size 0 and value 0.
Watchpoints compare the bytes a piece reads and those it writes.

`LENT_COPY K` (operands: destination, offset, length) copies from list K, 0 or 1, that the
caller of the program lends it in a call through a gate (D-110, `core.md` §3). It goes up,
a piece at a time like the others, and offset + length must be within the list. In a call
that lends no list K, the list is empty. If the caller no longer waits in the core, the
instruction is a host call and the manager copies all that is left in one instruction.
No Wasm instruction becomes a `LENT_COPY`: only the wrappers which the linker adds use it.

### Atomics (R2, D-075)
Classes `ATOM` and `RMW` access memory like `LOAD` and `STORE` (A = alignment hint,
B = offset) with two differences: the effective address must be a multiple of the
access size, or the instruction traps `UNALIGNED_ATOMIC`, and this is checked
**before** the bounds. Atomic loads zero-extend. A read-modify-write and `CMPXCHG`
push the old value; `CMPXCHG` compares it with the expected operand wrapped to the
access size. On one core every instruction is atomic, because contexts switch only
between instructions; `ATOMIC_FENCE` does nothing.

`MEMORY_ATOMIC_WAIT32/64` (operands: address, expected, timeout in ns, signed):
result 1 if the value differs, 2 if it is equal and the timeout is 0; otherwise the
instruction retires with result 0 and the context waits on the address until a
`MEMORY_ATOMIC_NOTIFY` on it wakes it (a timeout is the host's: it writes 2 over
the result). `NOTIFY` (address, count) wakes up to `count` waiters on the address,
oldest first, and pushes how many it woke. The converter turns a wait on a memory
that is not shared into `UNREACHABLE` (the spec traps there).

### Instantiation (manager, D-033)
The image's table starts all-null. Active **element segments** are applied
first, then **data segments**, then the start function runs: the Wasm 2.0 order.
A segment that does not fit traps the instantiation (`INDIRECT_OOB` or
`OOB_MEMORY`), as in Wasm 2.0.

## 4. Compact forms (D-013 measurement; implementation in M5)

**Proposed layout** (32 bits): `len = 01`, the same 10-bit opcode in bits 11:2,
and a 20-bit field in bits 31:12. The expander turns it into the full form:

| instruction kind | the 20-bit field becomes |
|---|---|
| default (constants, local/global indices, `CALL` …) | B, sign-extended; K = A = 0 |
| loads/stores | B = offset (zero-extended); A (alignment hint) = 0 |
| `RETURN` | K |
| `BR`/`BR_IF`/`BR_UNLESS` | B = PC-relative target (±512 KiB); keep = drop = 0 |
| `I64_CONST` | the immediate, sign-extended to 64 bits |
| `ENTER`, branches with keep/drop, `BR_TABLE` entries, large immediates | no compact form |

So the compact "subset" is every opcode whose operand fits, not a hand-picked
list. **Measured** on the demo programs (fib, crc32, sort, sha256 at `-O2`,
1,308 static and 1.77 M retired instructions):

| | |
|---|---|
| instructions that fit the compact form | **≈94 %** (static) |
| code size, original Wasm → WPU full forms | **3.4–4.0×** |
| code size, original Wasm → WPU compact (estimated) | **1.8–2.0×** |
| top 5 by retired count | `LOCAL_GET` 28 %, `I32_CONST` 17 %, `I32_ADD` 13 %, `LOCAL_SET` 9 %, `LOCAL_TEE` 8 % (75 % together) |

The top-5 list also says where fusion (M5) will pay: `local.get`/`local.set`
traffic around `i32.add` is the classic stack-machine overhead.

## 5. Opcode and trap tables

<!-- BEGIN GENERATED: opcodes -->

**CTRL** (class 0)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x000` | `NOP` | `0x01` | – | −0 +0 |
| 1 | `0x010` | `UNREACHABLE` | `0x00` | – | −0 +0 |
| 2 | `0x020` | `BR` | WPU only | KAB | −0 +0 |
| 3 | `0x030` | `BR_IF` | WPU only | KAB | −1 +0 |
| 4 | `0x040` | `BR_UNLESS` | WPU only | KAB | −1 +0 |
| 5 | `0x050` | `BR_TABLE` | `0x0E` | B | −1 +0 |
| 6 | `0x060` | `RETURN` | `0x0F` | K | variable |
| 7 | `0x070` | `CALL` | `0x10` | B | variable |
| 8 | `0x080` | `CALL_INDIRECT` | `0x11` | AB | variable |
| 9 | `0x090` | `HOSTCALL` | WPU only | KAB | variable |
| 10 | `0x0A0` | `ENTER` | WPU only | KAB | −0 +0 |
| 11 | `0x0B0` | `BRK` | WPU only | B | −0 +0 |
| 12 | `0x0C0` | `DROP` | `0x1A` | – | −1 +0 |
| 13 | `0x0D0` | `SELECT` | `0x1B` | – | −3 +1 |
| 14 | `0x0E0` | `MEMORY_SIZE` | `0x3F` | A | −0 +1 |
| 15 | `0x0F0` | `MEMORY_GROW` | `0x40` | A | −1 +1 |
| 16 | `0x100` | `RETURN_CALL` | `0x12` | KB | variable |
| 17 | `0x110` | `RETURN_CALL_INDIRECT` | `0x13` | KAB | variable |

**VAR** (class 1)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x001` | `LOCAL_GET` | `0x20` | B | −0 +1 |
| 1 | `0x011` | `LOCAL_SET` | `0x21` | B | −1 +0 |
| 2 | `0x021` | `LOCAL_TEE` | `0x22` | B | −1 +1 |
| 3 | `0x031` | `GLOBAL_GET` | `0x23` | B | −0 +1 |
| 4 | `0x041` | `GLOBAL_SET` | `0x24` | B | −1 +0 |
| 5 | `0x051` | `I32_CONST` | `0x41` | B | −0 +1 |
| 6 | `0x061` | `I64_CONST` | `0x42` | imm64 (128-bit form) | −0 +1 |

**LOAD** (class 2)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x002` | `I32_LOAD8_U` | `0x2D` | AB | −1 +1 |
| 1 | `0x012` | `I32_LOAD16_U` | `0x2F` | AB | −1 +1 |
| 2 | `0x022` | `I32_LOAD` | `0x28` | AB | −1 +1 |
| 4 | `0x042` | `I32_LOAD8_S` | `0x2C` | AB | −1 +1 |
| 5 | `0x052` | `I32_LOAD16_S` | `0x2E` | AB | −1 +1 |
| 8 | `0x082` | `I64_LOAD8_U` | `0x31` | AB | −1 +1 |
| 9 | `0x092` | `I64_LOAD16_U` | `0x33` | AB | −1 +1 |
| 10 | `0x0A2` | `I64_LOAD32_U` | `0x35` | AB | −1 +1 |
| 11 | `0x0B2` | `I64_LOAD` | `0x29` | AB | −1 +1 |
| 12 | `0x0C2` | `I64_LOAD8_S` | `0x30` | AB | −1 +1 |
| 13 | `0x0D2` | `I64_LOAD16_S` | `0x32` | AB | −1 +1 |
| 14 | `0x0E2` | `I64_LOAD32_S` | `0x34` | AB | −1 +1 |

**STORE** (class 3)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x003` | `I32_STORE8` | `0x3A` | AB | −2 +0 |
| 1 | `0x013` | `I32_STORE16` | `0x3B` | AB | −2 +0 |
| 2 | `0x023` | `I32_STORE` | `0x36` | AB | −2 +0 |
| 8 | `0x083` | `I64_STORE8` | `0x3C` | AB | −2 +0 |
| 9 | `0x093` | `I64_STORE16` | `0x3D` | AB | −2 +0 |
| 10 | `0x0A3` | `I64_STORE32` | `0x3E` | AB | −2 +0 |
| 11 | `0x0B3` | `I64_STORE` | `0x37` | AB | −2 +0 |

**CMP** (class 4)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x004` | `I32_EQZ` | `0x45` | – | −1 +1 |
| 1 | `0x014` | `I32_EQ` | `0x46` | – | −2 +1 |
| 2 | `0x024` | `I32_NE` | `0x47` | – | −2 +1 |
| 3 | `0x034` | `I32_LT_S` | `0x48` | – | −2 +1 |
| 4 | `0x044` | `I32_LT_U` | `0x49` | – | −2 +1 |
| 5 | `0x054` | `I32_GT_S` | `0x4A` | – | −2 +1 |
| 6 | `0x064` | `I32_GT_U` | `0x4B` | – | −2 +1 |
| 7 | `0x074` | `I32_LE_S` | `0x4C` | – | −2 +1 |
| 8 | `0x084` | `I32_LE_U` | `0x4D` | – | −2 +1 |
| 9 | `0x094` | `I32_GE_S` | `0x4E` | – | −2 +1 |
| 10 | `0x0A4` | `I32_GE_U` | `0x4F` | – | −2 +1 |
| 32 | `0x204` | `I64_EQZ` | `0x50` | – | −1 +1 |
| 33 | `0x214` | `I64_EQ` | `0x51` | – | −2 +1 |
| 34 | `0x224` | `I64_NE` | `0x52` | – | −2 +1 |
| 35 | `0x234` | `I64_LT_S` | `0x53` | – | −2 +1 |
| 36 | `0x244` | `I64_LT_U` | `0x54` | – | −2 +1 |
| 37 | `0x254` | `I64_GT_S` | `0x55` | – | −2 +1 |
| 38 | `0x264` | `I64_GT_U` | `0x56` | – | −2 +1 |
| 39 | `0x274` | `I64_LE_S` | `0x57` | – | −2 +1 |
| 40 | `0x284` | `I64_LE_U` | `0x58` | – | −2 +1 |
| 41 | `0x294` | `I64_GE_S` | `0x59` | – | −2 +1 |
| 42 | `0x2A4` | `I64_GE_U` | `0x5A` | – | −2 +1 |

**ALU** (class 5)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x005` | `I32_CLZ` | `0x67` | – | −1 +1 |
| 1 | `0x015` | `I32_CTZ` | `0x68` | – | −1 +1 |
| 2 | `0x025` | `I32_POPCNT` | `0x69` | – | −1 +1 |
| 3 | `0x035` | `I32_ADD` | `0x6A` | – | −2 +1 |
| 4 | `0x045` | `I32_SUB` | `0x6B` | – | −2 +1 |
| 5 | `0x055` | `I32_MUL` | `0x6C` | – | −2 +1 |
| 6 | `0x065` | `I32_DIV_S` | `0x6D` | – | −2 +1 |
| 7 | `0x075` | `I32_DIV_U` | `0x6E` | – | −2 +1 |
| 8 | `0x085` | `I32_REM_S` | `0x6F` | – | −2 +1 |
| 9 | `0x095` | `I32_REM_U` | `0x70` | – | −2 +1 |
| 10 | `0x0A5` | `I32_AND` | `0x71` | – | −2 +1 |
| 11 | `0x0B5` | `I32_OR` | `0x72` | – | −2 +1 |
| 12 | `0x0C5` | `I32_XOR` | `0x73` | – | −2 +1 |
| 13 | `0x0D5` | `I32_SHL` | `0x74` | – | −2 +1 |
| 14 | `0x0E5` | `I32_SHR_S` | `0x75` | – | −2 +1 |
| 15 | `0x0F5` | `I32_SHR_U` | `0x76` | – | −2 +1 |
| 16 | `0x105` | `I32_ROTL` | `0x77` | – | −2 +1 |
| 17 | `0x115` | `I32_ROTR` | `0x78` | – | −2 +1 |
| 32 | `0x205` | `I64_CLZ` | `0x79` | – | −1 +1 |
| 33 | `0x215` | `I64_CTZ` | `0x7A` | – | −1 +1 |
| 34 | `0x225` | `I64_POPCNT` | `0x7B` | – | −1 +1 |
| 35 | `0x235` | `I64_ADD` | `0x7C` | – | −2 +1 |
| 36 | `0x245` | `I64_SUB` | `0x7D` | – | −2 +1 |
| 37 | `0x255` | `I64_MUL` | `0x7E` | – | −2 +1 |
| 38 | `0x265` | `I64_DIV_S` | `0x7F` | – | −2 +1 |
| 39 | `0x275` | `I64_DIV_U` | `0x80` | – | −2 +1 |
| 40 | `0x285` | `I64_REM_S` | `0x81` | – | −2 +1 |
| 41 | `0x295` | `I64_REM_U` | `0x82` | – | −2 +1 |
| 42 | `0x2A5` | `I64_AND` | `0x83` | – | −2 +1 |
| 43 | `0x2B5` | `I64_OR` | `0x84` | – | −2 +1 |
| 44 | `0x2C5` | `I64_XOR` | `0x85` | – | −2 +1 |
| 45 | `0x2D5` | `I64_SHL` | `0x86` | – | −2 +1 |
| 46 | `0x2E5` | `I64_SHR_S` | `0x87` | – | −2 +1 |
| 47 | `0x2F5` | `I64_SHR_U` | `0x88` | – | −2 +1 |
| 48 | `0x305` | `I64_ROTL` | `0x89` | – | −2 +1 |
| 49 | `0x315` | `I64_ROTR` | `0x8A` | – | −2 +1 |

**CONV** (class 6)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x006` | `I32_WRAP_I64` | `0xA7` | – | −1 +1 |
| 1 | `0x016` | `I64_EXTEND_I32_S` | `0xAC` | – | −1 +1 |
| 2 | `0x026` | `I64_EXTEND_I32_U` | `0xAD` | – | −1 +1 |
| 3 | `0x036` | `I32_EXTEND8_S` | `0xC0` | – | −1 +1 |
| 4 | `0x046` | `I32_EXTEND16_S` | `0xC1` | – | −1 +1 |
| 5 | `0x056` | `I64_EXTEND8_S` | `0xC2` | – | −1 +1 |
| 6 | `0x066` | `I64_EXTEND16_S` | `0xC3` | – | −1 +1 |
| 7 | `0x076` | `I64_EXTEND32_S` | `0xC4` | – | −1 +1 |

**FLT** (class 7)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x007` | `F32_ABS` | `0x8B` | – | −1 +1 |
| 1 | `0x017` | `F32_NEG` | `0x8C` | – | −1 +1 |
| 2 | `0x027` | `F32_CEIL` | `0x8D` | – | −1 +1 |
| 3 | `0x037` | `F32_FLOOR` | `0x8E` | – | −1 +1 |
| 4 | `0x047` | `F32_TRUNC` | `0x8F` | – | −1 +1 |
| 5 | `0x057` | `F32_NEAREST` | `0x90` | – | −1 +1 |
| 6 | `0x067` | `F32_SQRT` | `0x91` | – | −1 +1 |
| 7 | `0x077` | `F32_ADD` | `0x92` | – | −2 +1 |
| 8 | `0x087` | `F32_SUB` | `0x93` | – | −2 +1 |
| 9 | `0x097` | `F32_MUL` | `0x94` | – | −2 +1 |
| 10 | `0x0A7` | `F32_DIV` | `0x95` | – | −2 +1 |
| 11 | `0x0B7` | `F32_MIN` | `0x96` | – | −2 +1 |
| 12 | `0x0C7` | `F32_MAX` | `0x97` | – | −2 +1 |
| 13 | `0x0D7` | `F32_COPYSIGN` | `0x98` | – | −2 +1 |
| 14 | `0x0E7` | `F32_EQ` | `0x5B` | – | −2 +1 |
| 15 | `0x0F7` | `F32_NE` | `0x5C` | – | −2 +1 |
| 16 | `0x107` | `F32_LT` | `0x5D` | – | −2 +1 |
| 17 | `0x117` | `F32_GT` | `0x5E` | – | −2 +1 |
| 18 | `0x127` | `F32_LE` | `0x5F` | – | −2 +1 |
| 19 | `0x137` | `F32_GE` | `0x60` | – | −2 +1 |
| 32 | `0x207` | `F64_ABS` | `0x99` | – | −1 +1 |
| 33 | `0x217` | `F64_NEG` | `0x9A` | – | −1 +1 |
| 34 | `0x227` | `F64_CEIL` | `0x9B` | – | −1 +1 |
| 35 | `0x237` | `F64_FLOOR` | `0x9C` | – | −1 +1 |
| 36 | `0x247` | `F64_TRUNC` | `0x9D` | – | −1 +1 |
| 37 | `0x257` | `F64_NEAREST` | `0x9E` | – | −1 +1 |
| 38 | `0x267` | `F64_SQRT` | `0x9F` | – | −1 +1 |
| 39 | `0x277` | `F64_ADD` | `0xA0` | – | −2 +1 |
| 40 | `0x287` | `F64_SUB` | `0xA1` | – | −2 +1 |
| 41 | `0x297` | `F64_MUL` | `0xA2` | – | −2 +1 |
| 42 | `0x2A7` | `F64_DIV` | `0xA3` | – | −2 +1 |
| 43 | `0x2B7` | `F64_MIN` | `0xA4` | – | −2 +1 |
| 44 | `0x2C7` | `F64_MAX` | `0xA5` | – | −2 +1 |
| 45 | `0x2D7` | `F64_COPYSIGN` | `0xA6` | – | −2 +1 |
| 46 | `0x2E7` | `F64_EQ` | `0x61` | – | −2 +1 |
| 47 | `0x2F7` | `F64_NE` | `0x62` | – | −2 +1 |
| 48 | `0x307` | `F64_LT` | `0x63` | – | −2 +1 |
| 49 | `0x317` | `F64_GT` | `0x64` | – | −2 +1 |
| 50 | `0x327` | `F64_LE` | `0x65` | – | −2 +1 |
| 51 | `0x337` | `F64_GE` | `0x66` | – | −2 +1 |

**FCV** (class 8)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x008` | `I32_TRUNC_F32_S` | `0xA8` | – | −1 +1 |
| 1 | `0x018` | `I32_TRUNC_F32_U` | `0xA9` | – | −1 +1 |
| 2 | `0x028` | `I32_TRUNC_F64_S` | `0xAA` | – | −1 +1 |
| 3 | `0x038` | `I32_TRUNC_F64_U` | `0xAB` | – | −1 +1 |
| 4 | `0x048` | `I64_TRUNC_F32_S` | `0xAE` | – | −1 +1 |
| 5 | `0x058` | `I64_TRUNC_F32_U` | `0xAF` | – | −1 +1 |
| 6 | `0x068` | `I64_TRUNC_F64_S` | `0xB0` | – | −1 +1 |
| 7 | `0x078` | `I64_TRUNC_F64_U` | `0xB1` | – | −1 +1 |
| 8 | `0x088` | `F32_CONVERT_I32_S` | `0xB2` | – | −1 +1 |
| 9 | `0x098` | `F32_CONVERT_I32_U` | `0xB3` | – | −1 +1 |
| 10 | `0x0A8` | `F32_CONVERT_I64_S` | `0xB4` | – | −1 +1 |
| 11 | `0x0B8` | `F32_CONVERT_I64_U` | `0xB5` | – | −1 +1 |
| 12 | `0x0C8` | `F32_DEMOTE_F64` | `0xB6` | – | −1 +1 |
| 13 | `0x0D8` | `F64_CONVERT_I32_S` | `0xB7` | – | −1 +1 |
| 14 | `0x0E8` | `F64_CONVERT_I32_U` | `0xB8` | – | −1 +1 |
| 15 | `0x0F8` | `F64_CONVERT_I64_S` | `0xB9` | – | −1 +1 |
| 16 | `0x108` | `F64_CONVERT_I64_U` | `0xBA` | – | −1 +1 |
| 17 | `0x118` | `F64_PROMOTE_F32` | `0xBB` | – | −1 +1 |
| 18 | `0x128` | `I32_TRUNC_SAT_F32_S` | WPU only | – | −1 +1 |
| 19 | `0x138` | `I32_TRUNC_SAT_F32_U` | WPU only | – | −1 +1 |
| 20 | `0x148` | `I32_TRUNC_SAT_F64_S` | WPU only | – | −1 +1 |
| 21 | `0x158` | `I32_TRUNC_SAT_F64_U` | WPU only | – | −1 +1 |
| 22 | `0x168` | `I64_TRUNC_SAT_F32_S` | WPU only | – | −1 +1 |
| 23 | `0x178` | `I64_TRUNC_SAT_F32_U` | WPU only | – | −1 +1 |
| 24 | `0x188` | `I64_TRUNC_SAT_F64_S` | WPU only | – | −1 +1 |
| 25 | `0x198` | `I64_TRUNC_SAT_F64_U` | WPU only | – | −1 +1 |

**ATOM** (class 9)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x009` | `I32_ATOMIC_LOAD8_U` | `0xFE12` | AB | −1 +1 |
| 1 | `0x019` | `I32_ATOMIC_LOAD16_U` | `0xFE13` | AB | −1 +1 |
| 2 | `0x029` | `I32_ATOMIC_LOAD` | `0xFE10` | AB | −1 +1 |
| 4 | `0x049` | `I64_ATOMIC_LOAD8_U` | `0xFE14` | AB | −1 +1 |
| 5 | `0x059` | `I64_ATOMIC_LOAD16_U` | `0xFE15` | AB | −1 +1 |
| 6 | `0x069` | `I64_ATOMIC_LOAD32_U` | `0xFE16` | AB | −1 +1 |
| 7 | `0x079` | `I64_ATOMIC_LOAD` | `0xFE11` | AB | −1 +1 |
| 8 | `0x089` | `I32_ATOMIC_STORE8` | `0xFE19` | AB | −2 +0 |
| 9 | `0x099` | `I32_ATOMIC_STORE16` | `0xFE1A` | AB | −2 +0 |
| 10 | `0x0A9` | `I32_ATOMIC_STORE` | `0xFE17` | AB | −2 +0 |
| 12 | `0x0C9` | `I64_ATOMIC_STORE8` | `0xFE1B` | AB | −2 +0 |
| 13 | `0x0D9` | `I64_ATOMIC_STORE16` | `0xFE1C` | AB | −2 +0 |
| 14 | `0x0E9` | `I64_ATOMIC_STORE32` | `0xFE1D` | AB | −2 +0 |
| 15 | `0x0F9` | `I64_ATOMIC_STORE` | `0xFE18` | AB | −2 +0 |
| 16 | `0x109` | `I32_ATOMIC_RMW8_CMPXCHG_U` | `0xFE4A` | AB | −3 +1 |
| 17 | `0x119` | `I32_ATOMIC_RMW16_CMPXCHG_U` | `0xFE4B` | AB | −3 +1 |
| 18 | `0x129` | `I32_ATOMIC_RMW_CMPXCHG` | `0xFE48` | AB | −3 +1 |
| 20 | `0x149` | `I64_ATOMIC_RMW8_CMPXCHG_U` | `0xFE4C` | AB | −3 +1 |
| 21 | `0x159` | `I64_ATOMIC_RMW16_CMPXCHG_U` | `0xFE4D` | AB | −3 +1 |
| 22 | `0x169` | `I64_ATOMIC_RMW32_CMPXCHG_U` | `0xFE4E` | AB | −3 +1 |
| 23 | `0x179` | `I64_ATOMIC_RMW_CMPXCHG` | `0xFE49` | AB | −3 +1 |
| 26 | `0x1A9` | `MEMORY_ATOMIC_WAIT32` | `0xFE01` | AB | −3 +1 |
| 31 | `0x1F9` | `MEMORY_ATOMIC_WAIT64` | `0xFE02` | AB | −3 +1 |
| 34 | `0x229` | `MEMORY_ATOMIC_NOTIFY` | `0xFE00` | AB | −2 +1 |
| 40 | `0x289` | `ATOMIC_FENCE` | `0xFE03` | – | −0 +0 |

**RMW** (class 10)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x00A` | `I32_ATOMIC_RMW8_ADD_U` | `0xFE20` | AB | −2 +1 |
| 1 | `0x01A` | `I32_ATOMIC_RMW16_ADD_U` | `0xFE21` | AB | −2 +1 |
| 2 | `0x02A` | `I32_ATOMIC_RMW_ADD` | `0xFE1E` | AB | −2 +1 |
| 4 | `0x04A` | `I64_ATOMIC_RMW8_ADD_U` | `0xFE22` | AB | −2 +1 |
| 5 | `0x05A` | `I64_ATOMIC_RMW16_ADD_U` | `0xFE23` | AB | −2 +1 |
| 6 | `0x06A` | `I64_ATOMIC_RMW32_ADD_U` | `0xFE24` | AB | −2 +1 |
| 7 | `0x07A` | `I64_ATOMIC_RMW_ADD` | `0xFE1F` | AB | −2 +1 |
| 8 | `0x08A` | `I32_ATOMIC_RMW8_SUB_U` | `0xFE27` | AB | −2 +1 |
| 9 | `0x09A` | `I32_ATOMIC_RMW16_SUB_U` | `0xFE28` | AB | −2 +1 |
| 10 | `0x0AA` | `I32_ATOMIC_RMW_SUB` | `0xFE25` | AB | −2 +1 |
| 12 | `0x0CA` | `I64_ATOMIC_RMW8_SUB_U` | `0xFE29` | AB | −2 +1 |
| 13 | `0x0DA` | `I64_ATOMIC_RMW16_SUB_U` | `0xFE2A` | AB | −2 +1 |
| 14 | `0x0EA` | `I64_ATOMIC_RMW32_SUB_U` | `0xFE2B` | AB | −2 +1 |
| 15 | `0x0FA` | `I64_ATOMIC_RMW_SUB` | `0xFE26` | AB | −2 +1 |
| 16 | `0x10A` | `I32_ATOMIC_RMW8_AND_U` | `0xFE2E` | AB | −2 +1 |
| 17 | `0x11A` | `I32_ATOMIC_RMW16_AND_U` | `0xFE2F` | AB | −2 +1 |
| 18 | `0x12A` | `I32_ATOMIC_RMW_AND` | `0xFE2C` | AB | −2 +1 |
| 20 | `0x14A` | `I64_ATOMIC_RMW8_AND_U` | `0xFE30` | AB | −2 +1 |
| 21 | `0x15A` | `I64_ATOMIC_RMW16_AND_U` | `0xFE31` | AB | −2 +1 |
| 22 | `0x16A` | `I64_ATOMIC_RMW32_AND_U` | `0xFE32` | AB | −2 +1 |
| 23 | `0x17A` | `I64_ATOMIC_RMW_AND` | `0xFE2D` | AB | −2 +1 |
| 24 | `0x18A` | `I32_ATOMIC_RMW8_OR_U` | `0xFE35` | AB | −2 +1 |
| 25 | `0x19A` | `I32_ATOMIC_RMW16_OR_U` | `0xFE36` | AB | −2 +1 |
| 26 | `0x1AA` | `I32_ATOMIC_RMW_OR` | `0xFE33` | AB | −2 +1 |
| 28 | `0x1CA` | `I64_ATOMIC_RMW8_OR_U` | `0xFE37` | AB | −2 +1 |
| 29 | `0x1DA` | `I64_ATOMIC_RMW16_OR_U` | `0xFE38` | AB | −2 +1 |
| 30 | `0x1EA` | `I64_ATOMIC_RMW32_OR_U` | `0xFE39` | AB | −2 +1 |
| 31 | `0x1FA` | `I64_ATOMIC_RMW_OR` | `0xFE34` | AB | −2 +1 |
| 32 | `0x20A` | `I32_ATOMIC_RMW8_XOR_U` | `0xFE3C` | AB | −2 +1 |
| 33 | `0x21A` | `I32_ATOMIC_RMW16_XOR_U` | `0xFE3D` | AB | −2 +1 |
| 34 | `0x22A` | `I32_ATOMIC_RMW_XOR` | `0xFE3A` | AB | −2 +1 |
| 36 | `0x24A` | `I64_ATOMIC_RMW8_XOR_U` | `0xFE3E` | AB | −2 +1 |
| 37 | `0x25A` | `I64_ATOMIC_RMW16_XOR_U` | `0xFE3F` | AB | −2 +1 |
| 38 | `0x26A` | `I64_ATOMIC_RMW32_XOR_U` | `0xFE40` | AB | −2 +1 |
| 39 | `0x27A` | `I64_ATOMIC_RMW_XOR` | `0xFE3B` | AB | −2 +1 |
| 40 | `0x28A` | `I32_ATOMIC_RMW8_XCHG_U` | `0xFE43` | AB | −2 +1 |
| 41 | `0x29A` | `I32_ATOMIC_RMW16_XCHG_U` | `0xFE44` | AB | −2 +1 |
| 42 | `0x2AA` | `I32_ATOMIC_RMW_XCHG` | `0xFE41` | AB | −2 +1 |
| 44 | `0x2CA` | `I64_ATOMIC_RMW8_XCHG_U` | `0xFE45` | AB | −2 +1 |
| 45 | `0x2DA` | `I64_ATOMIC_RMW16_XCHG_U` | `0xFE46` | AB | −2 +1 |
| 46 | `0x2EA` | `I64_ATOMIC_RMW32_XCHG_U` | `0xFE47` | AB | −2 +1 |
| 47 | `0x2FA` | `I64_ATOMIC_RMW_XCHG` | `0xFE42` | AB | −2 +1 |

**BLK** (class 11)

| op | opcode (bits 11:2) | name | from Wasm | fields | stack |
|---|---|---|---|---|---|
| 0 | `0x00B` | `MEMORY_COPY` | `0xFC0A` | – | −3 +0 |
| 1 | `0x01B` | `MEMORY_FILL` | `0xFC0B` | – | −3 +0 |
| 2 | `0x02B` | `LENT_COPY` | WPU only | K | −3 +0 |

**Trap codes**

| code | name |
|---|---|
| 0 | `NONE` |
| 1 | `UNREACHABLE` |
| 2 | `DIV_ZERO` |
| 3 | `INT_OVERFLOW` |
| 4 | `BAD_CONVERSION` |
| 5 | `OOB_MEMORY` |
| 6 | `INDIRECT_OOB` |
| 7 | `INDIRECT_NULL` |
| 8 | `INDIRECT_TYPE` |
| 9 | `STACK_OVERFLOW` |
| 10 | `STACK_UNDERFLOW` |
| 11 | `LOCAL_OOB` |
| 12 | `GLOBAL_OOB` |
| 13 | `BAD_CALL_TARGET` |
| 14 | `CALL_DEPTH` |
| 15 | `FUEL` |
| 16 | `IMPORT_DENIED` |
| 17 | `CODE_OOB` |
| 18 | `ILLEGAL_OP` |
| 19 | `UNALIGNED_ATOMIC` |
<!-- END GENERATED: opcodes -->
