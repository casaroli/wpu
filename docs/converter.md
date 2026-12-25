# The converter (predecoder / loader)

*Agreed 2026-12-11. Decisions are referenced as D-xxx from `decisions.md`.*

## 1. What it is, and what it is not

The converter turns a validated `.wasm` module into a **WPU image**.

It is **not a translator** in the Wasmtime/Wasmer sense, which compiles Wasm into
x86/ARM machine code and discards the original program. Ours **keeps the Wasm
program and its semantics**: the same instructions in the same order, and the same
stack machine. It only changes the **encoding**, so that hardware can fetch it
efficiently, and it **makes explicit what Wasm leaves implicit**: branch target
addresses and the stack adjustments of branches.

It runs **anywhere**: on the board's A53 (PYNQ), on the development host, or ahead
of time on a build server. It is **not trusted for isolation** (D-008), see §6.

## 2. Pipeline (single pass per function)

1. **Parse** the module sections: type, import, function, table, memory, global,
   export, start, element, data count, code, data, and custom sections (DWARF debug
   info is passed through).
2. **Validate** exactly per the Wasm spec validation algorithm, restricted to our
   feature profile. Unsupported features are **rejected with a clear message**
   (D-012). Validation tracks the operand-stack height at every instruction, which
   is what makes step 3 possible. During development every test module is
   cross-checked against `wasm-tools validate` (D-011).
3. **Emit** the WPU image (§4) using the encoding in §5.

Language: **Python first** (it runs on PYNQ and shares the test harness with
cocotb and wasmtime), **Rust later** for speed and for embedding in host runtimes (D-010).
Implemented in `sw/wpu/convert.py` (M1): `python -m wpu convert|disasm|run`.

**Test-only permissive mode** (`convert(..., permissive=True)`, D-035): functions
that use features outside the profile become trapping stubs, whose addresses are
listed in `image.stub_pcs`, so a test can tell "reached a stub" from a real trap. It lets the official spec tests exercise
the integer code in files that also contain floats. Never used for real images.

## 3. What the converter does to the code

