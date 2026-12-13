# WASI preview 1 on the WPU (R1)

Unmodified programs built for `wasm32-wasip1` run on the WPU: an ordinary C program
built with wasi-sdk at default flags, and an ordinary Rust program built with cargo.
The same path works on the reference model, on the simulated core and on the board.

## How a WASI call runs

1. The converter turns each import into a `HOSTCALL` with its index. Only the
   imports the manager grants are in the context's capability bitmap (D-010). A call
   to any other import traps `IMPORT_DENIED` in hardware.
2. At the `HOSTCALL` the context stops in state `HOSTCALL`, and the other contexts
   keep running. The manager's thread for that context reads the arguments from the
   operand stack.
3. `sw/wpu/wasi.py` runs the function against the context's linear memory, which is
   reached through the host port (`DeviceMemory`; on the model, `ModelMemory`). It
   writes the result and resumes the context.
4. `proc_exit` ends the run: the manager sets the stopped context back to READY. A
   function can also end its call with a trap (`Device.host_trap`: TRAP, then
   STATE = TRAPPED).

## Functions

| Group | Functions | Notes |
|---|---|---|
| args, environment | `args_*`, `environ_*` | given per instance |
| stdio | `fd_write`, `fd_read`, `fd_fdstat_get`, `fd_filestat_get`, `fd_close`, `fd_seek`, `fd_tell`, `fd_sync`, `fd_fdstat_set_flags` | fds 0–2 only; others answer BADF |
| file system | `fd_prestat_*`, `path_*`, `fd_readdir`, `fd_pread`/`pwrite`/`seek`/`filestat_*`, ... | native manager, in the tenant's sandboxed worker (`docs/mgr.md`): preopened directories (`--dir`, `--dir-ro`); the Python manager has none (BADF / NOTCAPABLE) |
| time, random | `clock_time_get`, `clock_res_get`, `random_get` | can be replaced by deterministic sources (tests) |
| scheduling, exit | `sched_yield`, `poll_oneoff` (clock subscriptions only), `proc_exit`, `proc_raise` (NOSYS) | |

## Floats

Profile v1 accepts f32/f64 (D-063).

- **The core's float unit (D-064):** the converter emits float operations as native
  instructions, run by `wpu_fpu`.
- **Native bit operations:** loads, stores, constants and reinterpretations.
- **Host path, kept as an option:** `convert(..., host_float=True)` turns each float
  operation into a call of the internal import `wpu:internal.float` (host-call
  index 63), computed by the manager with `sw/wpu/flt.py`. That path costs about
  15,000 cycles per operation on the board (`benchmarks.md`).
- **Shared reference:** the model executes the float instructions with the same
  `flt.py`. That code passes every float case in the spec suite.

## Bulk memory with segments

Passive data segments, `memory.init` and `data.drop` (D-068) are calls of a second
internal import, `wpu:internal.bulk` (host-call index 62). The image carries every
data segment by index (active ones empty: Wasm drops them once applied); the manager
copies from it, bounds-checked first, so a trap writes nothing. Both managers serve
it (`sw/wpu/bulk.py`, `Program::bulk` in `wpu-mgr`). It is deterministic, so replay
executes it again instead of logging it. `tests/wasi/segments.wat` exercises it.
Extended constant expressions (i32/i64 add, sub, mul, global.get) are evaluated by
the converter. Table instructions, passive element segments, several tables and
externref are not supported yet.

## Running

```
make wasi-progs                                   # build tests/wasi/* into build/board/wasi
.venv/bin/python tools/wasi_run.py --env USER=me build/board/wasi/primes.wasm 20000
.venv/bin/python tools/wasi_run.py --stdin - build/board/wasi/textstats.wasm < file.txt
sudo python3 wasi_run.py --board wasi/primes.wasm     # on the board
sudo python3 wasi_demo.py                             # on the board: the R1 demo
```

`tools/board/wasi_demo.py` runs seven tenants at once, one per hardware context:
- the C program twice, with different input;
- the Rust program twice;
- the hand-written `hello.wat`;
- two hostile tenants:
  - `snoop` walks out of its memory and must trap `OOB_MEMORY`;
  - `spin` never stops and must end on `FUEL`.

Each well-behaved tenant must print exactly what it prints when it runs alone. The
fence and DDR-window counters must stay at 0. Tenants running the same program share
one code region: the core never writes code, and each descriptor bounds its own
fetches.

Tests: `tests/sw/test_flt.py` (floats against the spec) and the core test `wasi`.
The core test compares the hand-written, C and Rust programs on the core against the
model.

## Limits (to do)

- No file system: preopens and `path_*` come next, backed by a directory per tenant.
- The bytes WASI writes into linear memory are not in the host-call log, so replay
  of a WASI program is not exact yet (D-019).
- Memory access goes through the host port, one 32-bit word per transaction. Direct
  DDR access from the manager is the R1 follow-up (`roadmap.md` §4).
- The manager is Python. The native manager is the last R1 item.
