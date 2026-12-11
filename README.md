# WPU: WebAssembly Processing Unit (prototype)

Research prototype of a processor that **executes WebAssembly natively in FPGA
fabric** and **isolates mutually untrusted Wasm modules in hardware**: per-context
protected descriptors, bounds-checked linear memory, fuel/preemption, and
host calls checked against an allowed-imports list.

The development platform is the **Avnet Ultra96-v2** (Zynq UltraScale+ ZU3EG). The A53
cores run Linux/PYNQ as the trusted host and loader. The WPU cores live in the PL.

> Naming note: "WPU" is also used by Kim et al., ASP-DAC 2026, for a single-tenant
> pipelined Wasm core. See `docs/research/prior-art.md`.

## Repository layout

| Path | Contents |
|---|---|
| `docs/prototype-plan.md` | **The prototype plan**: demo, architecture, isolation mechanisms, portability, milestones M0–M6 |
| `docs/decisions.md` | **Decision log**: every agreed decision (D-xxx) with its reasoning, plus open items |
| `docs/isa.md` | **Instruction set** (D-013): encodings, opcode map, frames/branches/calls semantics, compact-form measurements, generated opcode and trap tables |
| `docs/converter.md` | Converter/predecoder spec: pipeline, branch resolution, image format, full/compact encoding, trust model, fusion, feature profile |
| `docs/debugging.md` | Debugging design: halt/step/breakpoints/watchpoints, source-level via GDB remote, debug security, record/replay and reverse stepping, lockstep verification |
| `docs/toolchain.md` | Host toolchain: versions, sources, rebuild instructions |
| `docs/research/prior-art.md` | Survey of native Wasm hardware and hardware-assisted Wasm isolation, with takeaways |
| `docs/hardware/ultra96-v2.md` | Board bring-up notes: connections, JTAG, UART, PYNQ, how to load bitstreams |
| `Makefile` | `make test-rtl`, `make hello` (Vivado batch build), `make hello-board` (load and check on the board) |
| `sw/wpu/` | Python package: `isa.py` (single source of truth for the ISA), `convert.py` (Wasm → WPU image), `image.py` (image format), `model.py` (reference model). CLI: `python -m wpu convert|disasm|run` |
| `rtl/shell/axi/` | Board-independent AXI shell RTL (M0: `axil_hello.sv`) |
| `boards/ultra96v2/` | Ultra96-v2 wrappers and Vivado build scripts |
| `tests/` | `tests/rtl`: cocotb tests. `tests/sw`: converter + model vs Wasmtime, spec tests, fuzzing. `tests/programs`: demo C programs. `tests/common`: AXI-Lite master, differential harness, spec runner, fuzzer, Wasm scanner |
| `tools/spec/` | `fetch.sh`: official spec test suite (pinned in `COMMIT`) → `build/spec` |
| `tools/gen_isa_tables.py` | regenerates the tables in `docs/isa.md` from `isa.py` |
| `tools/board/` | `uart.py` (run commands on the board console), `jtag_scan.sh` (list the JTAG chain), `hello_pl.py` (M0 on-board check) |

## Status

- [x] Prior-art survey
- [x] Board reachable over JTAG and UART (PYNQ 3.0.1)
- [x] USB-gadget Ethernet + SSH to the board (`ssh xilinx@192.168.3.1`)
- [x] Prototype plan (`docs/prototype-plan.md`)
- [x] M0: toolchain + "hello PL": AXI-Lite register block, cocotb/Verilator tests, scripted
      Vivado build, loaded through a PYNQ Overlay and checked on the board (`make hello-board`)
- [x] M1: ISA defined (`docs/isa.md`); converter, image format and reference model in Python;
      agrees with Wasmtime on every operator, the demo C programs, 3,751 official spec
      assertions (0 failures) and thousands of random modules (`make test-sw`, `make fuzz`)
- [ ] Single-context integer core RTL + cocotb/Verilator tests + spec-test subset
- [ ] Protected memory descriptors, fuel, traps, host-call mailbox
- [ ] Multiple hardware contexts (barrel scheduling), isolation tests
- [ ] Benchmarks vs Wasm3 / WAMR / Wasmtime on the Ultra96's own A53 cores

## Toolchain

Vivado/Vitis 2025.1 (`source ~/Xilinx/2025.1/Vivado/settings64.sh`), board part
`avnet-tria:ultra96v2:part0:1.3`. Plus Verilator, Yosys/SymbiYosys with solvers,
clang/wasm-ld, wabt and wasm-tools, all at their latest releases. Details and
versions are in `docs/toolchain.md`. Python: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
