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

## Where we are

**Release R1 is done** (December 2026):

- Unmodified C and Rust programs (WASI preview 1) run on the WPU as `./prog.wasm`.
- 8 programs run at once in hardware, and up to 16 are live with swapping.
- A program that misbehaves is stopped by the hardware. Isolation is proven
  formally and tested with hostile programs.
- One core at 100 MHz runs about 80 million Wasm instructions per second while
  using almost no CPU on the ARM side.

**Next: R2, threads.** Then the component model (R3), several cores (R4) and a
faster clock (R5). See [the roadmap](docs/roadmap.md).

## Start here

| If you want to... | Read |
|---|---|
| see it work (a 15-minute demo against Wasmtime and WAMR) | [docs/demo.md](docs/demo.md) |
| understand how it works, with diagrams | [docs/r1.md](docs/r1.md) |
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
| `make test-rtl` | simulation of the hardware, in lockstep with the model, and of the manager and daemon on it | ~2.5 hours |
| `make formal` | the formal isolation proofs | minutes |
| `make wpu` | build the FPGA bitstream with Vivado | ~1 hour |
| `make board-mgrd` | install the daemon on the board: `./prog.wasm` works | 1 minute |
| `make board-daemon` | check the daemon on the board against the model | 1 minute |
| `make board-demo` | install the demo ([docs/demo.md](docs/demo.md)) | 1 minute |
| `make board-test` | the whole hardware test corpus on the board | 20 minutes |

You need Vivado 2025.1 (for the bitstream), Verilator, Yosys/SymbiYosys, clang with
wasi-sdk, Rust, wabt and wasm-tools, and Python
(`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`). Versions and
setup: [docs/toolchain.md](docs/toolchain.md). The board: an Ultra96-v2 with PYNQ
3.0.1, reachable by `ssh xilinx@192.168.3.1` over USB
([docs/hardware/ultra96-v2.md](docs/hardware/ultra96-v2.md)).

## All documents

| Document | Contents |
|---|---|
| [demo.md](docs/demo.md) | The demo: the WPU against Wasmtime and WAMR, step by step |
| [r1.md](docs/r1.md) | R1 explained: the parts, how a program runs, isolation, verification |
| [roadmap.md](docs/roadmap.md) | Where we are and where we are going |
| [r2.md](docs/r2.md) | R2 (threads): the design |
| [ideas.md](docs/ideas.md) | Ideas and explorations: questions explored, not decisions or plans |
| [decisions.md](docs/decisions.md) | Every design decision, with its reasons |
| [core.md](docs/core.md) | The core's hardware in detail: pools, contexts, pipeline, caches, registers, proofs |
| [isa.md](docs/isa.md) | The WPU instruction set |
| [converter.md](docs/converter.md) | The converter and the image format |
| [mgr.md](docs/mgr.md) | The native manager, the daemon and `wpu-run` |
| [wasi.md](docs/wasi.md) | WASI on the WPU |
| [debugging.md](docs/debugging.md) | Halting, stepping, breakpoints, replay and reverse stepping |
| [benchmarks.md](docs/benchmarks.md) | Every measurement, with dates and builds |
| [toolchain.md](docs/toolchain.md) | Tools, versions, how to rebuild |
| [hardware/ultra96-v2.md](docs/hardware/ultra96-v2.md) | Board bring-up notes |
| [research/prior-art.md](docs/research/prior-art.md) | Other WebAssembly hardware, and how the WPU differs |
| [prototype-plan.md](docs/prototype-plan.md) | The original plan (milestones M0–M6); history, superseded by the roadmap |

> Naming: "WPU" is also used by Kim et al. (ASP-DAC 2026) for a single-tenant
> pipelined Wasm core; see [prior-art.md](docs/research/prior-art.md).
