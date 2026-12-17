# Demo: one WebAssembly program, three ways to run it

**What it shows:** the same unmodified `.wasm` file runs under Wasmtime, under
WAMR, and on the WPU, with the same answer. Wasmtime and WAMR use the ARM cores to
run it. The WPU runs it in the FPGA, and the ARM cores stay almost idle.

**About 15 minutes.** Numbers below are from 14 Dec 2026, BUILD 0x0115fcca.

## The program

`tests/wasi/primecount.c` counts the primes below N with a sieve of Eratosthenes.
It is plain integer code with one line of output, built once for WASI
(`wasm32-wasip1`, clang -O2). The same `primecount.wasm` goes to all three runners.

```
primecount [N [ROUNDS]]      N = 3000000, ROUNDS = 1 by default
```

ROUNDS repeats the sieve, so a run lasts long enough to watch in `htop`.

## The three runners

| Runner | What it is | Where it runs |
|---|---|---|
| **Wasmtime 51.0.1** | compiles the Wasm to ARM code (Cranelift JIT), then runs it | ARM cores |
| **WAMR 2.4.6 (`iwasm`)** | interprets the Wasm (its fast interpreter) | ARM cores |
| **WPU** | `./primecount.wasm`: Linux starts `wpu-run`, which hands the program to `wpu-mgrd`; the WPU core runs it; system calls come back to `wpu-run` | the FPGA |

## Before the demo

1. **Power the board, connect the USB cable.** Wait about a minute.
2. **Log in:** `ssh xilinx@192.168.3.1` (USB). If the USB link is down, use Wi-Fi:
   `ssh xilinx@192.168.0.188`.
3. **Check the board:**
   ```
   date                              # the right date (the board has no RTC battery)
   systemctl is-active wpu-mgrd      # active
   cd ~/wpu/demo && ls               # bin/  compare.sh  primecount.wasm  pthreads.wasm  threads.sh  threads.wasm
   ./primecount.wasm 1000            # 168 primes below 1000; the largest is 997
   ```
   The first `./primecount.wasm` converts the module and caches it
   (`~/.cache/wpu/`), which takes about a second. Run it once before the audience
   arrives.
4. **If anything is missing,** from the repository on the development machine:
   `make board-demo`. It installs the daemon, Wasmtime and `iwasm` (and a second
   `iwasm` with wasi-threads for §5), and copies the programs and the scripts.
5. **Open two terminals** on the board: one for commands, one for `htop`.

## The demo

### 1. The same file, the same answer (2 min)

```
cd ~/wpu/demo
bin/wasmtime run primecount.wasm 3000000
bin/iwasm primecount.wasm 3000000
./primecount.wasm 3000000
```

All three print `216816 primes below 3000000; the largest is 2999999`.

*Say:* the last one runs like any program, `./primecount.wasm`. There is no runtime
on the command line. Linux sees the Wasm magic number and hands the file to the WPU.
The file is the same bytes as for the other two.

### 2. Watch the CPU (5 min)

In the second terminal: `htop`. In the first:

```
bin/wasmtime run primecount.wasm 3000000 30     # ~7 s
./primecount.wasm 3000000 30                     # ~49 s
```

- **Wasmtime:** one ARM core at 100 % in `htop` for the whole run.
- **WPU:** the cores stay idle. `wpu-run` sleeps; `wpu-mgrd` sleeps on the WPU's
  stop interrupt. Press `Ctrl-Z` in the middle: the program stops on the WPU.
  `fg` continues it.

### 3. The numbers (5 min)

```
./compare.sh            # about 3 minutes
```

`primecount 3000000`, 10 rounds:

| Runner | Wall | CPU of the process | Board CPU busy (4 cores) |
|---|---|---|---|
| Wasmtime (JIT) | 2.2 s | 2.1 s | 25 % (one core) |
| WAMR (interpreter) | 7.2 s | 7.2 s | 25 % (one core) |
| **WPU** | 16.4 s | **0.02 s** | **0 %** |
| 4 at once: Wasmtime | 5.4 s | | 99 % |
| 4 at once: WAMR | 9.5 s | | 100 % |
| 4 at once: WPU | 66.5 s | | **0 %** |
| side by side: 4 Wasmtime on the cores, while 1 runs on the WPU | 6.7 s | | 99 % |
| ... and the WPU's run | 16.5 s | | |

*Say:*
- **The WPU uses no CPU.** 20 ms of CPU for a 16 s run: starting, one host call to
  print, and the exit.
- **It is slower.** One WPU core at 100 MHz runs about 80 million Wasm instructions
  per second. That is 2.3 times slower than WAMR's interpreter and 7.5 times slower
  than Wasmtime's JIT, on one 1.2 GHz core. Four programs share the WPU's one core,
  so four take four times as long. More cores (R4) and a higher clock (R5) are on
  the roadmap ([roadmap.md](roadmap.md)).
- **It adds compute instead of taking it.** Side by side, the WPU's run takes the same
  16.5 s while the ARM cores run four Wasmtime copies. Wasmtime is a little slower
  (6.7 s instead of 5.4 s): both share the DDR memory.

