# Ideas and explorations

Questions we explored in conversation, and what we concluded at the time. These are
not decisions ([decisions.md](decisions.md)) and not plans ([roadmap.md](roadmap.md)):
nothing here commits the project to anything. Numbers marked as estimates were not
measured. Newest first.

## A program's host call served during another's slot (17 Dec 2026)

**Question:** with slots (D-089), does a host call that one program starts near the
end of its turn tell the next program anything while it is served?

Only the program's Wasm stops at the boundary. Its client process (`wpu-run`, the
WASI side) goes on serving the call, so a long call (a large write to a file, say)
keeps an A53, the ARM's L2 and DDR busy in the next program's slot. The spy's host
calls are served by the same A53s and L2, so in principle it can see that.

**Measured (17 Dec, VERSION 10, after D-090):** beside a program that writes 64 KiB
to `/dev/null` over and over, nothing (those calls end within microseconds). Beside
one whose writes go through a pipe to `cat`, 8 MiB a call (300 ms each: the client
reads the program's memory through its uncached mapping at 27 MB/s), two things:

- The other program, blocked at a boundary, does not want the core, so the spy gets
  that slot too: its turns are 200 ms, the period 310 ms (210 beside one that
  computes). This is the leak `r2.md` §10 already names (slots show whether the
  other program wanted the core); a fixed schedule hides it.
- In those turns the spy's calls are 1.3 to 1.8 % slower (16,992 to 17,101 clock reads
  in 200 ms, against 2 × 8,653 to 8,662 beside the computing program): the copy on
  the other A53s and `cat` share the L2 and DDR with the daemon. A turn's reads vary
  by about 12 (sd), so one turn shows it. 1 MiB a call (37 ms) showed it once in
  three runs (−0.6 %). A fixed schedule does not hide this, nor do the domain
  register and the timer in hardware: the call is served on the ARM.

The remedies, roughly in order of cost: stop the client process
(SIGSTOP) at the boundary and continue it at the program's next turn, as the WPU
side already is (a call in progress then takes one more turn); give each domain its
own A53 for its clients (`taskset`; 4 A53s, so at most 4 domains); serve a call
started in a turn only during the program's own turns (the client checks the turn
between steps), which needs the client's work to be cut into steps.

**Then (18 Dec):** the last one, with a fixed schedule, became D-091 (agreed;
`r2.md` §10). SIGSTOP was out: the daemon runs as `wpu` and may not signal another
user's client, and a stop of its own would mix with the user's Ctrl-Z. Beside the
8 MiB writer the spy's turns are 100 ms every 210 ms again, and its reads a turn
are those beside a computing program (+1.7 ± 5.5 in 8,645).

## Which FPGA accelerator card (16 Dec 2026)

**Question:** what is the best FPGA accelerator card for the WPU?

What matters for us, in order:

1. **Where the daemon runs.** Every host call goes to wpu-mgrd. On the Ultra96 it
   runs on the A53s next to the fabric: a host call is 16 µs, 5.8 µs of it about 17
   register reads at 270 ns. Across PCIe a register read is about 1 µs (estimate), so
   a card whose only CPU is the server's pays that on every read; "host call in one
   read" (roadmap) becomes necessary rather than nice.
2. **Logic and on-chip RAM.** Cores are limited by LUTs and block RAM about equally
   (the V80 entry below); UltraRAM takes the larger memories.
3. **Memory bandwidth** is not a limit (50 cores need about 120 GB/s); latency to
   DRAM matters more, through the caches.

| Card | Device | Cores (est.) | CPU next to the fabric | Cost | Port effort |
|---|---|---|---|---|---|
| **Alveo V80** | Versal XCV80, 32 GB HBM2e, 4 x 200G | ~40–50 | 2 x A72 (Linux through AMR; AVED leaves them unused) | $9,495, a year of Vivado (Alveo tier) included; a server with a Gen5 x8 / Gen4 x16 slot and data-centre airflow (passive card) | large: Versal flow (CIPS, NoC, PDI) |
| AWS EC2 F2 (f2.6xlarge) | Virtex UltraScale+ VU47P, 16 GB HBM | ~20–25 | none: the x86 host, across PCIe | about $2/h on demand, $0.70 spot; Vivado licence in AWS's image | medium: same family as ours, AWS's shell, no physical access |
| Alveo U55C | VU47P, as F2 | ~20–25 | none | card plus server | medium |
| Kria KR260 (next board, agreed) | K26 | a few | 4 x A53, as now | $349 | a day |

