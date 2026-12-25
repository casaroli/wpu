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
| Isolation across two cores: what a spy's 512 misses take while the other core copies / sleeps | 359 / 321 µs by default; with `--isolate users` 0.0 to 0.4 µs apart | [r4.md §8](r4.md) |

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

The first full run on the R1 bitstream (`make board-bench`, for the RISC-V comparison
[below](#the-wpu-against-a-small-risc-v-core-on-the-same-fpga-15-dec-2026)). Every WPU cycle count is identical to the end of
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

## Software floats against the unit (2026-12-24, simulation)

For a core without the float unit (D-107) the converter adds routines in integer code
(D-108, `converter.md` §3). The same C loops, `r[i] = a[i] op b[i]` over 64 ordinary
numbers, converted both ways and run on the same simulated core with warm caches.
Cycles per step, the loop, the loads and the store included:

| | Unit | Software | Instructions, software |
|---|---|---|---|
| f64 add | 46 | 327 | 182 |
| f64 multiply | 48 | 372 | 192 |
| f64 divide | 109 | 537 | 221 |
| f64 square root | 108 | 653 | 195 |
| f64 compare | 39 | 105 | 52 |
| i32 to f64 | 32 | 77 | 39 |
| f64 to i32 | 58 | 177 | 84 |
| f32 add | 33 | 306 | 185 |
| f32 multiply | 35 | 266 | 150 |
| f32 divide | 96 | 338 | 157 |
| f64 to f32 | 32 | 197 | 94 |

The empty f64 loop with an integer operation in the float's place takes 35 cycles, so an
f64 add costs about 11 cycles on the unit and 290 in software: 7 times in this loop, 26
times for the operation alone. Divide and square root are 7 to 8 times slower, since the
unit takes a bit a cycle there, and so does the integer divider that the routines use.
Berkeley SoftFloat 3e, compiled to Wasm and called the same way, took 365 cycles for an
f64 add, 442 for a multiply, 525 for a divide and 530 for a square root. A call of the
host for each operation would take about 1,300.

Code size: 10 to 17 KB more for the C and Rust test programs that use floats (their
`printf` alone needs most routines), nothing for the others.

## A smaller float unit (2026-12-25)

**What the first one cost** (`tools/bench/cores_fit.py`, one core, synthesis): 5,908 LUTs
in the board's core (35,451 with it, 29,543 without) and 5,575 in a core with 2 contexts
(27,230 and 21,655). Nearly every operation had its own 64-bit shifter, leading-zero count
and comparator.

**The new one** shares one of each between all operations ([core.md](core.md) §1.2). Each
unit alone, placed and routed for 100 MHz:

| | First unit | New unit |
|---|---|---|
| LUTs | 5,459 | 1,690 |
| Registers | 1,219 | 710 |
| DSPs | 9 | 9 |
| Longest path | 6.8 ns | 5.7 ns |

Cycles per step of the loops above, on the simulated core:

| | First unit | New unit | Software |
|---|---|---|---|
| f64 add | 46 | 46 | 327 |
| f64 multiply | 48 | 48 | 372 |
| f64 divide | 109 | 100 | 537 |
| f64 square root | 108 | 98 | 653 |
| f64 compare | 39 | 38 | 105 |
| i32 to f64 | 32 | 34 | 77 |
| f64 to i32 | 58 | 58 | 177 |
| f32 add | 33 | 33 | 306 |
| f32 multiply | 35 | 35 | 266 |
| f32 divide | 96 | 58 | 338 |
| f64 to f32 | 32 | 33 | 197 |

ceil, floor, trunc and nearest take 3 cycles more than before, conversions 1 or 2.
Divide and square root now stop at the bits their format needs.

**The whole design** for the Ultra96 at 100 MHz, 8 contexts, placed and routed:

| | VERSION 13 (`08707096`) | VERSION 14 (`44b29bb`) |
|---|---|---|
| LUTs | 38,038 (54%) | 34,481 (49%) |
| Logic blocks (CLB) | 84% | 80% |
| Registers, block RAM, DSPs | 18,324, 115.5, 19 | about 17,800, 115.5, 19 |
| Slack | +0.011 ns | +0.308 ns |

The first build with the new unit alone (`e66d800`: 33,882 LUTs, 72% of the logic blocks)
missed by 0.296 ns. The path was not in the unit: stack, address, the instruction's bounds
check, the fence's bounds check, whether the data cache holds the core, every write
enable. Whether the cache is busy does not depend on the fence, so `44b29bb` takes the
fence out of that decision (not out of the access). No cycle changes.

## Copies and fills in the core (2026-12-25, simulation)

Cycles of one `memory.copy` or `memory.fill`, with the data already in the cache, before
(VERSION 14, a loop that the converter writes) and with the instructions of D-106
(VERSION 15). The board gives the same factors (next section).

| Operation | VERSION 14 | VERSION 15 | Faster |
|---|---|---|---|
| copy 8 bytes | 105 | 24 | 4.4x |
| copy 64 bytes | 336 | 52 | 6.5x |
| copy 4 KiB | 16,968 | 2,509 | 6.8x |
| fill 64 bytes | 245 | 35 | 7.0x |
| fill 4 KiB | 11,837 | 1,421 | 8.3x |

The whole FPGA design at 100 MHz, one run each (Vivado 2025.1, 8 contexts). VERSION 15 adds
the copies, the fills and the lists lent between programs (D-110):

| | VERSION 14 (BUILD 044b29bb) | VERSION 15 (BUILD 0fe2f665) |
|---|---|---|
| LUTs | 34,481 (49%) | 36,709 (52%) |
| Registers | 17,837 | 18,415 |
| Logic blocks (CLB) | 7,022 (80%) | 7,235 (82%) |
| Block RAM, DSP | 115.5, 19 | 115.5, 19 |
| Slack | +0.308 ns | +0.062 ns |

## Calls and copies on the board (2026-12-25, VERSION 14 against 15)

The same programs on both builds on the same day, best of 6, `wpu-mgrd --isolate off` (with
the slots a new program waits up to 100 ms for its first one, which hides these times).
Start-up and the loop are subtracted. `make board-daemon` passes on VERSION 15: 1,246 runs.

One `memory.copy` or `memory.fill`:

| | VERSION 14 | VERSION 15 | Faster |
|---|---|---|---|
| copy 8 bytes | 0.94 µs | 0.16 µs | 6x |
| copy 64 bytes | 3.3 µs | 0.46 µs | 7x |
| copy 4 KiB | 170 µs | 26 µs | 6.6x |
| copy 64 KiB (larger than the cache) | 2.7 ms | 0.41 ms | 6.6x |
| fill 64 bytes | 2.4 µs | 0.29 µs | 8x |
| fill 4 KiB | 119 µs | 15 µs | 8x |
| fill 64 KiB | 1.9 ms | 0.24 ms | 8x |

One call between two programs of a composition (`tools/bench/compose_calls.py`). "By the
daemon" is what remains when the core cannot make the call (`WPU_GATES=0`):

| | VERSION 14 | VERSION 15, by the core | VERSION 15, by the daemon |
|---|---|---|---|
| a number in, a number out | 0.24 µs (by the core) | 0.24 µs | 19 µs |
| a list of 16 bytes in | 41 µs | 0.7 µs | 39 µs |
| 256 bytes in | 53 µs | 2 µs | 42 µs |
| 4 KiB in | 54 µs | 25 µs | 96 µs |
| 16 KiB in | 81 µs | 100 µs | 280 µs |
| 64 KiB in | 0.23 ms | 0.40 ms | 1.0 ms |
| 16 bytes in and out | 61 µs | as VERSION 14: the client | 60 µs |
| 64 KiB in and out | 0.45 ms | as VERSION 14: the client | 0.46 ms |

- **A call with numbers is about 80 times faster** than through the daemon, and one with a
  short string about 60 times.
- **From somewhere below 16 KiB a list was faster on VERSION 14.** There the A53 copied it through its cache; now
  the core does, a line at a time, waiting for each line from the DDR and each write to it.
  In return the A53 has nothing to do.
- **The daemon's own copy of a lent list is slow:** it goes through the uncached mapping. It is
  needed only when one of the two programs stops in the middle of a call.

Plain programs are as fast as before: `isum` 583 ms, `fsum` 27 ms on both.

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

## The WPU against a small RISC-V core, on the same FPGA (15 Dec 2026)

**Question:** for the same Wasm programs, with isolation, how much work per second
per LUT does the WPU do compared with a microcontroller-class RISC-V core running a
Wasm interpreter?

**The RISC-V side:** lowRISC's Ibex (RV32IMC), the core CHERIoT is built on, in two
configurations: `small` (2 stages, slow multiplier) and `maxperf` (single-cycle
multiplier, branch target ALU, writeback stage). Memory with one-cycle access, as a
microcontroller's SRAM: the best case for the RISC-V core.

**Runtimes on Ibex:**
- native C (no isolation: the floor);
- WAMR classic and fast interpreters (the same version as the board benchmarks);
- Wasm3 (the interpreter most used on microcontrollers);
- WAMR AOT with software bounds checks, if it builds (isolation through a compiler).

**Programs:** the four M5 benchmarks (fib_rec, crc32, sha256, sort), at -O2 and -O0,
the same `.wasm` files as on the board.

**Measured:**
- cycles for the timed call, from Ibex's cycle counter in a Verilator simulation of
  the RTL;
- area (LUTs, registers, block RAM, DSP) and maximum clock, from Vivado
  out-of-context synthesis and implementation on the Ultra96's part
  (xczu3eg-sbva484-1), for each Ibex configuration and for the WPU core alone with
  1 and 8 contexts;
- memory per tenant: RAM an interpreter instance needs beyond the module's own
  linear memory, against the WPU's per-context state.

**Derived:** time per call (cycles ÷ maximum clock), and work per second per LUT, as
a ratio against the WPU. Power from Vivado's estimate is rough; it is noted, not
used to decide.

**How to rerun:** `make riscv-compare` (Ibex in Verilator: every runtime and program,
and a check that all results agree), `make riscv-area` (Vivado, one design at a
time), then `tools/riscv/report.py` prints the tables below. The WPU's cycles come
from `make board-bench` on the R1 build (BUILD 0x0115fcca, benchmarks.md).

### Results (15 Dec 2026)

All 80 runs on Ibex return the same results as the WPU and the A53. WAMR AOT was not
run: it needs `wamrc`, and so an LLVM build. Native C bounds it (see "Per LUT").

**Cycles for the timed call** (Ibex `small`; in brackets, how many times the WPU's cycles)

| Benchmark | Wasm instructions | WPU | native C | WAMR classic | WAMR fast | Wasm3 |
|---|---|---|---|---|---|---|
| fib_rec(25) -O2 | 3.06 M | 3.76 M | 3.57 M (0.95×) | 130.57 M (35×) | 102.63 M (27×) | 60.42 M (16×) |
| fib_rec(25) -O0 | 8.01 M | 10.80 M | — | 421.48 M (39×) | 260.87 M (24×) | 154.90 M (14×) |
| fib_iter(93) -O2 | 415 | 450 | 1.3 k (3×) | 14.6 k (32×) | 8.8 k (19×) | 5.8 k (13×) |
| fib_iter(93) -O0 | 2.9 k | 6.9 k | — | 110.0 k (16×) | 79.7 k (11×) | 67.2 k (9.7×) |
| crc32 4 KiB -O2 | 77.9 k | 88.1 k | 86.2 k (0.98×) | 3.06 M (35×) | 1.43 M (16×) | 863.2 k (9.8×) |
| crc32 4 KiB -O0 | 254.0 k | 303.2 k | — | 9.59 M (32×) | 4.56 M (15×) | 3.30 M (11×) |
| sha256 4 KiB -O2 | 551.0 k | 585.3 k | 370.0 k (0.63×) | 15.69 M (27×) | 8.99 M (15×) | 6.52 M (11×) |
| sha256 4 KiB -O0 | 1.60 M | 1.95 M | — | 52.78 M (27×) | 32.53 M (17×) | 23.92 M (12×) |
| sort 2048 -O2 | 742.4 k | 862.1 k | 368.7 k (0.43×) | 23.48 M (27×) | 11.35 M (13×) | 8.33 M (9.7×) |
| sort 2048 -O0 | 1.45 M | 1.99 M | — | 55.08 M (28×) | 37.05 M (19×) | 26.68 M (13×) |

**Cycles against the WPU, geometric mean over the benchmarks** (above 1: the WPU needs fewer cycles)

| Ibex | native C | WAMR classic | WAMR fast | Wasm3 |
|---|---|---|---|---|
| `small`, Wasm -O2 | 0.94 | 30.96 | 17.72 | 11.70 |
| `small`, Wasm -O0 | — | 27.12 | 16.70 | 12.00 |
| `maxperf`, Wasm -O2 | 0.78 | 24.91 | 12.88 | 8.81 |
| `maxperf`, Wasm -O0 | — | 22.25 | 12.63 | 8.71 |

**The same interpreters on the A53** (board, 1.2 GHz; A53 cycles against the WPU's, geometric mean)

| Wasm | WAMR classic | WAMR fast | Wasm3 | native (A53) |
|---|---|---|---|---|
| -O2 | 15.82 | 7.09 | 6.53 | 0.44 |
| -O0 | 12.85 | 5.30 | 5.18 | — |

**Memory on the RISC-V core** (bytes; heap: what one instance takes after instantiation, of which 64 KiB linear memory and a 64 KiB Wasm stack as on the board)

| Runtime | firmware code (text) | heap per instance |
|---|---|---|
| native C | 46,150 | — |
| WAMR classic | 147,078 | 134,152 |
| WAMR fast | 160,026 | 135,192 |
| Wasm3 | 181,712 | 206,008 |

**Area and maximum clock, each core alone** (Vivado 2025.1, out of context, xczu3eg-sbva484-1)

| Design | LUTs | registers | block RAM (36 Kb) | DSP | maximum clock | dynamic power (estimate) |
|---|---|---|---|---|---|---|
| WPU core, 8 contexts (as on the board) | 27,399 | 12,394 | 69.5 | 19 | 117 MHz | 0.632 W |
| WPU core, 1 context | 20,177 | 5,668 | 39.5 | 19 | 133 MHz | 0.240 W |
| Ibex `small` | 2,712 | 947 | 0 | 1 | 211 MHz | 0.041 W |
| Ibex `maxperf` | 3,071 | 1,034 | 0 | 4 | 165 MHz | 0.051 W |
| Ibex `maxperf` + CHERIoT | 7,879 | 1,813 | 0 | 4 | 116 MHz | 0.106 W |

Where the WPU's LUTs go, with 8 contexts (Vivado's hierarchy; approximate, because
synthesis merges logic across modules): float unit 6.7 k, code cache 6.1 k, value
stack 6.0 k, memory cache 2.8 k, call stack 1.4 k, the rest of the core (decode,
execute, contexts, fuel, debug) 3.8 k. Its block RAM holds the stacks, globals,
tables and both caches. The 1-context design keeps the core's default pool sizes
(4,096 stack slots, a 1 MiB memory window), so the difference between the two rows
is contexts and pools together: about 1,000 LUTs and 4 block RAMs per context.

**Time per call, each core at its own maximum clock** (geometric mean over the benchmarks; how many times longer than the WPU core with 8 contexts, 117 MHz)

| RISC-V core | Wasm | native C | WAMR classic | WAMR fast | Wasm3 |
|---|---|---|---|---|---|
| Ibex `small` (211 MHz) | -O2 | 0.52 | 17.18 | 9.83 | 6.49 |
| Ibex `small` (211 MHz) | -O0 | — | 15.05 | 9.26 | 6.66 |
| Ibex `maxperf` (165 MHz) | -O2 | 0.55 | 17.65 | 9.13 | 6.24 |
| Ibex `maxperf` (165 MHz) | -O0 | — | 15.77 | 8.95 | 6.17 |

**Work per second per LUT: the WPU core against a RISC-V core** (geometric mean over the benchmarks; each core at its own maximum clock; above 1: the WPU does more per LUT)

| WPU core | RISC-V core | Wasm | native C | WAMR classic | WAMR fast | Wasm3 |
|---|---|---|---|---|---|---|
| 8 contexts | Ibex `small` | -O2 | 0.05 | 1.70 | 0.97 | 0.64 |
| 8 contexts | Ibex `small` | -O0 | — | 1.49 | 0.92 | 0.66 |
| 8 contexts | Ibex `maxperf` | -O2 | 0.06 | 1.98 | 1.02 | 0.70 |
| 8 contexts | Ibex `maxperf` | -O0 | — | 1.77 | 1.00 | 0.69 |
| 8 contexts | Ibex CHERIoT (estimate) | -O2 | 0.23 | — | — | — |
| 1 context | Ibex `small` | -O2 | 0.08 | 2.63 | 1.51 | 0.99 |
| 1 context | Ibex `small` | -O0 | — | 2.30 | 1.42 | 1.02 |
| 1 context | Ibex `maxperf` | -O2 | 0.10 | 3.06 | 1.58 | 1.08 |
| 1 context | Ibex `maxperf` | -O0 | — | 2.73 | 1.55 | 1.07 |
| 1 context | Ibex CHERIoT (estimate) | -O2 | 0.35 | — | — | — |

**What the numbers say:**
- **Per cycle,** the WPU is close to native C on a small core: native needs 0.94×
  the WPU's cycles on `small` and 0.78× on `maxperf`. Interpreters need 9–31× (the
  geometric means), more than on the A53 (5–16×): an interpreter loses more on a
  simple core.
- **Per call,** at each core's maximum clock, the WPU is 6–18× faster than Ibex with
  an interpreter, and native C on Ibex is about 2× faster than the WPU. The WPU's
  clock is its weak point: 117 MHz against 165–211 MHz. Its critical path runs from
  the top-of-stack register to the code RAM's enable (27 logic levels, 10 of them
  carry chains); that is R5's work.
- **Per LUT,** the WPU is 7–10× the size of Ibex. It does more work per LUT than WAMR
  classic (1.5–3.1×), about the same as WAMR fast (0.9–1.6×), and the same or less
  than Wasm3 (0.64–1.08). Native C does 10–20× the WPU's work per LUT; so WAMR AOT,
  with its bounds checks, would have to be over 10× slower than native C to fall
  behind the WPU.
- **Against CHERIoT** running C, with hardware compartments, the estimate is that
  CHERIoT does about 3–4× the WPU's work per LUT.
- **How small a WPU could be,** as arithmetic only (not built): one context without
  the float unit and the two caches (memory as one-cycle SRAM, as Ibex has here)
  would be roughly 10 k LUTs, about 2× Wasm3's work per LUT at today's clock.
  Against CHERIoT running C it would be about 0.7×, and about 1.3–1.5× at R5's
  clock target (250–300 MHz), if pipelining adds little area.
- **Memory, not counted above.** An interpreter adds 100–136 KB of code over native
  C, and its instance needs 3–75 KB beyond the linear memory and the Wasm stack
  (which the WPU also needs). The WPU needs no runtime code on the device: the
  converter is untrusted and can run anywhere. In a microcontroller, SRAM and flash
  take much of the die, so this matters against interpreters, not against CHERIoT,
  which needs neither. Turning it into area needs ASIC numbers, not FPGA ones.

**Caveats:**
- Ibex gets one-cycle memory for code, data and stack, the best case. The WPU's
  cycles are from the board, with code and linear memory in DDR behind its caches.
- The WPU's area includes its float unit, caches, contexts, debug (breakpoints,
  watchpoints) and its on-chip memories; Ibex's includes no memory, bus or
  peripherals. Block RAM is listed, not counted per LUT.
- The maximum clocks come from implementation at a 250 MHz target (from the worst
  negative slack). At that target Vivado replicates logic: the 8-context core uses
  27.4 k LUTs here, against 26.5 k for the whole WPU block on the board at 100 MHz.
- The 1-context design is taken to run in the same cycles as the board's 8-context
  build (one program alone does).
- The `maxperf` firmware is built for rv32imc, so it does not use Zcb or Zcmp
  (they make code smaller; their effect on cycles was not measured).
- fib_iter(93) is a few hundred cycles, mostly the call; native C on rv32 needs 3×
  the WPU's cycles there because i64 takes two registers.
- The CHERIoT row: area and clock are measured (mainline Ibex with
  `BaseIsaRV32IorCHERIoT`, without tag memory). Its cycles are `maxperf`'s for
  rv32imc native C, because CHERIoT code needs its own toolchain. Real CHERIoT code
  takes somewhat more cycles, so the estimate flatters CHERIoT.
- Native C has no isolation, except on CHERIoT.
- Power is Vivado's vectorless estimate: noted, not used.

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
