# Prior art: WebAssembly in hardware

*Survey done 2026-12-11. Project status is as seen on that date.*

## TL;DR

- Several projects run WebAssembly bytecode directly in FPGA logic. **None of them
  isolates multiple tenants in hardware.** All run one trusted program at a time.
- The most relevant prior work is **"WPU" by Kim et al. (SeoulTech, ASP-DAC 2026)**.
  It uses the same name as ours and the **same FPGA family as our Ultra96 (Zynq
  UltraScale+)**.
- The most complete in instruction coverage is **wasmetal**: Wasm 3.0, all official
  suites pass in simulation. It has never run on a real board.
- The hardware isolation research (HFI, Cage, CHERI) all targets ordinary CPUs
  running a software Wasm runtime, not a native Wasm core.
- History lesson: Jazelle and picoJava ran Java bytecode directly in hardware and
  lost to JIT compilers. Raw speed is not the argument. **Isolation, density,
  cold-start and determinism are.**

## 1. Native Wasm cores / accelerators

### 1.1 WPU: A Pipelined WebAssembly Processing Unit for Embedded IoT Systems
- Jinyeol Kim, Chaebin Lee, Jongwon Oh, Joungmin Park, Seung Eun Lee. SeoulTech
  Computer Architecture Lab. ASP-DAC 2026 (2026-01-22), session 9A-3.
- Slides: <https://www.aspdac.com/aspdac2026/archive/pdf/9A-3.pdf>.
- **System:** the Wasm processor runs at 200 MHz next to a Cortex-M0 at 100 MHz on
  AHB/APB, with UART, timer, SPI and GPIO. The M0 parses the module sections (type,
  function, code, ...). The Wasm processor fetches, decodes and executes the code
  section in hardware.
- **Pipeline:** 5-stage IF/ID/EX/MEM/WB. It forwards between stages, and the
  forwarding matches on address *and* storage type (stack or local).
- **Storage:** stack register 256 B (2 read ports), local register 256 B, and a
  "branch PC register" of 50 B. The branch PC register is a stack of
  {type, start_pc, end_pc} entries for nested blocks. Instruction memory is 1 KB
  and data memory 4 KB.
- **Control flow:** when a branch target's `end` hasn't been seen yet, the core
  enters a **"skip-walk"** state. It decodes forward without executing until the
  matching `end`. This is simple but slow, and a loader-computed side table would
  avoid it.
- **LEB128:** a hardware decoder that consumes one byte per step.
- **ISA:** 94 instructions covering i32/i64/f32/f64 numeric ops, block, loop, br,
  br_if, local.*, drop and select. **Memory instructions are "not fully
  implemented yet".** There is no call_indirect and no tables.
- **Resources (Zynq US+):** the full WPU is 21,977 LUTs, 2,730 FFs and 8 BRAM. The
  Wasm core alone is **16,652 LUTs, 527 FFs and 2 BRAM**. The low FF count suggests
  the stack and locals live in LUTRAM or registers.
- **Results:** up to 95× faster than Wasmtime on a Raspberry Pi 4, but end to end,
  so mostly from avoiding JIT start-up and parsing. In the *computation-only* chart,
  **Wasm3 on the RPi 4 at 1.5 GHz beats the WPU on most benchmarks**.
- **Future work:** memory instructions, multithreading, higher clock.
- **Isolation:** none described.

### 1.2 Hardware-Based WebAssembly Accelerator for Embedded System (predecessor)
- Kim, Kim, Oh, Lee. *Electronics* 2024, 13(20), 3979.
  <https://www.mdpi.com/2079-9292/13/20/3979>
- A single-cycle FSM design on a Cyclone IV (DE2-115) at 50 MHz, using 6,246 LUTs
  and 1,563 registers. It has 36 instructions, i32/f32 only, and receives bytecode
  from an RPi over SPI.
- The conclusion claims "hardware-based isolation", but **the body never describes
  a mechanism**.

### 1.3 wasmetal (Millillion/wasmetal)
- <https://github.com/Millillion/wasmetal>, MIT license, SystemVerilog plus Python
  tools, 2026 revival, about 194 commits.
