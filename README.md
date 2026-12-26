# WPU: a WebAssembly Processing Unit

The WPU is a processor that runs **WebAssembly in hardware**. It is built in the
FPGA of an Ultra96-v2 board, next to the board's ARM cores, which run Linux.

On that Linux, a WebAssembly program runs like any other program:

```
$ ./primecount.wasm 3000000
216816 primes below 3000000; the largest is 2999999
```

The WPU executes it. The ARM cores stay almost idle, and programs that do not
trust each other are kept apart by the hardware: each gets its own memory, stacks
and function table, and the core checks every access.

This is a research prototype.

## Why it is different

- **No runtime, no JIT, no trusted compiler.** The core executes a direct encoding of
  Wasm ([isa.md](docs/isa.md)), about 1.2 cycles per instruction, and makes every
  check Wasm requires itself: bounds, types, stack and call depth, indirect calls.
  A converter that produced a bad image would be stopped by the core's fence, a
  second, independent check on every memory access.
- **Isolation is proven, not promised.** SymbiYosys proves, by k-induction for every
  reachable state, that a program touches only its own regions, cannot change its
  own descriptor, wakes only waiters on its own memory, and, with the core's slots
  on, runs only in its own time ([core.md](docs/core.md) §5). Mutants of the RTL
  that break a check must each be caught by the proof or a test
  (`tools/mutate_core.py`).
- **Every program checked against a reference model, instruction by instruction.**
  The simulated core runs in lockstep with the Python model (one commit-log line per
  retired instruction, per context); the model agrees with Wasmtime and the official
  spec tests.
- **Threads in hardware.** Atomics, `wait` and `notify` run in the core: a
  contended hand-off between threads costs 1.3 µs, against 13 to 15 µs between OS
  threads under WAMR on the board's A53s, using 0.02 s of ARM CPU instead of up to
  3 s ([r2.md](docs/r2.md) §8).
- **Programs that share the core cannot see each other through it.** The core runs
  one program's domain at a time, in slots it times itself to the cycle, and
  empties both caches in a fixed pad between them; a save engine swaps contexts
  without the manager's timing showing. A cache-probing spy sees the same thing
  beside an idle program, one that fills the whole cache, and one that computes in
  bursts ([r2.md](docs/r2.md) §10). Programs on two cores share the memory's
  bandwidth, and a spy sees that (13%). `--isolate users` runs one user's programs at a
  time on all cores and takes it to 0.1% or less. What is known to be left, on one core
  too, is in [r4.md](docs/r4.md) §8.
- **Debuggable like a CPU.** Halt, single-step, hardware breakpoints and
  watchpoints per context, while the other programs keep running; every outside
  input is a logged host call, so a run can be replayed and stepped backwards
  ([debugging.md](docs/debugging.md)).

## Where we are

**R1 and R2 are done** (December 2026), and so is isolation on a shared core:

- Unmodified C and Rust programs (WASI preview 1, and components for WASI 0.2) run on
  the WPU as `./prog.wasm`, threaded ones too (`-pthread`, Rust `std::thread`, wasi-threads).
- 8 hardware contexts, and up to 16 live programs with swapping; threads of one
  program share its memory and nothing else does.
- A program that misbehaves is stopped by the hardware. Isolation is proven
  formally and tested with hostile programs.
- One core at 100 MHz runs about 80 million Wasm instructions per second while
  using almost no CPU on the ARM side.
- With the core's slots (VERSION 12, the default), four 4-thread programs at once
  on 8 contexts take 0.39 to 0.80 s each, and the spy above learns nothing.

**Built, the newest part: the component model (R3).** WASI 0.2 and 0.3 programs run, and
so do components made of several programs, each in a hardware context of its own,
that call each other's async functions, and SIGTERM ends a program cleanly
([docs/r3.md](docs/r3.md)).

**Under way: several cores (R4).** Two smaller cores fit on the Ultra96, each program runs on
one of them, and two programs take as long as one. A program with threads that is alone uses both
cores: 1.4 to 2 times as fast as on one large core for programs that compute, no gain for a token that
goes round ([docs/r4.md](docs/r4.md)). Calls between programs on different cores come next, then a
faster clock (R5) and the WPU on AWS F2 instances (R6). See [the roadmap](docs/roadmap.md).

## Start here

| If you want to... | Read |
|---|---|
| see it work (a 15-minute demo against Wasmtime and WAMR, threads included) | [docs/demo.md](docs/demo.md) |
| understand how it works, with diagrams | [docs/r1.md](docs/r1.md), then threads and isolation in [docs/r2.md](docs/r2.md) |
| know what comes next | [docs/roadmap.md](docs/roadmap.md) |
| know why something is the way it is | [docs/decisions.md](docs/decisions.md) |

## How it works, in one picture

```mermaid
flowchart LR
  A["./prog.wasm"] --> B["wpu-run<br/>(the program's process:<br/>its system calls)"]
  B <--> C["wpu-mgrd<br/>(the daemon that<br/>owns the WPU)"]
  C <--> D["WPU in the FPGA<br/>(runs the program,<br/>checks every access)"]
  D <--> E["DDR memory<br/>(each program's<br/>own buffer)"]
```

