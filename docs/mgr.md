# The native manager (R1, D-065)

`sw/wpu-mgr` is the manager in Rust: it runs on the board's A53 as a static binary,
loads converted programs into hardware contexts, serves their host calls and runs
WASI for them (preview 1, and 0.2 since R3). The Python manager (`sw/wpu`) stays as the reference and
drives the simulation; the converter stays in Python and runs offline
(`tools/wpu_convert.py`, `.wasm` → `.wpu`).

```
make wpu-mgr                                  # the board binary and the .wpu programs
make board-mgr BOARD=xilinx@192.168.0.188     # R1 demo + host-call benchmark on the board
sudo ./wpu-mgr info                           # on the board, after load_bit.py
sudo ./wpu-mgr run [--env K=V] [--stdin F|-] [--pages N] [--fuel N] [--stats] prog.wpu args...
.venv/bin/pytest -q tests/rtl/test_mgr.py     # against the simulated shell
```

## Pieces

| File | What |
|---|---|
| `src/regs.rs` | the host-port map, **generated** from `sw/wpu/device.py` by `tools/gen_mgr_regs.py` (a test checks it is current) |
| `src/image.rs` | the `.wpu` format (`sw/wpu/image.py`) |
| `src/transport.rs` | `Board` (registers through `/dev/mem`, linear memory in a CMA buffer from zocl) and `Sim` (a socket to cocotb) |
| `src/wpu.rs` | pools, shared code regions, instantiation, calls, the host-call loop, linear-memory access |
| `src/wasi.rs` | WASI preview 1, a port of `sw/wpu/wasi.py`, over any `GuestMem` |
| `src/wasi2.rs` | WASI 0.2 (R3, D-096): the canonical ABI's lowering, handles, streams, `poll`, the file system |
| `src/canon.rs` | the canonical ABI for calls between programs (R3, D-098): types, lifting, lowering |
| `src/wasi3.rs` | WASI 0.3 (D-099): streams, futures, waitable sets and tasks, and the host functions on component values |
| `src/compose.rs` | compositions (D-098): the converter's file, `wpu-run`'s side of a call between programs, the daemon's side |
| `src/fs.rs` | the file system's operations, confined to the preopened directories, and preview 1's functions on them |
| `src/broker.rs`, `src/mbox.rs` | the broker's side of a tenant's worker; the shared mailbox, and in it a program's gate (D-091) |
| `src/worker.rs` | the worker process: WASI for one tenant, its sandbox, its view of memory |
| `src/main.rs` | `info`, `run`, `demo` (the R1 demo), `bench`, `daemon`, `exec`; `--inproc` keeps WASI in the manager |
| `src/daemon.rs` | wpu-mgrd (D-069): the socket, the protocol, a program's threads |
| `src/sched.rs` | which programs' threads hold the contexts: the queue, turns and handoffs (D-087); isolation between programs (`--isolate`, D-089; the slots' rotation and clock, D-091) |
| `src/step.rs` | `--isolate users` (D-113): the slots of all cores in step, one user's programs at a time |
| `src/client.rs` | wpu-run (D-069): conversion cache, the request, the sandbox, serving WASI |
| `src/irq.rs` | the stop interrupt (UIO): spin, then sleep |

## Linear memory, directly

The Python manager reaches a tenant's memory 32 bits at a time through the host port.
The native manager reads and writes it in place in the DDR buffer:

1. **Buffer:** at start it allocates the window from zocl (`DRM_IOCTL_ZOCL_CREATE_BO`
   with the CMA flag, the same allocator PYNQ uses), maps it non-cacheable, and points
   the WPU's DDR window at it. It then invalidates the cache, which may hold lines of
   an earlier manager's buffer. The Python manager now does the same when it opens
   the WPU, so a window never points at a buffer that went back to the kernel.
   The window is the largest power of two up to 128 MiB (MEM_WIN) that fits in
   free CMA less 8 MiB. The board boots with `cma=256M` (`/boot/uEnv.txt`, D-069),
   so it gets 128 MiB: 240 pages per context with 8 contexts.
2. **Before the first access in a host call:** wait until no zero fill is running
   (`FILL_BUSY`) and the write buffer has drained (`MCACHE.idle`). The stopped
   context's last stores are then in DDR. The wait is bounded in WPU cycles
   (200,000); if other tenants keep the buffer busy that long, the call uses the host
   port instead (counted, `--stats`).