**Conclusion at the time:** the V80 is the best card for the WPU: twice the logic of
a VU47P, the most UltraRAM, and the only card here whose own Arm cores can run the
daemon next to the fabric, as today. Its 200G ports also allow a WPU that serves
the network without the server. F2 is the cheap way to try PCIe first (no hardware,
no server, tools included), but it gives the worst host-call path. Neither before
R4 (cores): the KR260 comes first.

## Cores and clock on an Alveo V80 (16 Dec 2026)

**Question:** how many cores, and at what clock, would fit on an Alveo V80?

Arithmetic from our build, not a build: the V80's XCV80 has 2,574,208 LUTs,
3,741 BRAM36, 1,925 UltraRAM blocks, 10,848 DSPs and 32 GB of HBM2e (about
820 GB/s); its speed grade is -2 by a third-party listing. One core with eight
contexts (BUILD 073cdcba on the ZU3EG) takes 29,908 LUTs, 13,073 flip-flops,
77.5 BRAM36 and 19 DSPs; the AXI interconnect around it about 2,400 LUTs more.

| Limit | Per core | Cores |
|---|---|---|
| LUTs, at the ~70 % that still closes timing, +10–15 % for Versal (no F7/F8 muxes) | ~34 k | ~50 |
| BRAM36, at 85–100 % | 77.5 | 41–48 |
| BRAM moved to UltraRAM where it fits (the per-context regions, the caches) | | LUTs only: ~50–60 |
| DSPs | 19 | 570 |
| HBM: 50 cores x 16 B x 150 MHz = 120 GB/s of 820 | | not a limit |

So about 40–50 cores today, 320–400 hardware contexts, with BRAM and LUTs about
equal limits. The clock is the earlier estimate (above): ~140–180 MHz for
today's design (on the ZU3EG it closes 100 MHz with 0.28 ns spare), ~350–450 MHz
after R5's deeper pipeline; a device 60–70 % full usually loses 10–20 % of that.
Unknowns: the PL the V80's base shell keeps for itself, R4's interconnect to the
HBM through the NoC and threads across cores, and the device licence (the part is
not in our Vivado install).

## The WPU's writes as whole lines (16 Dec 2026)

**Question:** should the WPU write DDR a 64-byte line at a time instead of one
16-byte beat per store?

Today every store leaves the WPU as one AXI write of one 16-byte beat with byte
strobes (AWLEN 0), so each is a command in the DDR controller's 64-entry write queue,
and on the LPDDR4 a partial write is a masked write. Under `lockbench light 8` the
WPU kept that queue 48 or more deep 3.1 % of the time, 60 times as often as the same
benchmark in WAMR (`tools/board/stall/camwatch.c`, `r2.md` §4). With the board
preset's QoS throttle that is what stalled the PS (D-084 switches the throttle off);
without it, a full queue still makes every other master's writes wait.

