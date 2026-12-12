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

## Results (2026-12-12, BUILD 0a3d1400, WPU 100 MHz, A53 1200 MHz)

Raw data: `build/ultra96v2/wpu/bench-results.json`, log `build/board-bench.log`.
All 10 benchmarks: every runtime returns the same result.

**Compute only, -O2**: time of the call, and how many times faster than the WPU:

| Benchmark | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|
| fib_rec(25) | 78.3 ms | 3.5 ms (22×) | 53.7 ms (1.5×) | 31.6 ms (2.5×) | 25.5 ms (3.1×) | 1.4 ms (57×) |
| crc32 4 KiB | 1.80 ms | 0.39 ms (4.6×) | 1.24 ms (1.5×) | 0.44 ms (4.1×) | 0.40 ms (4.5×) | 0.03 ms (58×) |
| sha256 4 KiB | 11.8 ms | 0.52 ms (23×) | 7.1 ms (1.7×) | 3.0 ms (3.9×) | 3.1 ms (3.8×) | 0.11 ms (111×) |
| sort 2048 | 17.0 ms | 0.77 ms (22×) | 10.4 ms (1.6×) | 3.8 ms (4.5×) | 4.1 ms (4.2×) | 0.23 ms (74×) |

At -O0 the picture is the same (WAMR classic 1.4–1.9×, Wasm3 3.7–5.4×, Wasmtime
15–60× faster than the WPU).

**Per clock cycle.** Cycles of each runtime's own clock per WPU instruction, -O2:
the WPU **2.1–2.6**, Wasm3 6.6–10, WAMR fast 6.1–12, WAMR classic 15–21, Wasmtime
(JIT) 1.1–1.4 (6 for crc32), native 0.2–0.5. Per cycle the WPU is about 3× the best
interpreters on the A53. But it runs at **100 MHz against 1200 MHz**, so in time
it is 1.5× slower than WAMR classic, ~4× slower than Wasm3 and WAMR fast, and ~22×
slower than Wasmtime.

**End to end** (bytes to first result): small calls are dominated by the WPU's
software path. The converter, the model's instantiation and the Python manager over
MMIO take about **45 ms** before anything runs (fib_iter: 46 ms in total, 8.5 µs of
it on the core). The interpreters start in 0.25–0.4 ms, and Wasmtime needs 7–25 ms
to compile (0.46 s for its first module, engine start included). Driving one call
from Python costs the WPU ~0.17 ms ("wpu (host)").

## What this means

- The WPU is not faster than software at this clock. Its per-cycle efficiency is
  real (no dispatch overhead, ~2.3 cycles per Wasm instruction) but a 12× clock
  deficit hides it. The levers, in order of size:
  1. **Clock**: a pipelined core at 250–300 MHz on this part (timing now closes
     at 100 MHz with 1 ns spare; the critical paths are the decode → operand-read
     and ALU → stack-write paths).
  2. **Cores**: contexts in parallel, not interleaved (D-005). Isolation already
     holds per pool region, so N cores give up to N× throughput for N tenants.
  3. **CPI**: overlapping D and X (1 cycle per simple instruction), fusion of
     the common pairs (`local.get` + `i32.const` + `i32.add` …), cheaper calls.
  4. **Host path**: the manager in Python is ~45 ms of setup per module. A C
     manager and a converter that runs once per module (cache the image) would bring
     end-to-end close to the core's time.
- What the A53 runtimes do not give: **hardware isolation** without trusting a
  multi-megabyte runtime, **deterministic** execution (cycle-exact, replayable),
  and **no shared microarchitectural state** between tenants beyond the core's own
  (no caches yet). Those, and energy per instruction, are the comparisons that
  matter for the WPU's case; energy is not measured yet.