3. **After writing:** complete the writes (`dsb sy`) and invalidate the cache before
   RESUME. A pending invalidate blocks new requests until it starts, so the resumed
   context cannot hit a stale line. An invalidate walks the 1,024 lines (about 10 µs,
   all contexts wait) and also empties the instruction cache, so the core then
   refetches its code. Small writes avoid it: a worker that wrote at most 8 ranges of
   256 bytes in all lists them in the mailbox, and the broker writes the same words
   again through the host port, which updates the cache (`Mem::rewrite`). `fd_write`'s
   byte count and short reads take that path; a large read still invalidates.

`WPU_MGR_PORT_ONLY=1` forces the host-port path (the tests run both).
`WPU_PROFILE=1` makes the manager or daemon time each stage of every host call and
log the means when a program ends, with the cost of one register read and write at
start (docs/benchmarks.md, host-call cost).
`WPU_MARKS=N` (for the daemon, in `/etc/default/wpu-mgrd`) makes the daemon and every
client record each step of a switch and of a host call, time-stamped (with the core's
counters where they matter), in N million 32-byte records in
`/dev/shm/wpu-marks.PID`, with no lock or system call per mark (`mark.rs`); a client's
sandbox then also allows `getcpu`. `tools/board/marks.py` follows a program's turns
and host calls through them (and, in slots, each program's gate and when its client
waited at it). The PYNQ kernel has no ftrace or kprobes, so the marks
stand in for them. It does have the A53's PMU (perf_event, though not the perf tool):
`tools/board/pmc.c` counts events in one thread, `samp.c` samples its PC, and
`prof.py` sets two samples side by side by function (`r2.md` §10). The daemon names
its threads `pN` (program N's first thread) and `pN.S` (its thread in slot S), and
the slot clock `slots`.

## Bitstream

The manager does not load bitstreams yet: `tools/board/load_bit.py` loads it with
PYNQ (which also sets the clocks from the `.hwh`), then the manager takes the WPU
over. On start it halts what an earlier manager left running and clears every
context's capabilities.

## Results on the board (2026-12-13, BUILD 0eb06366)

- The R1 demo passes: seven tenants at once, the same instruction counts as under the
  Python manager; fence 0, DDR window errors 0, no host call fell back to the port.
- `fd_write`: 13.1 µs per host call (11.4 µs of it in the manager) against 305 µs with
  the Python manager. Most of what remains is about 30 register accesses per call
  through `/dev/mem`.
- With WASI in sandboxed workers: the demo passes the same way; `fd_write` takes
  19.8 µs per host call.

## Broker and workers (D-066)

The manager process is the **broker**: it owns the WPU registers and the DDR buffer,
loads programs, sets their bases, limits and capabilities, and serves memory.grow.
Every tenant's WASI runs in a **worker**, the same binary started as `wpu-mgr worker`
with the mailbox on fd 3 and its setup (arguments, environment, stdin, imports, its
memory slice, its uid) on stdin.

- **Mailbox** (`mbox.rs`): a memfd both map. A state word moves the turn (CALL,
  MEMOP, MEMDONE, ALLOC, ALLOCATED, DONE, QUIT) with release/acquire ordering and a futex; each side
  spins briefly before sleeping. The broker notices a dead worker (`waitid`
  WNOWAIT) and fails the call.
- **Results that need memory** (WASI 0.2, D-095): the worker answers ALLOC with up to
  16 blocks (alignment, size) instead of DONE. The broker runs the program's
  `cabi_realloc` for each in the stopped context (`Program::allocate_in_guest`), then
  posts ALLOCATED with their addresses and the memory's size, which may have grown.
  The worker writes the results there, and answers DONE (or ALLOC again, if more
  blocks are left). `get-environment` is one such round trip per 16 blocks, not one
  per string.
- **Compositions** (D-098): the worker (`wpu-run`) maps every program's memory. To call
  another program it answers RUN (program, export, arguments) instead of DONE; the
  daemon runs the export in that program's context and posts RAN with the results, or
  CALL first if the program itself makes a host call: calls nest. ALLOC names the
  program too (`r3.md` §5).
- **Calls the core makes itself** (VERSION 13, D-105): the daemon writes a gate for every
  import of a composition that takes and gives values only (the converter marks them),
  and opens each program that is resident and has nothing to do. The core then calls it
  with no manager in between. If one of the two stops in the middle, the caller's host call
  arrives as always; the daemon stops the callee (`Program::settle`), asks the client, and
  goes on with the callee where it was when the client says to run it. `cabi_realloc` runs
  without gates: it may not leave its component. `WPU_GATES=0` in the daemon's environment
  turns them off, to compare.
- **WASI 0.3** (D-099): a program is a composition of one or more. Waits, streams and
  futures are the worker's own business, in the host call that needs them. For a task
  lifted async the daemon posts CALL with the index TASK and no program running; the
  worker answers RUN for `run` and for each callback, and at last the task's status
  (`r3.md` §6).
- **A call that waits** (D-101): DONE with the status LEAVE leaves the program in its
  host call. Whoever ran it gets RAN with the count LEFT; RUN of function LEFT goes on
  with the call, its results as the arguments (`r3.md` §7).
- **Memory:** the worker maps its tenant's region (64 KiB-aligned in the buffer) from
  `/dev/mem` and closes it. The mapping is device memory, so it copies with aligned
  accesses. The broker tells it per call whether DDR is current (the drain check
  above); if not, or in simulation, the worker asks the broker for each read and
  write through the mailbox (64 KiB data area). The worker reports what it wrote
  (a few small ranges, or "too much"); the broker rewrites the ranges through the
  port, or invalidates the cache before RESUME.
- **Sandbox**, once the slice is mapped:
  - new mount, network, IPC and UTS namespaces; `chroot` to the empty
    `/run/wpu-mgr/empty`;
  - rlimits: 8 files, no core, no file size;
  - its own uid and gid (61000 + context), no supplementary groups, `no_new_privs`;
  - seccomp allowlist: write, futex, clocks, sleep, memory management (`mmap` of
    anonymous memory only), signals for `abort`, `getrandom`, `close`, exit.
  - The worker dies with the broker (`PR_SET_PDEATHSIG`).
- **Checked on the board** during the demo, from `/proc`: each worker has its own uid,
  no groups, `NoNewPrivs 1`, `Seccomp 2`, root `/run/wpu-mgr/empty`, fds 1, 2, 3 only,
  its own mount and network namespaces, and exactly one `/dev/mem` mapping of 4 MiB,
  its own tenant's memory.
- **Cost:** `fd_write` takes 19.8 µs per host call with a worker against 13.0 µs with
  WASI in the manager (`--inproc`), about 7 µs for the two hand-offs. A worker's first
  call also waits for it to start (about 3 ms).

## File system (in workers only)

`wpu-mgr run --dir HOST[::GUEST] --dir-ro HOST[::GUEST] ...` preopens directories, as
wasmtime does. `src/fs.rs` implements the preview 1 file functions: path_open, read,
write, pread, pwrite, seek, tell, close, renumber, sync, fdstat, filestat (get, set
size, set times), readdir, create and remove directories, unlink, rename, link,
symlink, readlink, and prestat for the preopens.

Three layers keep a tenant inside its directories:

1. **Path resolution:** every path is resolved from its directory fd by
   `openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)`. Absolute paths, `..` past the
   directory and escaping symlinks fail with `EPERM`, as in wasmtime. Operations on a
   name open the parent that way and act on the last component only.
2. **Mount namespace:** the worker's root is its own tmpfs, read-only, holding only the
   tenant's preopened directories as bind mounts (nosuid, nodev, noexec; `--dir-ro`
   read-only).
