# Benchmarks: the WPU against software runtimes (M5, D-053)

`make board-bench` runs `tools/bench/wpu_bench.py` on the Ultra96-v2. It copies the
runtime sources to the board and builds them there. The board has no internet;
the sources are cloned on the host into `build/third_party`.

## What runs

| Runtime | Version | How | Where |
|---|---|---|---|
| **WPU** | this repo | the overlay at 100 MHz; one hardware context | PL |
| WPU (host) | | the same call timed in Python around `Program.invoke` (manager + MMIO) | A53 + PL |
| Wasmtime | 51 (PyPI wheel) | Cranelift JIT, called from Python | A53 |
| WAMR classic | WAMR-2.4.6 | classic interpreter, embedded in `bench_rt.c` | A53 |
| WAMR fast | WAMR-2.4.6 | fast interpreter (pre-compiled to an internal format) | A53 |
| Wasm3 | v0.9.0 | interpreter (M3 threaded code), `-O3`, all functions compiled at load | A53 |
| native | gcc 11.2 `-O2` | the same C source compiled for the A53 | A53 |

The A53 clock is read from cpufreq at run time (to record with the results). WAMR's JIT and AOT tiers need LLVM on
aarch64 and are not built; Wasmtime stands in for the compiled tier.

## Programs and calls

The demo programs in `tests/programs` (C, `clang --target=wasm32 -mcpu=mvp`, one
64 KiB page), at -O2 and -O0:

| Benchmark | Setup (untimed) | Timed call |
|---|---|---|
| `fib_rec(25)` | | recursive Fibonacci: calls and returns |
| `fib_iter(93)` | | short loop, i64 |
| crc32 4 KiB | `init`, `fill(1234, 4096)` | table-driven CRC-32: loads, shifts, xor |
| sha256 4 KiB | `fill(4096)` | SHA-256: 32-bit ALU, rotates, loads and stores |
| sort 2048 | | `run(9, 2048)`: generate, quicksort, checksum |

## What is measured

- **compute**: the timed call alone, median of `--reps` repetitions (default 5;
  the WPU at least 3). For the WPU it is the core's cycle count divided by the PL
  clock, so it shows the hardware alone. "WPU (host)" adds the cost of driving it from
  Python over MMIO.
- **end to end**: from the module's bytes to the first result: parse, validate and
  compile or convert, instantiate, the setup calls and one timed call. For the WPU
  that includes the converter and the manager in Python on the A53.

Every runtime must return the same result as the native build, or the run fails.

## Results

Not run on the board yet (M5 step 2).
