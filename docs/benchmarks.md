# Benchmarks: the WPU against software runtimes (since M5, D-053)

Every measurement, with its date and build (each section is dated). The
demo's numbers are in [demo.md](demo.md).

## At a glance (R1, 14 Dec 2026; threads and isolation added 22 Dec)

The current numbers, with the section each comes from. The WPU runs at 100 MHz and
the A53 cores at 1.2 GHz.

| What | Number | From |
|---|---|---|
| Cycles per Wasm instruction | 1.06–1.23 at -O2, 1.19–1.37 at -O0 | [on the R1 build](#results-on-the-r1-build-2026-12-15-build-0x0115fcca); with code in DDR behind the instruction cache (wpu-mgrd), fib_rec 1.233 instead of 1.228 (`make board-notebook`) |
| Instructions per second | ~81 M with one program, ~77 M in all with 8 at once (QUANTUM 64) | the M4 notebook, BUILD 0x0115fcca |
| Against software runtimes, compute only, -O2 | WAMR classic 1.2–1.4× slower than the WPU; WAMR fast and Wasm3 1.2–2.3× faster; Wasmtime 2.2–11× faster; native 27–55× faster | [on the R1 build](#results-on-the-r1-build-2026-12-15-build-0x0115fcca) |
| The demo (primecount, sieve, 10 rounds) | WPU 16.4 s using 0.02 s of CPU; WAMR fast 7.2 s, Wasmtime 2.2 s, each using a whole core | [demo.md](demo.md) |
| Switching between 8 programs | 1.3 % overhead at QUANTUM 256 (the managers' setting) | [scheduling quantum](#scheduling-quantum-2026-12-13-build-d68646b0-toolsboardquantumpy) |
| Host call (`fd_write`) through wpu-mgrd | 16.5 µs (was 25.9 µs) | [host-call cost: measured](#host-call-cost-measured-14-dec-build-0x0115fcca-wpu-mgrd-wpu_profile1) |
| Float operations | 4,000 f64 operations in 1.6 ms in hardware (614 ms through the manager) | [the float unit](#r1-the-float-unit-on-the-board-2026-12-13-build-0eb06366-100-mhz) |
| Integer division | 68 cycles (one bit per cycle); multiplication 8 | `core.md` |
| ARM CPU used while a program runs on the WPU | `spin.wasm` for 4 s: 10 ms (wpu-run), 0 ms (daemon) | [D-069](#d-069-progwasm-through-wpu-mgrd-build-0x0d12be80-14-dec) |
| Threads: a contended hand-off (ping-pong, wait/notify) | 1.3 µs a hop on the WPU, 13 to 15 µs under WAMR on the A53s; 0.02 s of ARM CPU against 0.7 to 3.1 s | [r2.md §8](r2.md#8-measured-on-the-board-phase-4) |
| Threads: pthreads, 4 workers on one mutex, 200,000 items | WPU 0.47 s using 0.03 s of CPU; WAMR 0.64 s using 2.14 s | [demo.md](demo.md) §5 |
| Isolation: four 4-thread programs at once on 8 contexts, in the core's slots | 0.39 to 0.80 s each (37 s before the save engine) | [r2.md §10](r2.md), VERSION 12 |
| Isolation: two busy programs at once, 10 s | 54,000 passes each in the core's slots, 10,000 without isolation (the cache thrashes), 107,000 alone | [r2.md §10](r2.md), VERSION 12 |

The speed comparisons run through the Python manager, which loads code into the
core's on-chip code pool. With code in DDR behind the instruction cache (D-067, as
wpu-mgrd runs programs), the cycles per instruction stay almost the same (fib_rec:
1.228 and 1.233).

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

## Results on the R1 build (2026-12-15, BUILD 0x0115fcca)

The first full run on the R1 bitstream (`make board-bench`, for the RISC-V comparison).
Every WPU cycle count is identical to the end of
step 3 (BUILD 053ed61a, below): the core is deterministic, and nothing since changed
its timing on these programs. The software runtimes are within a few per cent of
then. All 10 benchmarks: every runtime returns the same result. Raw data:
`build/ultra96v2/wpu/bench-results.json` (the step 3 file is kept as
`bench-results-053ed61a.json`).

**Compute only, -O2** (×: how many times faster than the WPU; below 1, the WPU is
faster):

| Benchmark | WPU cycles/instr | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|---|
| fib_rec(25) | 1.228 | 37.6 ms | 3.53 ms (11×) | 53.7 ms (0.70×) | 31.6 ms (1.2×) | 25.6 ms (1.5×) | 1.38 ms (27×) |
| crc32 4 KiB | 1.132 | 0.88 ms | 0.40 ms (2.2×) | 1.25 ms (0.70×) | 0.44 ms (2.0×) | 0.39 ms (2.3×) | 0.03 ms (28×) |
| sha256 4 KiB | 1.062 | 5.85 ms | 0.52 ms (11×) | 7.07 ms (0.83×) | 2.96 ms (2.0×) | 3.07 ms (1.9×) | 0.11 ms (55×) |
| sort 2048 | 1.161 | 8.62 ms | 0.77 ms (11×) | 10.4 ms (0.83×) | 3.77 ms (2.3×) | 4.05 ms (2.1×) | 0.23 ms (37×) |

**-O0:**

| Benchmark | WPU cycles/instr | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|---|
| fib_rec(25) | 1.348 | 108 ms | 8.40 ms (13×) | 161 ms (0.67×) | 70.3 ms (1.5×) | 61.3 ms (1.8×) | 1.38 ms (78×) |
| crc32 4 KiB | 1.194 | 3.03 ms | 0.43 ms (7.1×) | 3.95 ms (0.77×) | 1.21 ms (2.5×) | 1.21 ms (2.5×) | 0.03 ms (97×) |
| sha256 4 KiB | 1.216 | 19.5 ms | 0.75 ms (26×) | 22.0 ms (0.89×) | 8.97 ms (2.2×) | 9.76 ms (2.0×) | 0.11 ms (180×) |
| sort 2048 | 1.373 | 19.9 ms | 1.28 ms (16×) | 22.8 ms (0.87×) | 9.95 ms (2.0×) | 10.2 ms (2.0×) | 0.23 ms (86×) |

## Results at the end of step 3 (2026-12-12, BUILD 053ed61a)

The step 3 core with loads and stores continuing in the pipeline (Vivado: WNS
+0.480 ns at 100 MHz, 20,303 LUTs). Board test PASS, corpus at 1.46 cycles per
instruction. All 10 benchmarks agree. Compute only (×: how many times faster than
the WPU; below 1, the WPU is faster):

| Benchmark | WPU cycles/instr | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|---|
| fib_rec(25) -O2 | 1.228 | 37.6 ms | 3.56 ms (11×) | 53.7 ms (0.70×) | 31.6 ms (1.2×) | 25.5 ms (1.5×) | 1.38 ms (27×) |
| crc32 4 KiB -O2 | 1.132 | 0.88 ms | 0.40 ms (2.2×) | 1.24 ms (0.71×) | 0.44 ms (2.0×) | 0.40 ms (2.2×) | 0.03 ms (28×) |
| sha256 4 KiB -O2 | 1.062 | 5.85 ms | 0.52 ms (11×) | 7.06 ms (0.83×) | 2.94 ms (2.0×) | 3.07 ms (1.9×) | 0.11 ms (55×) |
| sort 2048 -O2 | 1.161 | 8.62 ms | 0.77 ms (11×) | 10.3 ms (0.83×) | 3.76 ms (2.3×) | 4.06 ms (2.1×) | 0.23 ms (37×) |
| fib_rec(25) -O0 | 1.348 | 108.0 ms | 9.09 ms (12×) | 160.6 ms (0.67×) | 70.3 ms (1.5×) | 61.1 ms (1.8×) | 1.38 ms (78×) |
| crc32 4 KiB -O0 | 1.194 | 3.03 ms | 0.42 ms (7.2×) | 3.96 ms (0.77×) | 1.21 ms (2.5×) | 1.20 ms (2.5×) | 0.03 ms (97×) |
| sha256 4 KiB -O0 | 1.216 | 19.5 ms | 0.71 ms (27×) | 22.0 ms (0.89×) | 8.97 ms (2.2×) | 9.83 ms (2.0×) | 0.11 ms (184×) |
| sort 2048 -O0 | 1.373 | 19.9 ms | 1.35 ms (15×) | 23.0 ms (0.86×) | 9.95 ms (2.0×) | 10.2 ms (2.0×) | 0.23 ms (86×) |

At 100 MHz the WPU is **1.1–1.5× faster than WAMR classic** (at -O2 and -O0), within
**1.2–2.5× of Wasm3 and WAMR fast**, and 11–12× behind Wasmtime on the -O2
programs. What is left in cycles per instruction is small (taken branches 1.5–4 %
of instructions at +1 cycle, calls and returns on call-heavy code, 64-bit memory
in two words), so the next levers are cores in parallel and the clock.

## Results after fewer cycles per instruction (2026-12-12, BUILD 092b71a0)

Same board, clock and runtimes; the core has the M5 step 3 changes (D-054: decode
overlaps execute, one-word loads and stores from X, cheaper calls and returns).
Raw data: `build/ultra96v2/wpu/bench-results.json`, log `build/bench-run.log`. All 10
benchmarks: every runtime returns the same result.

**Compute only, -O2** (×: how many times faster than the WPU; below 1, the WPU is
faster):

| Benchmark | WPU cycles/instr | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|---|
| fib_rec(25) | 1.228 | 37.6 ms | 3.53 ms (11×) | 53.7 ms (0.70×) | 31.8 ms (1.2×) | 25.8 ms (1.5×) | 1.38 ms (27×) |
| crc32 4 KiB | 1.237 | 0.96 ms | 0.39 ms (2.5×) | 1.24 ms (0.78×) | 0.44 ms (2.2×) | 0.40 ms (2.4×) | 0.03 ms (31×) |
| sha256 4 KiB | 1.110 | 6.11 ms | 0.51 ms (12×) | 7.07 ms (0.87×) | 2.96 ms (2.1×) | 3.07 ms (2.0×) | 0.11 ms (58×) |
| sort 2048 | 1.233 | 9.15 ms | 0.76 ms (12×) | 10.4 ms (0.88×) | 3.77 ms (2.4×) | 4.05 ms (2.3×) | 0.23 ms (40×) |

**-O0:**

| Benchmark | WPU cycles/instr | WPU | Wasmtime | WAMR classic | WAMR fast | Wasm3 | native |
|---|---|---|---|---|---|---|---|
| fib_rec(25) | 1.455 | 116.5 ms | 8.40 ms (14×) | 160.7 ms (0.73×) | 70.6 ms (1.7×) | 61.0 ms (1.9×) | 1.38 ms (84×) |
| crc32 4 KiB | 1.371 | 3.48 ms | 0.42 ms (8.3×) | 3.95 ms (0.88×) | 1.21 ms (2.9×) | 1.20 ms (2.9×) | 0.03 ms (110×) |
| sha256 4 KiB | 1.425 | 22.8 ms | 0.71 ms (32×) | 22.0 ms (1.0×) | 8.97 ms (2.5×) | 9.77 ms (2.3×) | 0.11 ms (210×) |
| sort 2048 | 1.640 | 23.7 ms | 1.27 ms (19×) | 22.7 ms (1.0×) | 9.96 ms (2.4×) | 10.2 ms (2.3×) | 0.23 ms (100×) |

(fib_iter is a few µs everywhere: 4.5 µs on the WPU at -O2.) At 100 MHz the WPU is
now **faster than WAMR classic** at -O2 (1.1–1.4×) and level at -O0, within
**1.2–2.4× of Wasm3 and WAMR fast**, and 11–12× behind Wasmtime on the -O2 programs.
It needs **1.1–1.25 cycles per instruction** at -O2, against 6–21 for the
interpreters at their clock.

## Results before step 3 (2026-12-12, BUILD 0a3d1400, WPU 100 MHz, A53 1200 MHz)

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

*Written at M5, with the Python manager; the native manager (R1) has since removed
the host-path cost of item 4.*

- The WPU is not faster than software at this clock. Its per-cycle efficiency is
  real (no dispatch overhead, ~2.3 cycles per Wasm instruction) but a 12× clock
  deficit hides it. The levers, in order of size:
  1. **Clock**: a pipelined core at 250–300 MHz on this part (timing now closes
     at 100 MHz with 1 ns spare; the critical paths are the decode → operand-read
     and ALU → stack-write paths).
  2. **Cores**: contexts in parallel, not interleaved (D-005). Isolation already
     holds per pool region, so N cores give up to N× throughput for N tenants.
  3. **CPI** (done first, D-053): overlapping D and X, one-word
     memory from X and cheaper calls took 2.1–2.6 to 1.1–1.25 cycles per
     instruction at -O2 (above). What is left: loads and stores (3 cycles), taken
     branches (2), 64-bit memory (two words), fusion.
  4. **Host path**: the manager in Python is ~45 ms of setup per module. A C
     manager and a converter that runs once per module (cache the image) would bring
     end-to-end close to the core's time.
- What the A53 runtimes do not give: **hardware isolation** without trusting a
  multi-megabyte runtime, **deterministic** execution (cycle-exact, replayable),
  and **no shared microarchitectural state** between tenants beyond the core's own
  (no caches yet). Those, and energy per instruction, are the comparisons that
  matter for the WPU's case; energy is not measured yet.

## R1: cost of host calls (2026-12-13, BUILD 07a86583, 100 MHz, Python manager)

`tools/board/hostcall_cost.py`, programs in `tests/wasi/bench/`:

| Program | Wall time | Core time | Per host call |
|---|---|---|---|
| `isum`: integer loop, 26 M instructions | 561 ms | 560 ms | none (2.15 cycles/instruction) |
| `fsum`: 4,000 f64 operations via the float import | 614 ms | 0.66 ms | 153 µs ≈ 15,000 cycles |
| `writes`: 2,000 `fd_write` of 16 bytes | 601 ms | 0.38 ms | 300 µs |

A float operation through the manager costs about 4,000 times what a hardware unit
would (3–5 cycles), so floats go into the core next (see `roadmap.md`). WASI calls
cost 150–300 µs each, almost all of it in Python and per-word MMIO. The native
manager and direct DDR access are what reduce that.

## R1: the float unit on the board (2026-12-13, BUILD 0eb06366, 100 MHz)

The same `fsum` (4,000 f64 operations), now as native float instructions run by
`wpu_fpu` (D-064):

| | Through the manager | On the core |
|---|---|---|
| `fsum` wall time | 614 ms | 1.6 ms |
| core time | 0.66 ms | 0.90 ms (90,000 cycles) |
| per float operation | 153 µs | about 0.2 µs, loop included |

Cost of the unit:
- **Area:** +4,708 LUTs (23,639 → 28,347, 40 % of the xczu3eg), +1,483 registers,
  19 DSPs in all, no block RAM.
- **Timing:** WNS falls from +0.096 ns to +0.013 ns at 100 MHz. The critical path is
  not in the FPU: it runs from the code RAM to the fetch enable (23 levels). The
  extra logic made placement tighter.

The R1 demo passes with this build; the C and Rust tenants now compute their floats
on the core.

## R1: the native manager on the board (2026-12-13, BUILD 0eb06366)

`make board-mgr`: `wpu-mgr bench` (same programs as `hostcall_cost.py`):

| | Python manager | Native manager (Rust, direct DDR access) |
|---|---|---|
| `writes`: 2,000 `fd_write`, wall | 611 ms | 26.6 ms |
| per host call | 305 µs | 13.1 µs (11.4 µs in the manager) |

The native R1 demo: seven tenants at once, all PASS, the same instruction counts as
with the Python manager; every host call reached memory directly (`docs/mgr.md`).

## R1: code in DDR behind an instruction cache (2026-12-13, BUILD d68646b0, 100 MHz)

D-067: the 512 KiB on-chip code pool is gone; code is in the top 8 MiB of the DDR
window behind a 64 KiB direct-mapped cache (64-byte lines).

| | Code in block RAM (BUILD 0eb06366) | Code in DDR, 64 KiB cache |
|---|---|---|
| Block RAM (BRAM36 tiles) | 188 of 216 | 77.5 of 216 |
| LUTs | | 29.0 k of 70.6 k (41 %) |
| Timing at 100 MHz (WNS) | met | +0.468 ns |
| `isum` core time (26 M instructions) | 560.00 ms | 560.00 ms |
| `writes`: 2,000 `fd_write`, wall | 26.6 ms | 26.3 ms |
| Simulation `perf` (cycles per instruction, all programs) | 1.259 | 1.266 |

Loops stay in the cache, so their cost does not change; only short programs pay for
their first misses (`fib_iter` at -O2, 415 instructions: 1.08 → 1.89 cycles each).
Contexts whose code bases are 64 KiB apart share cache lines: the 8-context corpus
test runs twice as long in simulated time. Spreading code bases is a follow-up (D-067).

`make board-test` on the same build: PASS, 0 failures. The corpus replay covers 1,315
contexts and 21.0 M instructions (1,310 and 11.7 M with code in block RAM): the
records that did not fit before ("code too large for the device", "initial memory too
large") now run. 1.50 cycles per instruction over the corpus (1.46 before, on the
smaller set); `fib_rec(27)` 1.233 cycles per instruction alone and 1.529 with 8 at once,
the same as before. Vivado (`JOBS=1`, alone) left 1.4 GB of the host's 15 GB free.

## Scheduling quantum (2026-12-13, BUILD d68646b0, `tools/board/quantum.py`)

`fib_rec(27)` (C, -O2) alone and on all 8 contexts at once:

| QUANTUM (instructions) | Alone (cycles/instruction) | 8 at once | Overhead | Slice at 100 MHz |
|---|---|---|---|---|
| 16 | 1.233 | 1.529 | 24.0 % | ~0.2 µs |
| 32 | 1.231 | 1.379 | 12.0 % | |
| 64 (hardware reset) | 1.231 | 1.304 | 5.9 % | ~0.8 µs |
| 128 | 1.231 | 1.266 | 2.9 % | |
| **256 (managers)** | 1.232 | 1.248 | **1.3 %** | ~3 µs |
| 1024 | 1.231 | 1.234 | 0.2 % | ~12 µs |
| 4096 | 1.231 | 1.230 | 0 % | ~50 µs |

A switch costs about 4.6 cycles (the next context's fetch and decode start from
scratch). At 256 a context waits at most ~22 µs for its turn with 8 running (D-046).

## D-068: tables, function references, tail calls (2026-12-14, BUILD 06a1b8c7, 100 MHz)

| | BUILD d68646b0 | BUILD 06a1b8c7 (tail calls in the core) |
|---|---|---|
| Timing at 100 MHz (WNS) | +0.468 ns | +0.497 ns |
| LUTs / registers | 29.0 k / | 28.6 k (40.6 %) / 15.4 k |
| Block RAM (BRAM36 tiles) | 77.5 of 216 | 77.5 of 216 |
| Simulation `perf` (cycles per instruction) | 1.266 | 1.266 |
| `make board-test` | 1,315 contexts, 21.0 M instructions, 0 failures | 1,383 contexts, 22.3 M instructions, 0 failures, 1.55 cycles per instruction |
| `isum` core time | 560.00 ms | 560.00 ms |

- **New records.** The 68 extra corpus contexts are records that use passive
  segments, tables and the other features D-068 added.
- **Tail calls on the board.** `tests/wasi/tailcall.wat` under the native manager
  (call depth 128) runs a 1,000,000-deep `return_call` recursion and a 300,000-deep
  `return_call_indirect` one: Wasmtime's output, 13.0 M instructions in 0.364 s.
- **Host-call cost doubled on the board, not because of this change.** `writes`
  (2,000 `fd_write`) took 56.7 ms wall (26.6 µs per call, 15.7 µs of it in the
  manager), against 26.3 ms recorded for BUILD d68646b0.
- **Same with the older parts.** The manager built from 68646b0 gives the same 56–58
  ms, and so does the previous bitstream (13 Dec, 15:59) with the current manager.
- **In-process too.** `--inproc` gives 43 ms (20 µs per call, 8.8 µs in the
  manager).
- **Where the time goes.** In both modes about 11 µs per call is outside the
  manager (1.7 µs before): between resuming the core and seeing its next stop.
- **Board state.** The board runs at its maximum 1.2 GHz, is idle, with low
  interrupt rates. It has been up since 13 Dec, 10:38 UTC, including the fast
  measurement.
- **After a power cycle (14 Dec)** it is unchanged: 56.5 ms. Every older component
  on a freshly booted board gives 56–58 ms, so yesterday's 26.3 ms cannot be
  reproduced. Tried: the 68646b0 manager on a freshly loaded bitstream (quantum at
  its reset value, 64), the previous bitstream, and byte-identical benchmark images.
- **Status:** open, to be instrumented in D-069 (the wait path changes there).

### Host-call cost: target

Even 26.3 ms (13 µs per call) is too slow. The budget for one `fd_write` on this
board:

| Step | Cost |
|---|---|
| Core stops at the host call | < 0.1 µs |
| Manager notices it (one register read over the PS–PL bus, spinning) | 0.2–0.4 µs |
| Index and arguments (one descriptor in DDR instead of several register reads) | ~0.3 µs |
| The WASI work (16-byte `fd_write`, mostly the system call) | 1–2 µs |
| Results and resume (posted writes) | ~0.2 µs |

**Target: 3–5 µs per host call** (with the 1.8 µs the core runs between calls in
`writes`, 6–10 ms for the 2,000 writes, against 56.7 ms now).

Today's 26.6 µs per call, where it goes:
- **15.7 µs in the manager:** the hop to the worker process, and draining the core's
  memory cache before each direct access.
- **About 11 µs unexplained**, between resuming the core and seeing its next stop.

Directions:
- **Instrument each host call.** Timestamps at stop, notice, served and resumed.
- **Hand over the call as a descriptor in DDR.** The core writes the index and
  arguments there, replacing several register reads.
- **Drain only the dirty lines** a call touches, not the whole memory cache.
- **The hop stays in D-069.** The program's own process serves its calls, but it
  never gets registers, so the daemon still sees each stop and hands the call over
  (as the broker does to a worker today). Cutting the hop needs a register page per
  context that the client can map: its host-call registers only.
- **Keep the spin before blocking.** Waking from an interrupt costs 10–20 µs on
  Linux, so the daemon spins for a few microseconds before blocking, which keeps
  host calls on the fast path.

### Host-call cost: measured (14 Dec, BUILD 0x0115fcca, wpu-mgrd, `WPU_PROFILE=1`)

`writes.wasm` (2,000 `fd_write` of 16 bytes) through the daemon, mean µs per call.
A register read over the PS–PL port takes 270 ns, a write 127 ns.

| Stage | Before | After |
|---|---|---|
| run: RESUME written → stop seen | 10.0 | 0.5 |
| (of which the context is in the core, its CYC) | (1.8) | (0.2) |
| regs: stop seen → index, counts, SP and arguments read (about 17 reads) | 4.9 | 5.8 |
| drain: wait for the write buffer | 1.6 | 0.9 |
| mailbox: the two wakeups daemon ↔ wpu-run | 2.5 | 2.4 |
| service: wpu-run serving the call (`write` and its memory reads) | 4.1 | 4.8 |
| results: written back (and the cache made coherent) | 1.8 | 1.1 |
| resume | 1.0 | 0.9 |
| **total** | **25.9** | **16.5** |

- **The 11 µs "unexplained" was the cache invalidation.** `fd_write` writes its
  byte count into the program's memory, so every call invalidated the WPU's data
  cache (1,024 lines, one per cycle, 10.2 µs, the core held meanwhile) and its
  instruction cache (the code then refetched: 1.8 µs of core time for about 13
  instructions). Small writes now go through the host port instead (D-070 path,
  `Mem::rewrite`), which keeps the cache coherent with no invalidation.
- **wall:** 2,000 writes take 46 ms through the daemon (was 62 ms) and 37 ms with
  `wpu-mgr bench` (was 54 ms, 18.5 µs per call).
- **What is left:** register reads (5.8 µs) and the two process wakeups plus the
  system call (7.2 µs). Reading the call as one descriptor (the core writing index,
  counts and arguments to DDR, or a wider register) would cut the first to about
  0.5 µs; that is RTL. The wakeups are the price of the program's own process
  serving its calls (D-069).


## D-069: ./prog.wasm through wpu-mgrd (BUILD 0x0d12be80, 14 Dec)

Programs started as `./prog.wasm` on the board (binfmt_misc → wpu-run → wpu-mgrd),
from the conversion cache. CPU time is the client's (bash `time`) and the daemon's
(`/proc/PID/stat`) during the run.

| Run | Wall | wpu-run CPU | daemon CPU |
|---|---|---|---|
| `primes.wasm 3000000` | 4.62 s | 21 ms | 60 ms |
| `primes.wasm 400000` | 0.68 s | 23 ms | 40 ms |
| `spin.wasm` for 4 s, then SIGINT | 4.01 s | 10 ms | 0 ms |
| 12 × `primes.wasm 400000` at once (8 contexts, 4 queued) | 8.72 s | | |
| `writes.wasm` (2,000 `fd_write`) | 0.093 s | | 16.8 µs per host call |

- **Almost no host CPU while a program computes.** The daemon spins 100 µs after
  each resume, then sleeps on the stop interrupt.
- **Twelve at once take 12 × 0.68 s plus 6 %:** one core shares its time slices
  until R4.
- **A host call costs the daemon about what the broker paid** (16.8 µs against
  14.3–15.7 µs). The call still goes from the daemon to the client and back, and
  every memory access is a mailbox round trip (D-070 proposes direct mapping).
- **The old benchmarks are unchanged on this bitstream.** With the daemon stopped,
  `make board-mgr` gives isum 560 ms, writes 54 ms (25.2 µs per call), demo 7/7 PASS.

## D-070 and D-072: buffers per program, swapping (BUILD 0x0115fcca, 14 Dec)

`cma=256M@0x6d800000`; wpu-mgrd with 8 contexts and 16 live programs (twice the
contexts), 222 pages (13.9 MiB) of memory each, in a buffer of its own that wpu-run
maps (dma-buf). Timing met at 100 MHz with WNS +0.625 ns.

| Run | Wall | Per program |
|---|---|---|
| `primes.wasm 1000000` alone | 1.59 s | 1.59 s |
| 8 at once (8 contexts, no swaps) | 13.7 s | 1.71 s |
| 16 at once (16 live, ~130 swaps each) | 27.3 s | 1.71 s |
| 24 at once (16 live, 8 queued) | 40.9 s | 1.70 s |
| 8 primes + 10 `hello.wasm` waiting 4 s for stdin | 14.1 s | |
| `writes.wasm` (2,000 `fd_write`) | 0.062 s | 13.7 µs per host call in the daemon |

- **Swapping costs nothing visible:** past the 8 contexts each program takes the
  same 1.71 s, which is the one core's time-slicing (R4 adds cores). Outputs are
  identical in every run.
- **A program waiting for input gives its context away:** the 8 computing programs
  finish in the time they take alone; each `hello` was parked once or twice.
- **Ctrl-Z** parks the stopped program while others wait; it continues correctly
  after SIGCONT, and one killed while stopped is halted.
- **Host calls with wpu-run mapping the memory:** 13.7 µs in the daemon, from 16.8 µs
  (no mailbox round trip per memory access). The target is still 3–5 µs.
- First runs: the 16th buffer of 14.5 MiB did not fit in the free CMA (other drivers
  hold about 12 MiB besides the code area), so the share now comes from the CMA free
  when the daemon starts, less 16 MiB.