3. **The tenant's uid:** the directories are opened after the worker drops to it, so
   the kernel checks the tenant's own permissions.

seccomp allows `openat2` but not `openat`. A worker running hostile code is still
held by layers 2 and 3.

**Checked on the board** (2026-12-13): `tests/wasi/files.c` (wasi-sdk) in a sandboxed
worker prints exactly what it prints under wasmtime and leaves the directory empty.
It covers files, seek, append, pread, fstat, rename, hard and symbolic links,
readlink, listing, truncate, cleanup, and three escapes: `../`, an absolute path, a
symlink to `../..`. With `--dir-ro` every write fails with "Read-only file system".

Found on the way:
- `openat2` refuses a mode unless it creates the file, and `O_TMPFILE` includes the
  `O_DIRECTORY` bit.
- seccomp needs `renameat` (38) on this aarch64 musl, not only `renameat2`; the
  kernel's audit log names the syscall that was refused.

`WPU_MGR_TRACE=1` prints every host call with its arguments and result to stderr, and
for threads (R2) every start, stop, park and unpark with the context's PC, SP, CSP,
FP and GEN, and the contexts a memory.grow or a park halts.

## ./prog.wasm (D-069)

```
make board-mgrd BOARD=xilinx@192.168.3.1      # install wpu-mgrd, wpu-run, binfmt_misc; run hello.wasm
./prog.wasm args...                           # on the board, as any user
WPU_STATS=1 ./prog.wasm                       # + time, instructions, host calls
sudo systemctl stop wpu-mgrd                  # give the WPU back to the tests and board-* targets
make board-daemon BOARD=xilinx@192.168.3.1    # install, then check the daemon against the model
```

