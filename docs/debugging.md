# Debugging, record/replay and reverse stepping

*Agreed 2026-12-11. Decisions D-017 to D-022 in `decisions.md`.*

There are two kinds of debugging, for two audiences:
1. **Debugging Wasm programs running on the WPU**: for users, and for us.
2. **Debugging the WPU hardware itself**: for us, during development.

## 1. Program debugging

### 1.1 Per-context controls (available only to the host)

| Feature | Mechanism |
|---|---|
| **Halt / resume** | a `HALTED` context state next to READY/RUNNING/HOSTCALL/TRAPPED/DONE/PREEMPTED. The scheduler skips halted contexts, so **the other tenants keep running** |
| **Single-step** | CTRL.step: the context stops after each retired instruction; CTRL.stop + STOP: run to instruction N (D-040) |
| **Breakpoints** | both kinds. (a) **Software:** a reserved `BRK` opcode the debugger writes into the context's code region. (b) **Hardware (M4):** 4 PC comparators, each tagged with a context, so nothing is patched (`Wpu.set_breakpoint`). RESUME steps over a breakpoint at the current pc |
| **Watchpoints** | **M4:** 2 comparators on the load/store unit, each with a context, an inclusive byte range and loads/stores: the context stops *after* the access (`Wpu.set_watchpoint`). DBG says which unit stopped it |
| **Inspect / modify** | host read/write of PC, operand stack, locals, globals, linear memory and call stack (backtraces). The host needs this access anyway for loading and host calls |
| **Trace buffer** (optional) | the last N retired PCs per context, for post-mortem analysis after a trap |
| **Counters** | per-context retired instructions (64-bit), cycles, stalls |

### 1.2 Source-level debugging
- Compilers emit DWARF in `.wasm` custom sections, keyed by **Wasm byte offsets**.
- The converter keeps the **WPU address → Wasm offset map**, so
  WPU address → Wasm offset → source line/variable works.
- Debugger front end: the host runs a stub speaking the **GDB remote serial
  protocol**. WAMR does source-level Wasm debugging this way, with LLDB plus Wasm
  extensions. **To check:** how much of that is in upstream LLDB today, and which
  client (LLDB or GDB) we target.
- Goal: run LLDB/GDB on a laptop and step through a program running on the WPU,
  over the network.

### 1.3 Interaction with the converter
- A debug image uses **full forms only, with no fusion**, for the whole module or
  just the functions being debugged. You cannot stop in the middle of a fused
  instruction. The per-instruction encoding choice (`converter.md` §5) makes this
  natural.
- `BRK` has a full form and a compact form, so it can replace either size.

### 1.4 Security: debugging must not bypass isolation
- Debug access is a **capability**, granted per context by the trusted manager
  (the DEBUG bit in the descriptor, M4, D-048). Step, STOP, breakpoints and
  watchpoints act only on contexts that have it, and `BRK` traps `ILLEGAL_OP`
  without it. Breakpoints and watchpoints carry a context, so debugging tenant A
  never stops or exposes tenant B. HALT stays available to the manager for every
  context.
- Debug writes (for example `BRK` into code) pass through the same hardware bounds
  checks as everything else.
- Single-stepping and counters give fine-grained timing, so only the program's
  owner may use them.
- **Build-time option:** a production build can leave debug support out entirely.

## 2. Record/replay and reverse stepping

### 2.1 Why it is practical for Wasm
A Wasm program is **deterministic**: same starting state, same execution. All
outside input reaches it through **host calls** (imports, WASI reads, clock,
randomness, `memory.grow` results), and in our design every host call goes
through the mailbox and the trusted host. Recording a run is therefore just
**logging host-call results**, which is a software job.

### 2.2 Mechanism
1. **Checkpoints:** periodically (for example every 10^6 instructions), save the
   context: PC, stacks, locals, globals, call stack and linear memory.
2. **Log:** every host-call result, **including all data the host writes into
   linear memory** while servicing the call (for example file-read buffers), and
   `memory.grow` results.