- **Claims Wasm Core 3.0. All 259 pinned official spec suites pass in RTL
  simulation**, covering float, SIMD and memory64. GC struct ops are present, but
  nothing reclaims memory. 255 of 259 suites run in the standalone on-device
  configuration in simulation.
- **Sizes (FPGA config):** 8,192 value slots, 2,048 labels, 512 frames and 1M heap
  slots. Memory backends: BRAM, SDRAM, SRAM and AXI4.
- **Status:** the host-backed design closes timing on the ULX3S (ECP5 85F). The
  system-on-chip variant failed with routing congestion. **It has never run on a
  physical board.** A Genesys-2 / ZCU104 port is planned, and there is experimental
  SKY130 work.
- A host front end validates and prepares the image, then uploads it with a
  checksum. The device runs one program at a time, with bounds checks on stores and
  **no multi-tenancy**.
- **Why it matters to us:** probably the best reference for full instruction
  coverage and for running the spec tests against RTL. Read that project's own `docs/RTL.md` before
  designing our datapath.

### 1.4 A WASM-Subset Stack Architecture for Low-cost FPGAs (arXiv 2512.00974)
- <https://arxiv.org/abs/2512.00974>, code at <https://github.com/TimeATronics/wasm_cpu>
  (MIT).
- Verilog-2001, Tang Nano 9K (Gowin GW1NR-9), Yosys/nextpnr flow.
- **Wasm-inspired only:** about 40 ops, with flat JUMP/BR_IF/CALL/RET instead of
  structured control flow, and a custom JS assembler. It does not run real `.wasm`.
- 8-entry data and return stacks, a 12-state FSM, 27 MHz, execute-in-place from SPI
  flash, about 7.3k LUT4s.

### 1.5 wasm-ic (AlbertMarashi/wasm-ic)
- <https://github.com/AlbertMarashi/wasm-ic>, Veryl HDL with Verilator tests. Early
  stage, 7 commits, no license file seen.
- Done: ALU (29 ops), operand stack, decoder (49 opcodes), fetch, **branch table
  filled by an off-chip loader**, structured control flow, linear memory.
- Not done: call stack, locals and frames, function table, top level.

### 1.6 Older / smaller projects
- **wasmachine** (piranna), <https://github.com/piranna/wasmachine>. Verilog,
  sequential 6-step design, can switch off float, memory and 64-bit support. Mostly
  2017 and stalled. Discussed in WebAssembly/design#1050.
- **wasm-fpga-engine** (denisvasilik), <https://github.com/denisvasilik/wasm-fpga-engine>.
  About 42 i32 ops, with **no block, loop, if or br**. Part of a family of
  `wasm-fpga-*` repos.
- **the-web** (DavidVentura), <https://github.com/DavidVentura/the-web>. Verilog with
  a Python simulator. Good *design ideas* for us: a per-program linear memory at
  0x0 mapped to separate physical regions, a per-task function table, and imported
  "platform functions" for I/O and context switching.
- **wasm-metal** (lastmjs). A concept only, dormant.
- **Hardcaml Wasm softcore tutorial**,
  <https://ocamlstreet.gitbook.io/hardcaml-wiki/wasm/building-a-softcore>. An
  unfinished sketch: tagged 64-bit values, 256-entry stack RAM.
- **Roundup:** "Webassembly on exotic architectures (a 2025 roundup)",
  <https://anil.recoil.org/notes/wasm-on-exotic-targets>.

### Comparison

| Project | Real `.wasm`? | Structured CF | Types | Memory ops | Pipeline | Ran on HW | Isolation |
|---|---|---|---|---|---|---|---|
| Kim et al. WPU 2026 | yes (M0 parses) | yes (skip-walk) | i32/i64/f32/f64 | partial | 5-stage | Zynq US+ | no |
| Kim et al. 2024 | yes | ? | i32/f32 | yes | single-cycle | Cyclone IV | claimed, undescribed |
| wasmetal | yes (host prepares) | yes | full 3.0 | yes | stack machine | no (sim + P&R) | bounds checks only |
| wasm_cpu (arXiv) | no (custom asm) | no | i32 | yes | FSM | Tang Nano 9K | no |
| wasm-ic | yes (loader) | yes (branch table) | i32 subset | yes | ? | no | no |
| wasm-fpga-engine | yes | no | i32 | i32 only | ? | ? | no |
| wasmachine | yes | partial | config | config | 6-step seq. | ? | no |