**Which check gates a change:** `make board-daemon` for software-only changes to
wpu-mgrd and wpu-run, about 1 minute (`tools/board/daemon_check.py`). Eight programs
(stdin small and 60 KB, traps, 2,000 writes, tail calls) run alone, then three copies
of each at once with the `hello`s waiting 3 s for stdin, then 10 long ones with one
stopped and continued and one killed while stopped, then one more. Every output and
status is compared with the Python model's (cached in `build/board-daemon/expect`),
and the daemon's log must show swaps, the pause, the halt, and no errors. Then the
threaded programs (R2: `tests/sw/daemon_threads.py`, pthreads in C, Rust std
threads) alone and all at once, each checked by its exit status or exact output,
and the log must show waits the daemon kept. The
simulation (`tests/rtl/test_mgr.py`, ten simulations, up to three at
once; `WPU_FPU=0` for a core without the float unit) stays the gate for RTL changes
and before a Vivado build: it checks the manager against the RTL itself, deterministic,
with the paths the board no longer takes (memory through the mailbox).

- **wpu-mgrd** (`wpu-mgr daemon`, systemd `wpu-mgrd.service`) loads the bitstream,
  owns the WPU, takes the stop interrupt and listens on `/run/wpu/wpu.sock`. Each
  connection gets a hardware context, or waits for one (at most 64 waiting). It
  parses the image itself and bounds every memory request by the context's memory.
- **wpu-run** (`wpu-mgr exec`, a link `/usr/local/bin/wpu-run`) is what
  binfmt_misc starts for files beginning with `\0asm` or `WPUI`. A `.wasm` is
  converted once (`python3 /usr/local/lib/wpu/tools/wpu_convert.py`) and cached in
  `~/.cache/wpu/<sha256>.wpu`. On a core without the float unit (D-107) the daemon
  answers a program that has float instructions with a status of its own
  (`NO_FLOAT_UNIT`); wpu-run converts it again with software floats (D-108), cached
  beside the other, and asks again. An image converted by hand is refused with the
  option to convert it with (`--floats soft`). The process serves the program's WASI as the
  invoking user: arguments, environment, stdin (read live, when the program reads it),
  stdout, stderr, and the current directory as `.` (read-write).
- **Sandbox:** the kernel has no Landlock, so wpu-run uses what the worker uses, in
  an unprivileged user namespace: new mount, network, IPC and UTS namespaces, a
  read-only tmpfs root holding only the current directory, no capabilities,
  no_new_privs and the worker's seccomp allowlist (plus `ppoll` and `recvfrom`).
- **Ctrl-C** ends wpu-run; the daemon sees the socket close and halts the context
  within 100 ms (or at once, if the program is in a host call).
- **Ctrl-Z, SIGSTOP, a debugger:** SIGSTOP cannot be caught, so wpu-run does nothing;
  the daemon reads the client's state from `/proc/<pid>/stat` (pid from
  SO_PEERCRED) every 100 ms while the program runs. Stopped (`T` or `t`): it sends
  HALT and waits; continued: RESUME with the context's generation, and the program
  goes on where it stopped (no RTL change: HALTED + RESUME is how the debugger
  continues). A stop that comes during a host call needs nothing: the call waits in
  the mailbox for the stopped client. Logged as `paused` / `continued`. SIGTERM,
  SIGINT and SIGHUP cancel the task of a WASI 0.3 program that can be told (D-102,
  `r3.md` §8, `signal.rs`): the client's business alone. For any other program they end
  wpu-run, which ends the program as above.