Linux recognizes the `.wasm` file and starts `wpu-run`. `wpu-run` converts the
module once (and caches it) and hands it to the daemon. The daemon loads it into
one of the WPU's hardware contexts and starts it. The WPU runs the program until it
needs the operating system, for example to print. Then the daemon passes the
request to `wpu-run`, which does it and answers, and the WPU continues.

## The repository

| Path | What is there |
|---|---|
| `rtl/` | The hardware: the WPU core (SystemVerilog) and its bus interface |
| `boards/ultra96v2/` | The board's top level, the Vivado build, and the files installed on the board |
| `sw/wpu/` | Python: the instruction set, the converter (`.wasm` → WPU image), the reference model, a manager for tests |
| `sw/wpu-mgr/` | Rust: the native manager, the daemon `wpu-mgrd` and the launcher `wpu-run` |
| `tests/` | Simulation tests of the hardware, software tests, test programs |
| `formal/` | Formal proofs of isolation (SymbiYosys) |
| `tools/` | Build helpers, board scripts, the demo script |
| `docs/` | Documentation (below) |
| `notebooks/` | The M4 demo notebook: eight tenants at once, driven from Python (`make board-notebook`) |

## Building and testing

Everything is driven by the `Makefile`. The main targets:

| Command | What it does | Time |
|---|---|---|
| `make test-sw` | converter and model against Wasmtime, the official spec tests | minutes |
| `make test-rtl` | simulation of the hardware, in lockstep with the model, and of the manager and daemon on it | ~6 hours |
| `make mutate` | break the RTL's checks one at a time; the proof or a test must catch each | hours |
| `make formal` | the formal isolation proofs | minutes |
| `make wpu` | build the FPGA bitstream with Vivado | ~1 hour |
| `make board-mgrd` | install the daemon on the board: `./prog.wasm` works | 1 minute |
| `make board-daemon` | check the daemon on the board against the model | 7 minutes |
| `make board-demo` | install the demo ([docs/demo.md](docs/demo.md)) | 1 minute |
| `make board-test` | the whole hardware test corpus on the board | 20 minutes |

You need Vivado 2025.1 (for the bitstream), Verilator, Yosys/SymbiYosys, clang with
wasi-sdk, Rust, wabt, wasm-tools and wac, and Python
(`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`). Versions and
setup: [docs/toolchain.md](docs/toolchain.md). The board: an Ultra96-v2 with PYNQ
3.0.1, reachable by `ssh xilinx@192.168.3.1` over USB
([docs/hardware/ultra96-v2.md](docs/hardware/ultra96-v2.md)).

## All documents

| Document | Contents |
|---|---|
| [demo.md](docs/demo.md) | The demo: the WPU against Wasmtime and WAMR, step by step |
| [r1.md](docs/r1.md) | R1 explained: the parts, how a program runs, isolation, verification |
| [roadmap.md](docs/roadmap.md) | Where we are and where we are going (R3 to R6) |
| [r4.md](docs/r4.md) | Several cores: what fits on which board, and the order of work |
| [r2.md](docs/r2.md) | R2 (threads): the design, the builds and what was measured; isolation between programs on a shared core (§10) |
| [ideas.md](docs/ideas.md) | Ideas and explorations: questions explored, not decisions or plans |
| [decisions.md](docs/decisions.md) | Every design decision, with its reasons |
| [core.md](docs/core.md) | The core's hardware in detail: pools, contexts, pipeline, caches, slots, the save engine, registers, proofs |
| [isa.md](docs/isa.md) | The WPU instruction set |
| [converter.md](docs/converter.md) | The converter and the image format |
| [mgr.md](docs/mgr.md) | The native manager, the daemon and `wpu-run`: threads, swapping, isolation modes |
| [wasi.md](docs/wasi.md) | WASI on the WPU |
| [debugging.md](docs/debugging.md) | Halting, stepping, breakpoints, replay and reverse stepping |
| [benchmarks.md](docs/benchmarks.md) | Every measurement, with dates and builds |
| [toolchain.md](docs/toolchain.md) | Tools, versions, how to rebuild |
| [hardware/ultra96-v2.md](docs/hardware/ultra96-v2.md) | Board bring-up notes |
| [research/prior-art.md](docs/research/prior-art.md) | Other WebAssembly hardware, and how the WPU differs |
| [prototype-plan.md](docs/prototype-plan.md) | The original plan (milestones M0–M6); history, superseded by the roadmap |

> Naming: "WPU" is also used by Kim et al. (ASP-DAC 2026) for a single-tenant
> pipelined Wasm core; see [prior-art.md](docs/research/prior-art.md).

## Licence

Apache License 2.0: see [LICENSE](LICENSE). The exception is
`boards/ultra96v2/binfmt_misc/binfmt_misc.c`: Linux v5.15.19's own file, unchanged,
built as a module for the board's kernel, under the Linux kernel's licence,
GPL-2.0-only.
