# Host toolchain

Installed 2026-12-11 on the dev laptop (Ubuntu 24.04 "noble", x86_64, glibc 2.39).
**Policy: latest stable releases.** We use apt only when apt is current; anything
newer goes to `/usr/local`, which comes first in `PATH`.

| Tool | Version | Source | Used for |
|---|---|---|---|
| Vivado / Vitis | 2025.1 | AMD installer, `~/Xilinx/2025.1` | synthesis, implementation, xsim, ILA, board programming |
| Verilator | 5.054 | built from source (git tag `v5.054`) → `/usr/local` | fast cycle-based RTL simulation, lint |
| Yosys | 0.71 | built from source (git tag `v0.71`) → `/usr/local` | quick synthesis estimates, formal front end |
| SymbiYosys (`sby`) | git master | `make install` → `/usr/local` | formal verification flows (M4 isolation proofs) |
| Yices 2 | 2.8.0 | official static release → `/usr/local/bin` | SMT solver (sby default) |
| Bitwuzla | 0.11.1 | official static release → `/usr/local/bin` | SMT solver (bit-vectors; replaces Boolector) |
| Z3 | 5.5.0 | `z3` binary from the official manylinux_2_27 wheel → `/usr/local/bin` | SMT solver (the official zip needs glibc 2.43) |
| clang / lld (`wasm-ld`) | 23.1.8 | apt.llvm.org repo `llvm-toolchain-noble-23`; `/usr/local/bin/{clang,clang++,wasm-ld,ld.lld,llvm-objdump,llvm-ar}` → `*-23` | compile C test programs to wasm32 |
| wabt | 1.0.42 | official release → `/usr/local/bin` | `wat2wasm`, `wasm-objdump`, `wast2json` (spec tests), `spectest-interp` |
| wasm-tools | 1.264.0 | official release → `/usr/local/bin` | validation, printing, feature checks |
| gtkwave | 3.3.116 | apt (already the latest stable) | waveform viewing |

Removed from apt in favour of the newer versions: `verilator`, `yosys`,
`wabt`, `z3`, `boolector`, `clang`/`lld` 18.

## Python (project venv)

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

`requirements.txt` pins cocotb 2.1.0 (needs Verilator ≥ 5.036), wasmtime 51.0.0
(reference Wasm engine, plus `wat2wasm` from Python) and pytest 9.2.0.

## Rebuilding from source

```sh
git clone --depth 1 -b v5.054 https://github.com/verilator/verilator && cd verilator
autoconf && ./configure --prefix=/usr/local && make -j$(nproc) && sudo make install

git clone --depth 1 -b v0.71 --recurse-submodules https://github.com/YosysHQ/yosys && cd yosys
make config-gcc && make -j$(nproc) PREFIX=/usr/local && sudo make install PREFIX=/usr/local

git clone --depth 1 https://github.com/YosysHQ/sby && cd sby && sudo make install PREFIX=/usr/local
```

Build dependencies (apt): `help2man perl make autoconf g++ flex bison ccache
libgoogle-perftools-dev numactl libfl2 libfl-dev zlib1g-dev build-essential
libreadline-dev gawk tcl-dev libffi-dev graphviz xdot pkg-config
libboost-{system,python,filesystem}-dev python3-dev`.