- **Privileges:** wpu-mgrd starts as root to open what needs it (the register
  window through `/dev/mem`, the zocl render node, the UIO interrupt, the socket),
  then becomes the system user `wpu` (`--user`; install.sh creates it) for good:
  every thread, no groups, no capabilities, `NoNewPrivs 1`, and not dumpable, so no
  process of that user can ptrace the daemon or read `/proc/<pid>/mem` (the register
  window is in its memory). It reads clients' `/proc/<pid>/stat`, which needs no
  privilege. Not started as root (the simulation), it stays as it is.
- **Stop interrupt:** after resuming a context the daemon spins on its STATE for
  100 µs (`--spin-us`; a longer time hides a small timing trace and costs ARM time, `r4.md` §8), then enables the context's IRQ_EN bit and sleeps. One thread
  takes the interrupt (the PYNQ image's `fabric` UIO device, GIC SPI 89) and wakes
  the contexts whose IRQ_PEND bits were set. A long computation costs no CPU.
- **binfmt_misc** is not in the PYNQ kernel: `boards/ultra96v2/binfmt_misc` builds
  Linux v5.15.19's `fs/binfmt_misc.c` as a module on the board, against the board's
  own kernel tree. Its file system is mounted at `/run/binfmt_misc`
  (`wpu-binfmt.service`).
- **Memory (D-070):** with CMA pinned on the kernel command line
  (`cma=256M@0x6d800000`, `boards/ultra96v2/boot/uEnv.txt`) the window is all of
  CMA (256 MiB, `MEM_AW` 28). The code area is a buffer of its own (CODE_OFF points
  at it) and so is each program's linear memory (its maximum size, allocated at
  start). The daemon exports it as a dma-buf; wpu-run maps it, so host calls read
  and write the program's memory in place (the broker's mapped path: the daemon
  drains the WPU's write buffer before the call and invalidates the cache after a
  write). Whatever wpu-run keeps mapped stays allocated to it: the kernel frees the
  buffer only after the last mapping, so it never sees another program's memory.
  Without a pinned CMA the daemon carves one shared buffer as before and wpu-run
  asks for memory through the mailbox. The host port reaches a program's memory at
  PORT_BASE (the fallback when the write buffer does not drain).
- **Cached for the client (D-104):** the buffer of a program without threads comes from the
  kernel's CMA heap (`/dev/dma_heap/reserved`) and is imported into zocl. The dma-buf
  maps cached, the daemon's own mapping stays uncached. `worker::dev_read` drops the
  lines before it reads, `dev_write` puts them back after it writes. A program with
  threads keeps a zocl buffer, uncached on both sides, since a cached write puts back a
  whole line. `WPU_UNCACHED=1` in the daemon's environment turns it off
  (`r4.md` §6, `tools/board/readpath.c`).
- **Swapping (D-072):** up to `--alive` programs (default twice the contexts) are
  live; each gets `--pages` or an equal share of the memory. With buffers of their
  own the share is measured when the daemon starts: it allocates the live
  programs' buffers (the CMA window less the code area and 16 MiB for other
  drivers and fragmentation, split evenly), counts those that fit and frees them.
  CmaFree would mislead: the kernel lends free CMA to the page cache, which an
  allocation moves out again (after hours up it said half). A program whose buffer
  still does not fit waits, without a context, while another program holds one
  (logged `waiting for memory`). A program gives its
  contexts to waiting ones when its turn (100 ms) is over, all of them at once
  (D-087, `src/sched.rs`), while its client is stopped, or when a host call has
  blocked 10 ms (stdin): it is **parked** (registers and the used stack, call stack,
  globals and table saved in the daemon; code and memory stay in DDR) and later
  swapped into whichever context is free. Programs wait in order; a parked program
  never waits behind new ones that the live limit holds back. The
  daemon logs each program's swap count when it ends. On the board (BUILD
  0x0115fcca) primes 1,000,000 takes 1.59 s alone, and 1.71 s per program for 8,
  16 or 24 at once on 8 contexts: beyond the contexts swapping adds nothing visible
  to the time-slicing of the one core (about 130 swaps per program at 24). Programs
  waiting for stdin give their contexts away, and Ctrl-Z parks a program while
  others wait. With `WPU_SWAP_CHECK` set the daemon reads back every swap-in and
  logs any difference (the simulation test does).