Merging stores to the same line before they leave (a small write-combining buffer in
the shell, drained on a fence, an atomic, a host call, a change of line or a few
cycles' timeout), or a write-back cache, would cut the commands by up to four per line
and let the controller write whole bursts. Against it: the flush rules must keep the
memory model (atomics, notify, the host's view through the window), and it is more
logic in the shell. Not measured: how many stores share a line in real programs, and
what it would gain in run time.

## A microkernel in hardware (15 Dec 2026)

**Question:** what if the microkernel itself were in hardware?

A microkernel offers few mechanisms (isolation, threads and scheduling, messages
between isolated parts, capabilities, interrupt and fault delivery) and leaves
policy to unprivileged software. The WPU has or plans most of them:

| Microkernel mechanism (seL4 terms) | WPU |
|---|---|
| Address spaces | descriptors and bounds checks (R1, formally proven) |
| Threads and scheduling | hardware contexts, one-cycle switches, round-robin (R1) |
| Time budgets | fuel in hardware (R1) |
| Notifications, interrupts | wait/notify (R2); an interrupt could be a notify |
| IPC (call and reply) | cross-context calls allowed by a capability (R4 plan, roadmap §5.3) |
| Bulk data between address spaces | the copy engine checked by both descriptors (R4 plan) |
| Fault handling | a trap stops the context and tells the host (R1); could tell a fault-handler context |
| Policy (root task) | the host: wpu-mgrd on Linux |

So it names where R2–R4 already lead. Still to add: faults and interrupts delivered
to contexts instead of Linux, a priority scheduler, and a privileged root context
(itself Wasm) holding the policy. The only trusted software would then be that root
task.

**Why Wasm suits it:** every boundary crossing is a call to an import (no system-call
instruction, nothing to guess); funcref, externref and the component model's resource
handles are unforgeable and live in tables outside linear memory (capability
semantics, which the hardware only has to keep on chip, as it does); stacks are
hardware-managed, so switches stay cheap and frames cannot be tampered with.

**History:** Intel iAPX 432 (objects, capabilities, messages, scheduling in hardware
and microcode) was slow and complex and failed: put mechanisms in hardware, never
policy. The Inmos Transputer scheduled processes and passed messages in hardware
(about a microsecond per switch), limited by its ecosystem (occam). Renesas HW-RTOS
ships RTOS calls in hardware to cut jitter. XPC (ISCA 2019) adds hardware calls
between processes to ordinary CPUs. IBM System/38 (now IBM i) shows a capability
machine interface can last decades if the abstraction is stable.

**Risks:** freezing the wrong call semantics (L4's changed several times; adopt the
component model's rather than invent); fixed numbers of contexts and table sizes
(spill to software, as parking already does); allocation, parking choices and
loading stay in software; proofs must cover lost wakeups and budgets, not only
isolation.

**Where it matters most:** with the WPU as a microcontroller's only CPU (below) it
removes most of the supervisor gap; under Linux, wpu-mgrd would shrink to policy.

## WPU without its float unit (15 Dec 2026)

**Question:** how many LUTs does the WPU need without the float unit?

- Adding the unit (D-064, 13 Dec) cost **+4,708 LUTs**, +1,483 registers and about
  15 DSPs, no block RAM ([benchmarks.md](benchmarks.md), "the float unit").
- So, as an estimate (the design has changed since, and the core has no option to
  build without the unit): the whole design 28,925 → about 24,200 LUTs; the WPU IP
  block 26,519 → about 21,800; DSPs 19 → about 4.
- The float unit is not the biggest cost. Going from 1 to 8 contexts (M4) added about
  8,500 LUTs and 8,800 registers (state and descriptor banks, scheduler, debug). One
  context and no float unit: roughly 15,000 LUTs (estimate), still several times a
  small RISC-V core.
- Without the unit, floats still work: the converter can turn them into host calls
  (D-063, about 15,000 cycles each). Programs without floats lose nothing. A device
  with no host would need software floats compiled into the module.
- Since VERSION 14 the unit is a build option (D-107) and the converter has software
  floats (D-108). Measured then: 29,543 LUTs for the board's core without the unit.

## A hybrid float unit: some hardware, tables, some software (24 Dec 2026)

**Question:** between the float unit (about 4,700 LUTs, D-064) and software floats
(D-108), is there a middle, with tables in block RAM?

- **What software spends:** about 170 instructions for an f64 add or multiply, 205 for a
  divide, 182 for a square root, 36 for a compare (the converter's routines, ordinary
  numbers, call included). Little of an add or multiply is the arithmetic itself, which
  the core's adder and multiplier do in a few instructions. The rest is taking the
  numbers apart, special cases, aligning, rounding and putting together.
- **Tables** give first guesses for divide and square root, the rare operations, and the
  routines need none: the core has an integer divider. Tables do not shorten the rest.
- **A few integer instructions for the software** would: take apart (sign, exponent,
  significand with its hidden 1, kind), shift right keeping what falls out in the lowest
  bit, round and put together. The core has the shifter, the leading-zero count, the
  multiplier and the divider. A guess, not measured: 40 to 60 instructions an operation.
- **Microcode in block RAM** is where memory helps: the routine's steps in a table, run
  on the core's own shifter, multiplier and divider, no instruction fetch. Faster than
  the instructions above, but it adds inputs to the paths that limit the clock (slack
  +0.011 ns in VERSION 13).
- **What the instructions would give** (25 Dec, prototyped in the model as imported
  functions, results all exact): an f64 add in 53 instructions instead of 169, multiply 68
  (19 with a high-half multiply), divide 115; f32 add 53, multiply 25, divide 33. So
  about three times faster than software, and by estimate still several times slower than
  the unit.
- **Outcome:** neither. The unit cost 5,900 LUTs because nearly every operation had its
  own shifter, zero count and comparator. With one of each, the whole unit takes 1,690
  LUTs alone and is as fast as before ([benchmarks.md](benchmarks.md), "a smaller float
  unit"). The instructions would need the same shifter, zero count and rounding, so they
  could save only a part of that.

## Three choices of float unit: large, small, none (25 Dec 2026)

**Question:** should a build choose between the first float unit, the smaller one (D-109)
and none?

- **Two choices exist:** the smaller unit or none (`FPU` = 1 or 0, D-107).
- **The first unit as the third** would add nothing: 3 times the LUTs for the same speed at
  add, multiply and compare, slower at divide and square root, and only 1 to 3 cycles faster
  at conversions and rounding. It would be one more unit to test and to keep correct.
- **A large unit that is faster** would earn its place. An f64 add takes about 11 cycles in
  the unit, of 46 in a loop with its loads and store; divide and square root still take a
  bit a cycle. A guess, not measured: the add in about half, divide and square root in half
  or less, for several thousand LUTs. The core waits for each result, so a unit that only
  starts an operation every cycle gains nothing.
- **When (agreed 25 Dec 2026: later):** on a larger device (KR260, F2), once programs that
  matter spend their time there.
  The `FPU` parameter, one bit today, would name the unit; programs need no conversion of
  their own, as the instructions are the same.

## The WPU as the main CPU of a microcontroller (15 Dec 2026)

**Question:** instead of a WPU beside a CPU, what about the WPU as the
microcontroller's only processor?

**Why it could work:**
- Speed close to native: per cycle, the WPU running Wasm is level with Ibex `small`
  running native C (fib_rec(25): 3.76 M against 3.57 M cycles; crc32: 88 k against
  86 k; Ibex `maxperf` is about 30 % faster on fib_rec). Interpreters on Ibex need
  10–35× more cycles than the WPU ([benchmarks.md](benchmarks.md#the-wpu-against-a-small-risc-v-core-on-the-same-fpga-15-dec-2026)).
- Every task isolated, drivers included: a microkernel without an MMU. Today's
  microcontroller options (Tock OS, Zephyr user mode) isolate with an MPU: few
  regions, reprogrammed on every switch.
- Cheap system calls: a call into another isolated context costs one switch, which
  removes the classic weakness of microkernels.
- Real time: a loaded interrupt handler starts in one cycle (Cortex-M: about 12);
  timing is deterministic; fuel enforces each task's time budget in hardware.
- The device does not verify code: the converter is untrusted (D-008), so images
  can be converted anywhere.

**What it would need:**
1. Interrupts: R2's wait/notify fits; a driver thread waits on an event word and
   the interrupt controller notifies it.
2. Peripherals: each driver's device registers as an uncached memory of its own,
   under that driver's descriptor.
3. A supervisor to set up descriptors and schedule: a privileged Wasm context with
   those operations as imports, or at first a small management core beside the WPU.
4. System calls with no Linux behind them: imports served by other isolated
   modules (a UART driver implements `fd_write`), that is, R3's calls between
   components, in hardware.
5. Smaller memories: Wasm's 64 KiB pages are too coarse for 128 KiB of RAM; the
   custom page sizes proposal (pages down to 1 byte) exists for this.
6. A small configuration: few contexts, small caches, the float unit optional.

**History:** aJile (a Java processor as main CPU) and JOP (time-predictable Java,
academic) argued the same for embedded real time and stayed niche; Java Card runs
on billions of smart cards, interpreted. The difference now would be isolation and
timing for any language, not faster Java.

**What it would change:** R2 (wait/notify as interrupt delivery) and R3 (calls
between modules as system calls) before a small configuration; many cores (R4) and
the clock (R5) matter less. A possible test after R2: the WPU boots alone on the
FPGA, UART and GPIO drivers isolated in Wasm, interrupts by notify, no ARM involved.

## Confidential computing (15 Dec 2026)

**Question:** could the WPU become a confidential-computing architecture (protecting
a program from the machine's owner, like SGX, SEV-SNP, TDX, CCA)?

**Conclusion:** set aside; the WPU's advantages there are real but
small against existing TEEs, which come with the ecosystem.

**What the analysis found:**
- Requirements: privileged software cannot read or change the program; memory
  outside the chip encrypted (ideally with integrity); remote attestation from a
  hardware root of trust; I/O protected by the program itself.
- In the WPU's favour: a small, formally proven trusted core; no speculation; nothing
  shared with the host CPU (caches, predictors, TLBs); no host-controlled page tables
  (no controlled-channel attacks); a clean measurement (bitstream + module);
  determinism.
- What would change: the host becomes untrusted (a security monitor owns descriptors
  and keys, the host port is locked for confidential contexts, system calls through
  bounce buffers, slower); an AES engine between cache and DDR, integrity costly;
  secure boot, authenticated bitstream, eFUSE keys and the PUF for attestation
  (programming eFUSEs is irreversible: a second board); parked contexts encrypted
  with replay protection; debug off. On cloud FPGAs the provider controls the shell
  (see ShEF, ASPLOS 2022).
- Stages considered: C0 threat model; C1 monitor and host lockdown; C2 attestation;
  C3 DDR encryption, then integrity; C4 encrypted parking, checkpoints and migration.

## Hardware isolation against an MMU (14 Dec 2026)

**Question:** is hardware isolation useful when Wasmtime in a process on a computer
with an MMU is already isolated?

Written up in [r1.md §6.1](r1.md#61-is-hardware-isolation-worth-it-positioning). In
short: "isolation in hardware" alone is not the case; one process per tenant is
strong. What differs: no compiler in the trusted path (runtimes that share a
process depend on their JIT being correct, e.g. CVE-2023-26489), one-cycle contexts,
no speculation, determinism, no CPU used for computing. It led to a new open
question: R2 threads can build a fine-grained timer, so timing side channels through
the shared caches matter ([r2.md §6](r2.md)).

## Clock on bigger FPGAs and on an ASIC (14 Dec 2026)

Estimates, nothing built. Today's design closes 100 MHz on the Ultra96 with 0.625 ns
to spare; the limit is stack read → ALU → stack write, 16–20 logic levels.

| Target | Today's design | After R5's deeper pipeline |
|---|---|---|
| Ultra96 (now) | 100 MHz | 250–300 MHz |
| AWS F2, Alveo U55C/U280/U250 (16 nm UltraScale+) | ~110–130 MHz | ~250–300 MHz (up to ~350) |
| Alveo V80 (7 nm Versal) | ~140–180 MHz | ~350–450 MHz |
| ASIC, 130–180 nm (open-source flows) | ~100–200 MHz | ~250–400 MHz |
| ASIC, 28 nm | ~400–600 MHz | ~1 GHz |
| ASIC, 7/5 nm | ~1–1.5 GHz | ~2–3 GHz |

- On the big FPGAs, more cores (R4) matter more than the clock: tens of cores fit.
  Memory (DDR, HBM) is slower to reach, so the cache matters more.
- On an ASIC at about 1.2 GHz one core would match Wasmtime on the A53 (still behind
  a JIT on a modern x86 or Apple core), with isolation in hardware. DDR costs ~20×
  more cycles at 2 GHz, so caches, switching context on a miss, and a faster divider
  become necessary. Roughly 1 mm² or less per core at 7 nm, mostly memory.
- The F2, U55C and V80 parts are not in our Vivado install and probably need a paid
  licence (D-004); AWS's F2 build environment includes one.

## Have we beaten WAMR? (14 Dec 2026)

The classic interpreter, yes; the fast one, no. At 100 MHz the WPU is 1.2–1.4×
faster than WAMR classic on the A53 at 1.2 GHz, and 1.2–2.3× slower than WAMR fast
and Wasm3 ([benchmarks.md](benchmarks.md)). Per clock cycle it does 5–17× more Wasm
work than either interpreter.

## WASIX and WALI in R3, selectable per program? (22 Dec 2026)

Should R3 add WASIX and WALI, and let each program pick its interface?
It could: a program's imports name the interface it targets, so the daemon could
pick the host layer from them, with a policy of allowed interfaces and the
capability bitmap per function as now; WASIX would be a shim over the preview 1 host
layer now that R2 has threads (fork the hard part, which the save engine and a
copied memory buffer would help), WALI only behind a per-syscall allowlist, off by
default. **Answer:** WASI first, as it is the more standardized; R3 stays
the component model with WASI 0.2/0.3, and D-056 stands (WASIX and WALI not
planned).

## Reading a program's memory (24 Dec 2026)

**Built** (D-104, `r4.md` §6), another way than below: a buffer of the kernel's CMA heap has
a cached mapping of its own and an uncached one through zocl. 33 times faster.

Measured with compositions (`r3.md` §5): the manager reads a program's memory at 28 ns
a byte (about 35 MB/s) and writes it at 0.9 ns. The buffer is mapped uncached, and the
A53 waits for DDR on every load. It limits a program's output and every list passed
between programs. Ways out, not tried yet:

- **A second, cached and read-only mapping** of the buffer, with each line cleaned and
  invalidated (`dc civac`, allowed in user mode) before it is read. Writes stay on the
  uncached mapping: a cached write would put back a whole line and undo what another
  thread of the program just stored beside it. No hardware change; needs the kernel's
  buffer mapped twice with different attributes, which has to be checked with care.
- **The WPU's DDR port on a coherent port** (HPC with snooping): the A53 then caches the
  memory and the hardware keeps it right, in both directions. Costs latency on each
  WPU miss, to be measured; a new bitstream.
- **A copy engine beside the core**, for calls between programs only (R4).

## A board with DDR on the PL, or for a radio too (24 Dec 2026)

**Question:** the KR260's memory is on the ARM side, as the Ultra96's. Which board has
DDR wired to the FPGA, and could the same board carry a radio front end?

| Board | Memory on the PL | FMC | Price (Dec 2026, distributors) |
|---|---|---|---|
| KR260 | none | none | $405–480 |
| ZCU104 (ZU7EV) | an empty SODIMM socket (4 GB 1Rx8 recommended: Micron MTA8ATF51264HZ-2G6B1) | one LPC, 1 transceiver | $1,790–2,030 |
| ZCU106 (ZU7EV) | 2 GB, 64-bit, soldered | two HPC, 8 and 1 transceivers | $3,450–3,750 |

- **For the WPU:** memory of its own (no Linux traffic beside it, so no contention or
  timing seen through it), and bandwidth for several cores. The cost: the ARM reaches
  the programs' memory through the FPGA, so a copy engine is needed. One core at
  100 MHz moves 1.6 GB/s at most, under a tenth of either board's memory.
- **For a radio:** AD9361/AD9364 cards (FMCOMMS3, FMCOMMS4; 70 MHz to 6 GHz) use LVDS
  pins, which an LPC has. Analog Devices does not list the ZCU104 or ZCU106 as
  carriers: its design would have to be ported.
- R6 (AWS F2) also has its memory on the PL, by the hour. D-004 (KR260) stands until
  changed.

## Compositions that wait for long keep a place on the core (24 Dec 2026)

**Observation:** a program is one of the 8 alive for as long as it runs, also while it
waits in a host call and is swapped out. A composition takes a place for each of its
programs. Many that wait for long (servers, say) keep others out, though the core is idle.

- **Give the place up while waiting:** what is swapped out is in DDR already. The slot
  would go to another program, and the first would wait for one when its event comes.
  With slots of fixed length, who gets a freed one must not tell others anything: the
  same rule as at a program's start.
- **More slots than contexts:** more programs alive, each with a smaller share of time.
- It matters for R4 as well, where a program could wait for a place on any core.

## Several components in one context (24 Dec 2026)

**Question:** do the components of one program need isolation from each other?
Yes: the component model gives a component no way to share its memory, each program is
compiled for a memory that is its own, and a component may hold somebody else's library.
But it does not have to be a context each. Wasmtime keeps components apart inside one
process, with a memory for each and checks in the compiled code.

- **The WPU's way to do the same:** the converter merges the programs into one image with
  several memories (multi-memory), and a call between them is an ordinary call plus the
  copy. A composition would then take one of the 8 places in place of one per program.
- **What it costs:** a second memory region in each context (hardware), and trust: the
  converter, which is untrusted today (D-008), would keep the programs apart, unless the
  core checks which code may use which memory.
- For components that trust each other only. D-098 (a context each) stands, and R4's call
  instruction makes the switch cheap without giving anything up.
- Timing between the programs of one composition is not hidden: they share a slot.

## A clock that the core reads itself (26 Dec 2026)

**Observation:** a program reads the time with a host call, so the ARM's wake-up is in what it measures, and
that wake-up tells a little about what other programs do ([r4.md](r4.md) §8, "What is left on one core").

- **In the core:** the import `clock_gettime` answered from a counter in the core, as an instruction or a gate, needs no
  ARM. It would also make reading the time some 100 times cheaper than the 14 µs of today.
- **What to look at first:** a finer clock helps a spy with everything else it times. In its own slot a
  program could count instructions anyway, so slots must hide what they hide against such a clock too.
- Replay needs each value in the log, as with a host call.
- To be decided with the next RTL change that touches host calls.