### 4. Isolation (optional, 3 min)

```
cd ~/wpu/mgrd/demo
./snoop.wasm            # tries to read past its own memory
```

It ends with `trap OOB_MEMORY`. The core's bounds check stopped it, not software.
Every program gets its own memory, table and stacks, enforced in hardware
([r1.md](r1.md)).

### 5. Threads (optional, 3 min)

```
./threads.sh            # about 10 seconds
```

Two threaded programs (R2): pthreads in C, where 4 workers take one mutex per item
(they contend all the time), and Rust `std::thread`, where 8 threads use an atomic
counter, a channel, a `Mutex<HashMap>` and a barrier. Wasmtime is not in the table:
it dropped wasi-threads (v51). WAMR's interpreter runs them with its wasi-threads
build.

| Runner | Wall | CPU of the process | Board CPU busy (4 cores) |
|---|---|---|---|
| WAMR, pthreads 4 x 200,000 | 0.64 s | 2.14 s | 87 % |
| **WPU**, pthreads 4 x 200,000 | **0.47 s** | **0.03 s** | **5 %** |
| WAMR, Rust 8 x 100,000 | 0.57 s | 0.97 s | 44 % |
| **WPU**, Rust 8 x 100,000 | 1.18 s | **0.04 s** | **7 %** |

Measured 17 Dec 2026 on VERSION 10 with QUANTUM 1,024 (the managers' default since
that day) and D-087: the median of 6 runs on a quiet board. At QUANTUM 256 the WPU
took 0.53 s and 1.53 s (the 6-hour soak's means of 1,483 runs: 532 ms and 1,533 ms);
on VERSION 9, 1.13 s and 1.27 s.

*Say:*
- **Each thread is a hardware context.** The WPU switches between them itself;
  `memory.atomic.wait` and `notify` are instructions of the core. The ARM cores
  only start the threads and print.
- **WAMR uses all four ARM cores** for the C program (2.1 s of CPU in 0.65 s): each
  thread is an OS thread, and the contended lock costs it system calls. The WPU
  runs the same program faster, in 0.47 s on one core at 100 MHz, using 27 ms of
  ARM time: a thread that finds the lock taken gives the core to the next context
  at once.
- **The Rust program is the WPU's slower case** (1.18 s, against WAMR's 0.57 s on
  four cores). Its `std` Mutex spins on plain loads (about 100) before it waits,
  and the hardware ends a waiter's slice early only at a failed compare-exchange,
  so spinning threads take turns on the core while the lock's holder waits for its
  own ([r2.md](r2.md) §9). QUANTUM 1,024 took it from 1.53 s to 1.18 s, a little
  faster than VERSION 9 (1.27 s; §10).
- **The Rust program asks for 32 MiB** (`wpu-run --pages 512`): each thread's stack
  comes from the program's memory, and std gives each 2 MiB.

## Questions people ask

- **Why is the WPU slower?** The WPU is one core at 100 MHz. Each ARM core runs at
  1.2 GHz. The WPU runs about 1.2 cycles per Wasm instruction, which is good for a
  100 MHz core. The JIT turns Wasm into native ARM code. The point of R1 is
  isolation and freeing the CPU; speed comes from more cores and a higher clock.
- **Why a sieve and not trial division?** The WPU divides one bit per cycle (68
  cycles for a `%`), so trial division takes 150 s on the WPU against 16 s with
  WAMR. A faster divider is on the list.
- **What does the WPU run exactly?** The `.wasm` is converted once to a WPU image
  (branch targets resolved, instructions predecoded) and cached. The WPU then runs
  it in hardware. WASI system calls go to `wpu-run`, the program's own Linux
  process: about 16 µs per call ([benchmarks.md](benchmarks.md)).
- **How many programs at once?** 8 hardware contexts, 16 live programs (the rest
  swapped out in the daemon), any number waiting.
- **Can a program escape?** Every memory access, call and table entry is checked by
  the core. The checks are proven formally (SymbiYosys) and tested against hostile
  programs ([r1.md](r1.md)).

## If something goes wrong

| Symptom | Fix |
|---|---|
| `ssh` to 192.168.3.1 hangs | use Wi-Fi: `ssh xilinx@192.168.0.188`; if neither works, power-cycle the board |
| `./primecount.wasm` says `connect to the WPU daemon ... (is wpu-mgrd running?)` | `sudo systemctl restart wpu-mgrd`, then `systemctl status wpu-mgrd` |
| `./primecount.wasm: cannot execute binary file` | binfmt_misc is not registered: `sudo systemctl restart wpu-binfmt` |
| the first run is slow | that is the conversion; it is cached after the first run |
| the date is wrong | `sudo date -s "YYYY-MM-DD HH:MM"` (TLS and logs need it) |
| `compare.sh` takes too long | `./compare.sh 3000000 3 4` (fewer rounds) or `./compare.sh 3000000 10 1` (skip the copies) |
| `threads.sh` says `bin/iwasm-threads: No such file` | `make board-demo` builds it on the board (about 2 minutes) |