- **Isolation between programs: `wpu-mgrd --isolate MODE`.** The service reads its options from
  `/etc/default/wpu-mgrd`, for example `WPU_MGRD_ARGS="--isolate users"`; then `systemctl restart wpu-mgrd`.

  | Mode | What programs can learn of each other from timing | Cost |
  |---|---|---|
  | `slots` (default) | on one core only a trace (0.5% on stretches over 100 µs, from the ARM's wake-up for a host call, [r4.md](r4.md) §8); across two cores, clearly how much the other uses the memory (up to 13%) | a slot each in turn |
  | `users` (D-113) | between programs of different Linux users only that trace, on all cores (0.1% at most across cores); between programs of one user as `slots` | a core idles when the user whose slot it is has no program on it |
  | `soft-slots`, `turns` | as `slots` on one core, kept by the manager and less exact (D-089, D-091) | more than `slots` |
  | `off` | which cache lines others use, and when they run | none |

  Memory, code and state are isolated by the hardware in every mode. `r4.md` §8 explains
  `users`, with what it does not hide.
- **Isolation in the core's slots (D-092, D-093; VERSION 11 and 12):** `--isolate
  slots`, the default. Each live program is a domain (1 to 15) in the core's own
  schedule; the core runs only the slot's domain, in slots of `--slot-len` cycles
  (100 ms by default) on a grid it keeps itself, and switches in a fixed pad (the
  context leaves, both caches are emptied), so every slot starts on its cycle
  whatever the last program did. Programs stay resident in their contexts while
  their threads fit an equal share; when the program whose slot is next needs
  more, the current one gives its contexts back as its gate shuts, its threads
  parking by the save engine (CMD_SAVE into an image of the program's own) in its
  own window, and the next one's threads load in the pad or its own window. Its
  client serves host calls only in its slots, held at a gate (D-091), and the bytes
  a worker wrote go through the port with its domain (PORT_DOM), so they never land
  in another domain's slot. `r2.md` §10 has the measurements. A program that becomes
  live on a core where none is starts at once: the slots begin anew, the caches emptied
  first, as nobody else is there who could learn from when they begin. (Until 26 Dec
  2026 it waited for the end of the empty slot, 50 ms on average: a short program took
  48 to 124 ms, now about 50.) With `users` it still waits, as the cores' slots keep step.
- **Isolation by the manager (D-089, D-091):** `--isolate soft-slots` (the default
  from 17 to 21 Dec 2026) or `turns` (`off` shares the core; the service reads
  `WPU_MGRD_ARGS` from `/etc/default/wpu-mgrd`) runs one program at a time, its threads on every context; both caches are emptied and the notify filter
  handed over when another program gets the core, and turns start 5 ms after a
  100 ms boundary, so a program cannot tell from the cache or the clock what another
  does with them. In `soft-slots` the live programs take turns in a fixed rotation: each
  program's turn comes round whether it wants the core or not (a clock thread,
  `slots`, ends and starts them), and its client serves its host calls only in its
  turns, in steps, held at a gate in between (D-091), so neither its pauses
  nor its long host calls show; a program that waits costs the others its turns. A
  program that starts waits for the boundary (`r2.md` §10 has the measurements and
  the cost). `WPU_SCHED_TRACE` logs
  the turns. What the daemon does for one program takes no time that another's past
  sets: the host-call and switch paths allocate nothing in steady state (D-090; the
  heap, musl's, is every program's).
- **Threads (R2, D-077, D-080):** a program that imports `wasi.thread-spawn` runs
  each thread in a context of its own, from an OS thread of the daemon, up to 32
  threads (`wpu-run --threads N`). A program asks for a context for each thread
  that waits for one and, while any does, for each of its active threads without
  one, so it comes back from a turn whole; its threads share them (D-087). A thread
  that wants a context while its program holds others takes one from a thread
  WAITING in its context, which is parked by PARK (VERSION 10) at once; an idle
  waiter is parked for anyone after a tick (D-086; with the core's slots, after a
  whole turn of its own program, D-097). A notify finds a parked wait
  through the host (the notify filter, D-085). wpu-run serves each thread's calls from a thread of its own (a mailbox
  slot each), so a blocked read does not stop another thread's output. Details:
  `r2.md` §7.
- **Threads on both cores (R4 step E, D-114):** on a build with two linked cores a program with two threads or more
  gets both while no other program is there. `wpu-run --one-core` keeps it on one. Details: `r4.md` §9.