| Wasm construct | Converter output |
|---|---|
| `block`, `loop`, `end` (not function end) | **nothing**: no run-time effect. Loop start = address of the next instruction. Wasmtime's fuel metering also charges these 0, so instruction counts stay comparable |
| `br L` / `br_if L` backward (to a `loop`) | jump to the known loop-start address |
| `br L` / `br_if L` forward (out of a `block`/`if`) | jump with a **fixup**, patched when the matching `end` is reached (one-pass assembler technique) |
| Stack effect of a branch | the converter knows the stack height. If no cleanup is needed (the common case for compiler output), it emits a **plain jump** (keep = drop = 0). Otherwise `BR target, keep=k, drop=d`: discard the d values under the top k (D-031; an earlier draft used a frame-relative height) |
| `br_table` | `BR_TABLE n` followed by n+1 entries in `BR` format (target, keep, drop) |
| function entry | **`ENTER params, locals, results`**: the landing pad every call must hit (D-032) |
| `if` / `else` | `if` → jump-if-zero to the else part (or end); `else` → unconditional jump to end |
| function `end` / `return` | `RETURN` with result count |
| unreachable code after `br`/`return`/`unreachable` | **dropped** (dead code) |
| `call f` (defined function) | `CALL` with the **direct entry address** of f's `ENTER` (no table lookup) |
| `call f` (import) | `HOSTCALL import_index` (checked by hardware against the context's capability bitmap); imports from the 62nd on: `HOSTCALL 61`, the index as the last argument, checked by the manager (D-100). Imports reachable through the table, exports or `start` also get a stub `ENTER; LOCAL_GET…; HOSTCALL; RETURN` |
| `call_indirect` | `CALL_INDIRECT type_id, table`. Hardware checks the table bounds and the entry's type ID |
| `return_call f` / `return_call_indirect` | `RETURN_CALL` / `RETURN_CALL_INDIRECT` with K = the argument count (D-068). An import, or more than 15 arguments, becomes the call followed by `RETURN` (same results, the frame stays) |
| `ref.null func` / `ref.is_null` / `ref.func f` | a funcref is a 64-bit table entry (`entry pc | type ID << 32`; null = `0xFFFF_FFFF_FFFF`): `I64_CONST`, `I64_CONST null; I64_EQ`, and an `I64_CONST` patched with f's entry once the code is laid out. `ref.func` needs f declared (element segment, export or global) |
| `table.get/set/size/grow/fill`, `table.init`, `table.copy`, `elem.drop`, `memory.init`, `data.drop` | calls of the manager's internal import `wpu:internal.bulk` (host-call 62): the operands, then the op and the segment index (D-068). The image keeps every data and element segment by index |
| `memory.copy`, `memory.fill` | `MEMORY_COPY`, `MEMORY_FILL`: one instruction that the core executes a line at a time (`isa.md` §3, D-106) |
| atomics (`0xFE`, threads, R2) | classes `ATOM` and `RMW` (`isa.md` §3, D-075); the memarg's alignment must equal the natural one. A wait on a memory that is not shared becomes `UNREACHABLE` |
| a shared memory, or an imported one (`env.memory`, what Rust threads use) | the image's memory section adds a shared flag and the import's name; the manager creates the memory with the import's limits (R2) |
| constants | fixed-width immediates (no LEB128 in the image) |
| float operations | the core's FLT and FCV instructions (`--floats unit`, the default), or calls of software routines (`--floats soft`, below) |
| opcodes | **renumbered for the hardware**: `0xFC`-prefixed ops are folded in, and related ops are grouped so opcode bits select the functional unit and operation directly |

**Type IDs:** structurally identical function signatures are canonicalized to one
ID, so the `call_indirect` type check is a single equality comparison.

### Software floats (D-108)

For a core without the float unit (D-107), `--floats soft` makes each float operation a
call of a routine in integer code, and the converter adds the routines the program
uses, and only those, to its image. Loads, stores, constants, `reinterpret`, `abs` and
`neg` need no routine.

- **The routines** are our own C, `sw/softfloat/softfloat.c`, compiled to
  `sw/wpu/softfloat.wasm` (13.6 KB, by `sw/softfloat/build.sh`; the file is in the
  repository, so converting needs no compiler). They have no memory, no tables and no
  calls out, so they add nothing a program could reach.
- **The same results as the unit**, bit for bit: one rounding, to nearest even, with
  subnormals, and one canonical NaN (`sw/wpu/flt.py`). A program cannot tell which it
  got, except by time.
- **The same traps.** A float-to-integer routine that meets a NaN ends in
  `UNREACHABLE` with B = 1, which traps `BAD_CONVERSION`; one out of range divides the
  smallest integer by −1, which traps `INT_OVERFLOW`. Such a trap
  has no Wasm offset: the routine is nowhere in the program's Wasm.
- **Which one an image needs** is a flag in its header (`FLAG_FLOAT_UNIT`): set if it
  has any FLT or FCV instruction. `wpu-run` converts again with software floats when the
  daemon answers that the core has no unit (`mgr.md`).
- **Checked** by `sw/softfloat/check.c` against the host's own floats (60 million
  operations a run, special values included), by `tests/sw/test_softfloat.py` against
  `flt.py` through the converter and the model, and by the official float spec tests
  converted with software floats.

### Worked example: factorial loop (from the SeoulTech ASP-DAC 2026 slides)

Wasm (34 bytes):
```
  i32.const 1      local.set 1
  block
    loop
      local.get 0   i32.eqz   br_if 1
      local.get 1   local.get 0   i32.mul   local.set 1
      local.get 0   i32.const 1   i32.sub   local.set 0
      br 0
    end
  end
  local.get 1
end
```
WPU image:
```
pc  instruction
 0  I32_CONST 1
 1  LOCAL_SET 1
                      (block, loop: nothing; loop start = pc 2)
 2  LOCAL_GET 0
 3  I32_EQZ
 4  BR_IF  → 14       (stack already at block-entry height → plain conditional jump)
 5  LOCAL_GET 1
 6  LOCAL_GET 0
 7  I32_MUL
 8  LOCAL_SET 1
 9  LOCAL_GET 0
10  I32_CONST 1
11  I32_SUB
12  LOCAL_SET 0
13  JMP    → 2
                      (end, end: nothing)
14  LOCAL_GET 1
15  RETURN 1
```
Size: 16 × 8 B = 128 B in full forms; 16 × 4 B = **64 B** with compact forms
(about 2× the original).

