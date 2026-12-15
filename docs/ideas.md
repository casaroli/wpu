# Ideas and explorations

Questions we explored in conversation, and what we concluded at the time. These are
not decisions ([decisions.md](decisions.md)) and not plans ([roadmap.md](roadmap.md)):
nothing here commits the project to anything. Numbers marked as estimates were not
measured. Newest first.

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
- Not pursued: an exact number needs a build option to leave the unit out.

## The WPU as the main CPU of a microcontroller (15 Dec 2026)

**Question:** instead of a WPU beside a CPU, what about the WPU as the
microcontroller's only processor?

**Why it could work:**
- Speed close to native: per cycle, the WPU running Wasm is level with Ibex `small`
  running native C (fib_rec(25): 3.76 M against 3.57 M cycles; crc32: 88 k against
  86 k; Ibex `maxperf` is about 30 % faster on fib_rec). Interpreters on Ibex need
  10–35× more cycles than the WPU ([benchmarks.md](benchmarks.md)).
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
the shared caches matter ([r2.md §5](r2.md)).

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