## 2. Hardware-assisted Wasm isolation (on conventional CPUs)

- **HFI, Hardware-assisted Fault Isolation.** Narayan et al., ASPLOS 2023
  (Distinguished Paper), with an IEEE Micro Top Picks 2024 version. An x86 ISA
  extension that adds hardware *regions* for sandboxed code and data, replacing
  SFI bounds checks and mitigating Spectre. **Its region and bounds-register
  semantics are a good template for our per-context memory descriptors.**
  <https://www.cfallin.org/pubs/asplos2023_hfi.pdf>
- **Cage.** Fink et al., CGO 2025, arXiv 2408.11456. Uses Arm MTE for Wasm memory
  safety and sandboxing, plus PAC, with under 5.8% runtime overhead.
  <https://arxiv.org/abs/2408.11456>
- **cWAMR.** WAMR ported to CHERI (Arm Morello). Puts each module in a
  capability-bounded compartment, with sealed allocations and a capability-restricted
  WASI ("cWASI").
  <https://aircconline.com/csit/papers/vol15/csit151407.pdf>
- **MSWasm.** Memory-safe Wasm with unforgeable handles, like CHERI capabilities
  inside Wasm. <https://www.andrew.cmu.edu/user/bparno/papers/mswasm.pdf>
- **Background:** Gobi (arXiv 1912.02285); "Isolation Without Taxation"
  (arXiv 2105.00033); eWASM (EMSOFT'20, SFI on microcontrollers); "Leaps and bounds"
  (IISWC'22, the cost of bounds checking across x86, Arm and RISC-V); "Exploring and
  Exploiting the Resource Isolation Attack Surface of Wasm Containers"
  (arXiv 2509.11242).
- **Many independent sandboxes on accelerators:** VectorVisor (USENIX ATC'23) runs
  *homogeneous* batched Wasm on GPUs, the opposite of our heterogeneous target.

## 3. Software baselines to compare against
- **Interpreters:** Wasm3, WAMR (classic and fast interpreter). WAMR's fast
  interpreter precomputes branch targets, the same trick our loader should use.
- **JIT/AOT:** Wasmtime, Wasmer, WAMR AOT, V8.
- **On the Ultra96 itself:** run Wasm3, WAMR and Wasmtime on the A53 cores
  (PYNQ/aarch64) as the like-for-like baseline. Also consider a MicroBlaze-V
  (RISC-V) soft core running WAMR as an area-matched baseline.

## 4. Takeaways for our design

1. **The differentiator is hardware multi-tenancy.** That means per-context
   protected descriptors (code bounds, memory base and size, table, import
   capabilities, fuel), bounds checks in the load/store unit, budget-based
   preemption, and traps reported to a trusted host. Nobody has shipped this in a
   native Wasm core.
2. **Use a trusted loader with precomputed side tables.** Validation and resolving
   branch targets happen on the host (the A53). The core does no skip-walks, as
   wasm-ic's branch table and WAMR fast-interp show.
3. **Pre-decode is allowed and wise.** Turning LEB128 immediates into fixed-width
   internal micro-ops at load time removes the variable-length decoder from the
   critical path. The GPT proposal reaches the same conclusion.
4. **Stack hazards:** use a top-of-stack register cache plus forwarding, as in Kim
   et al.
5. **Fine-grained multithreading** (barrel-style contexts) hides memory latency and
   makes context switching between tenants nearly free. It fits FPGAs well.
6. **Be honest with benchmarks.** Compare *computation-only* and *end-to-end*
   separately, against Wasm3, WAMR and Wasmtime on the same board's A53.

## 5. Ultra96-v2 resource budget (xczu3eg-sbva484-1-i, from Vivado 2025.1)

| Resource | Count |
|---|---|
| LUTs | 70,560 |
| Flip-flops | 141,120 |
| BRAM36 | 216 (about 7.6 Mb) |
| URAM | 0 |
| DSP48E2 | 360 |
| Board part | `avnet-tria:ultra96v2:part0:1.3` |

Kim et al.'s core is about 16.7k LUTs, so 3–4 cores of that size would fit with
room for interconnect. A leaner integer-only core with a pre-decoded ISA should
allow more.