## 4. The WPU image

| Part | Contents |
|---|---|
| Header | magic, image format version, converter version, feature profile, flags (which encodings are used, debug build yes/no) |
| Code | the encoded instructions |
| Function table | per function: entry address, n_params, n_locals, n_results, max stack depth, type ID. **Manager metadata only** (exports, invocation); the hardware never reads it (D-032) |
| Type table | canonical type IDs |
| Globals | initial values and mutability |
| Memory | initial and maximum size (pages) |
| Data segments | contents copied into linear memory at instantiation |
| Indirect-call table | initial size and maximum; it starts all-null |
| Element segments | (offset, [(entry pc, type ID) or null]); applied by the manager at instantiation, before data segments, bounds-checked (D-033) |
| Imports | import index → (module, name, signature). The **trusted manager** decides which ones a context may call (capability bitmap) |
| Exports, start | entry points |
| **PC → Wasm-offset map** | for traps, debugging, fuel accounting and DWARF source mapping (D-022) |
| Debug info | DWARF custom sections passed through (they reference Wasm byte offsets) |
| Signature | **later**: so the manager only loads images from a known converter (optional; isolation does not depend on it) |

## 5. Instruction encoding (D-005, D-006, D-007)

- **Every instruction has a full form**, the canonical encoding: **64 bits**, or
  **128 bits** for `i64.const`. An image that uses only full forms is the plain
  1:1 fixed-width version.
- **Common instructions also have compact forms**: **32 bits** now, possibly
  **16 bits** later. The **length is encoded in the leading bits** of every
  instruction (like RISC-V compressed instructions), so the hardware knows the
  size in the first cycle and **mixing forms needs no mode switch**.
- **The choice is per instruction, made by the converter.** All-full, all-compact
  and mixed images are all valid. We rejected per-region modes (like ARM/Thumb
  interworking, which AArch64 dropped) because they need a mode flag and switching
  rules at every call, return and branch.
- **Hardware:** the fetch unit reads **aligned 64-bit chunks** (never byte by byte)
  into a small buffer. An **expander** at the front turns compact forms into
  full forms, so the rest of the pipeline only ever sees full forms.
- **Why the converter wants this freedom:**
  1. *Forward branches*: the target distance is unknown when the branch is emitted.
     A fast converter uses the full form; an optimizing one emits the compact form
     and **relaxes** (widens) it if it doesn't fit.
  2. *Loop alignment*: pad with full forms so a hot loop's first instruction is
     64-bit aligned and fetchable in one cycle after the back-jump.
  3. *Debugging*: all-full images are easy to read and diff, and they're required
     for breakpoints in fused code (see `debugging.md`).
  4. *Measurement*: the same program both ways shows what compression buys.
- **Optional core build parameter:** a minimal WPU can omit the expander. A
  **capability register** tells the converter, which then emits full forms only.
- **Order of work:** full forms first (M2). The expander and compact forms come
  later as a self-contained addition.
- Exact bit layouts and the opcode map: **defined in `isa.md`** (D-013). Measured:
  ≈94 % of instructions fit a 32-bit compact form (same opcode + 20-bit field).

## 6. Trust model (D-008, D-009)

**The hardware must be safe when given *any* image, even random garbage.** It
enforces every boundary **between tenants** by itself, at run time, the way a CPU
stays safe whatever machine code it is given:

| Check (hardware, run time) | Trap |
|---|---|
| unknown / illegal opcode | `ILLEGAL_OP` |
| fetch or jump outside `[code_base, code_base+code_len)` | `CODE_OOB` |
| operand stack overflow **and underflow**, checked on every push/pop (one comparator) | `STACK_OVERFLOW` / `STACK_UNDERFLOW` |
| local index beyond the current frame | `LOCAL_OOB` |
| call target is not an `ENTER` instruction (D-032) | `BAD_CALL_TARGET` |
| `call_indirect` index ≥ table length / null entry | `INDIRECT_OOB` / `INDIRECT_NULL` |
| global index out of range | `GLOBAL_OOB` |
| `call_indirect` type ID mismatch | `INDIRECT_TYPE` |
| linear-memory access outside `[0, mem_bytes)`, with physical = `mem_base + ea` | `OOB_MEMORY` |
| host call not in the capability bitmap | `IMPORT_DENIED` |
| call depth beyond the call-stack limit | `CALL_DEPTH` |
| fuel exhausted | `FUEL` (or preempt) |