3. **Step back k instructions:** restore the last checkpoint before the target and
   run forward, feeding the logged host results. Stop at retired count N − k
   with the STOP register (D-040; M3 does this from Python: `wpu.device.Session`).

### 2.3 Hardware requirements

| Need | Hardware |
|---|---|
| exact position in time | per-context **64-bit retired-instruction counter** |
| stop at exactly instruction N | **STOP register**: halt when RETIRED reaches it (M3, D-040; fuel stays a tenant budget) |
| save and restore snapshots | host read/write of all context state |
| cheap snapshots of large memories | **dirty bit per linear-memory page**, set on store and cleared by the host. Snapshots copy only changed pages (needed once memory is in DDR, M5) |
| determinism | **architecture rule (D-019):** an instruction's result depends only on the context's own state and host-call responses, never on timing, scheduling or other tenants |

Rough cost estimate (to be measured): at ~10^8 instructions/s and checkpoints
every 10^6 instructions, a backward step is a restore plus at most ~10 ms of
replay, which is interactive.

**Faster alternative for short distances (not planned):** a hardware **undo
log** that records the old value of every write in a ring buffer, for instant
stepping back over the last few thousand instructions without replay. It costs
more logic and on-chip memory. Add it only if replay turns out too slow.

### 2.4 Extra benefits of the same mechanism
- **Record in production, replay anywhere:** host-call logging is cheap enough to
  leave on. A tenant that trapped in production can be replayed exactly on the
  board, in the Python reference model, or in RTL simulation.
- **Verification:** the WPU and the Python model must produce identical traces for
  a recorded run, which strengthens lockstep checking (§3).
- **Snapshot and migrate:** pause a tenant, save it, and resume it on another core
  or another board (scheduling, failover).

### 2.5 Limits
- **Threads / shared memory** (Wasm threads proposal) break determinism. They are
  out of v0. If added, we'd also have to record the order of operations between
  threads, which is much harder.
- **Debugger support:** the GDB remote protocol has reverse-step and
  reverse-continue (`bs`/`bc`). Support on the LLDB side is more limited:
  **to check**.

## 3. Hardware debugging (development)
- **Simulation:** waveforms with Verilator (FST/VCD) in gtkwave, or xsim in Vivado.
- **On the board:** Vivado ILA to probe internal signals live.
- **Lockstep / commit-log comparison (the most valuable one):** the RTL and the
  Python reference model both emit one log line per retired instruction (context,
  PC, opcode, result, SP, trap), and we compare them line by line. A bug shows up
  at the exact instruction where they first disagree. Used in simulation. On the
  board (no log port), the core keeps a **commit signature**: a 64-bit hash of every
  commit-log line (SIG register, D-039), which must equal the model's after each call.
  The model's format (M1, `python -m wpu run --trace`):
  `<retired> <pc hex> <MNEMONIC> sp=<sp> tos=<top of stack hex | -> [M[<addr>]/<size>=<value>]`,
  where the last field appears for stores. `ENTER` is not a separate line: it is
  part of the call.

## 4. Schedule

| When | What |
|---|---|
| **Now (design)** | reserve the `HALTED` state, the `BRK` opcode and the debug capability bit. Guarantee host access to all context state. Keep the PC → Wasm-offset map in the converter. Adopt the determinism rule. 64-bit retired counter; stop-at-count via fuel |
| **M2–M3** | halt / step / inspect from Python; lockstep commit log. We need these to bring up the core |
| **M3–M4** | basic checkpoint and host-call log; reverse step from Python (**done in M3**: `Session` in `sw/wpu/device.py`, `notebooks/wpu_m3.ipynb`, since removed; `wpu_m4.ipynb` shows breakpoints) |
| **M4** | hardware breakpoints/watchpoints; debug capability checks (part of the isolation story) (**done**: `core.md` §3, `test_core.py::debug_units`, `notebooks/wpu_m4.ipynb`) |
| **M5** | dirty-page bits (with DDR memory) |
| **M5+** | GDB-remote stub, source-level debugging, reverse-step from GDB/LLDB |
