# WASI on the WPU: preview 1 (R1) and 0.2 (R3)

Unmodified programs built for `wasm32-wasip1` run on the WPU: an ordinary C program
built with wasi-sdk at default flags, and an ordinary Rust program built with cargo.
The same path works on the reference model, on the simulated core and on the board.

Since R2, threaded programs too: C with `-pthread` and Rust `std::thread`, built for
`wasm32-wasip1-threads`, through `wasi.thread-spawn` (wasi-threads). Each thread
runs in a hardware context of its own on the program's shared memory, with atomics
and wait/notify in the core ([r2.md](r2.md), [mgr.md](mgr.md)).

## How a WASI call runs

With `./prog.wasm` (D-069) the program's own process, `wpu-run`, serves its WASI
calls as the user who started it, in a sandbox; the daemon `wpu-mgrd` passes each
call on and writes the results back ([mgr.md](mgr.md), [r1.md](r1.md) §7). The steps
below are the Python manager's (`sw/wpu`), which the tests and notebooks use; the
functions and their behaviour are the same.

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

## WASI 0.2 (R3, D-095, D-096)

Programs built for `wasm32-wasip2` (Rust `cargo build --target wasm32-wasip2`, C with
wasi-sdk `--target=wasm32-wasip2`) are components. They run the same way,
`./prog.wasm`, and print what they print under Wasmtime. The design is in
[r3.md](r3.md).

- **Conversion.** `sw/wpu/component.py` takes the program module out of the component,
  checks its canonical options, and the image notes its two entry points: the
  `wasi:cli/run` export and the module's `cabi_realloc`.
- **The run's end.** `wasi:cli/run` returns a `result`: Ok exits with 0, Err with 1.
  `exit` and `exit-with-code` end the program as `proc_exit` does.
- **Results in the program's memory.** A function that returns a list or string asks
  the manager for memory; the manager calls the program's `cabi_realloc` in the
  stopped context (a nested call, D-095) and the function writes there. As the
  canonical ABI says, a list is allocated before its strings, and an import called
  from `cabi_realloc` traps.
- **Traps.** A bad handle, a pointer out of the memory or misaligned, and a string
  that is not UTF-8 trap `UNREACHABLE`, where preview 1 answers with an errno.

| Interface | Served | Notes |
|---|---|---|
| `wasi:cli` | arguments, environment, exit, stdio, terminals | `wpu-run`: a terminal if the stream is one |
| `wasi:io` | streams, `poll`, errors | writes are made at once, so a flush has nothing left to do; a file's error comes back with the write that failed |
| `wasi:clocks`, `wasi:random` | all | |
| `wasi:filesystem` | all | the native manager only (`fs.rs`'s sandboxed operations); the Python manager has no preopened directories |
| `wasi:sockets`, `wasi:http` | no | a call traps `IMPORT_DENIED` |

Any 0.2.x version of an interface is served: its minor versions only add.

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

## Segments, tables and tail calls (D-068)

- **Bulk import.** Passive data and element segments, `memory.init`, `data.drop`,
  `elem.drop` and the table-0 instructions (`table.get/set/size/grow/fill/init/copy`)
  are calls of a second internal import, `wpu:internal.bulk` (host-call index 62).
- **Segments in the image.** The image carries every segment by index (active ones
  empty: Wasm drops them once applied). The manager copies from it, bounds-checked
  first, so a trap writes nothing.
- **Who serves it.** Both managers: `sw/wpu/bulk.py`, and `Program::bulk` in
  `wpu-mgr`. It is deterministic, so replay executes it again instead of logging it.
- **Growing a table.** `table.grow` raises the context's `TABLE_LEN` inside a region
  reserved up to the table's declared maximum (at most 1,024 entries). An unbounded
  table cannot grow on the device: `table.grow` answers −1, which Wasm allows.
- **Function references** (`funcref` values, `ref.null`, `ref.is_null`, `ref.func`)
  are 64-bit table entries on the stack.
- **Tail calls** (`return_call`, `return_call_indirect`) are core instructions that
  reuse the frame.
- **Constant expressions.** Extended constant expressions (i32/i64 add, sub, mul,
  global.get) are evaluated by the converter.
- **Not supported yet:** several tables, `externref` and typed function references
  (with R3).
- **Test program:** `tests/wasi/segments.wat` exercises the segments and the table.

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

- The Python manager has no file system; the native one has ([mgr.md](mgr.md)).
- The bytes WASI writes into linear memory are not in the host-call log, so replay
  of a WASI program is not exact yet (D-019).
- Memory access goes through the host port, one 32-bit word per transaction. Direct
  DDR access from the manager is the R1 follow-up (`roadmap.md` §4).