Return addresses live on a call stack that **only the hardware** can touch, so
guest code cannot forge them.

- **Trusted:** a small **manager** (allocates regions, writes context
  descriptors, grants capabilities and handles host calls), plus the hardware.
- **Not trusted for isolation:** the converter. It is the largest and most
  bug-prone component (parsing and validation is historically where Wasm-runtime
  security bugs live), so it is kept outside the trusted core. It can run on the
  tenant's own build machine, and images can be cached.
- **What still depends on the converter:** Wasm's *intra-module* guarantees, such
  as type safety. A buggy or malicious converter can make a tenant compute wrong
  answers **for itself only**. We still validate properly for correctness.
- **Verification of this property:** fuzz the hardware with random images and
  check that nothing escapes; prove it formally with SymbiYosys at M4.
- **Note:** this supersedes the earlier idea of a single stack check per call
  using the converter's `max_stack`. That relied on the converter; the per-push
  comparator does not (D-009).

## 7. Instruction fusion (later, M5)

Compilers emit recurring patterns that can become one instruction:

| Wasm sequence | Fused |
|---|---|
| `local.get a; local.get b; i32.add; local.set c` | `ADD L[c] = L[a] + L[b]` |
| `i32.eqz; br_if L` | `BR_IF_ZERO L` |
| `i32.lt_s; br_if L` | `BLT L` |
| `local.get p; i32.load offset=8` | `LOAD L[p]+8` |

- **Not in v0** (strict 1:1). The **encoding reserves opcode space** for fused ops.
- A fused instruction records **how many Wasm instructions it replaces**, so fuel
  stays exact. Only its last component can trap, so the trap location stays exact.
- It is **disabled in debug builds** and in functions being debugged, because you
  can't stop in the middle of a fused instruction.
- Caveat: heavy fusion turns the stack machine into something closer to a register
  machine. That's legitimate as long as the meaning is preserved, but it is the
  point where the design becomes more "translator"-like, so add it only when
  measurements justify it.

## 8. Feature profile v0 (D-012)

wasm32 MVP integer subset:
- i32/i64 arithmetic, comparisons, conversions between i32 and i64, shifts and
  rotates, clz/ctz/popcnt;
- div/rem with traps for divide-by-zero and overflow;
- `local.*`, `global.*`, `drop`, `select`;
- block/loop/if/else/br/br_if/br_table/return;
- `call`, `call_indirect` (with type check);
- loads and stores of all integer widths with sign/zero extension;
- `memory.size`, `memory.grow` (host-assisted, result logged for replay);
- `unreachable`, `nop`;
- imports as host calls.

Not in v0: floats, SIMD, bulk memory, reference types, multi-value, threads and
shared memory, GC, exceptions, tail calls, memory64. (Profile v1 and R2 have since
added all of these except SIMD, GC, exceptions and memory64.) Guests are built with
`clang --target=wasm32 -mcpu=mvp -nostdlib`, or Rust `wasm32-unknown-unknown`
with `target-cpu=mvp`.

## 9. Raw-bytes alternatives (kept on record)

| | A: raw bytes | B: raw bytes + side table | **C: full predecode (chosen)** |
|---|---|---|---|
| Hardware fetches | original `.wasm` bytes | original bytes | encoded words |
| Branch resolution | hardware scans forward ("skip-walk", Kim et al.) | converter-built table indexed by branch location (similar to wasm-ic) | converter, address inside the instruction |
| LEB128 decoding in hardware | yes | yes | no |
| Hardware complexity / speed | highest / slowest | medium | lowest / fastest |
| Code size | 1× | ~1.3× | ~2× (compact) to ~4× (full) |

B can be added later as an alternative front end, since everything behind the
decoder is identical.
