# Host toolchain

Installed 2026-12-11 on the dev laptop (Ubuntu 24.04 "noble", x86_64, glibc 2.39).
**Policy: latest stable releases.** We use apt only when apt is current; anything
newer goes to `/usr/local`, which comes first in `PATH`.

| Tool | Version | Source | Used for |
|---|---|---|---|
| Vivado / Vitis | 2025.1 | AMD installer, `~/Xilinx/2025.1` | synthesis, implementation, xsim, ILA, board programming |
| Verilator | 5.054 | built from source (git tag `v5.054`) → `/usr/local` | fast cycle-based RTL simulation, lint |
| Yosys | 0.71 | built from source (git tag `v0.71`, CMake `release` preset, includes the slang SystemVerilog front end) → `/usr/local` (verified: `yosys -V`; an sby k-induction proof with Yices passes) | quick synthesis estimates, formal front end |
| SymbiYosys (`sby`) | git master | `make install` → `/usr/local` | formal verification flows (M4 isolation proofs) |
| Yices 2 | 2.8.0 | official static release → `/usr/local/bin` | SMT solver (sby default) |
| Bitwuzla | 0.11.1 | official static release → `/usr/local/bin` | SMT solver (bit-vectors; replaces Boolector) |
| Z3 | 5.5.0 | `z3` binary from the official manylinux_2_27 wheel → `/usr/local/bin` | SMT solver (the official zip needs glibc 2.43) |
| clang / lld (`wasm-ld`) | 23.1.8 | apt.llvm.org repo `llvm-toolchain-noble-23`; `/usr/local/bin/{clang,clang++,wasm-ld,ld.lld,llvm-objdump,llvm-ar}` → `*-23` | compile C test programs to wasm32 |
| wabt | 1.0.42 | official release → `/usr/local/bin` | `wat2wasm`, `wasm-objdump`, `wast2json` (spec tests), `spectest-interp` |
| wasm-tools | 1.264.0 | official release → `/usr/local/bin` | validation, printing, feature checks |
| wac | 0.12.1 | `cargo install wac-cli` → `~/.cargo/bin` | joins three or more components for the composition tests |
| gtkwave | 3.3.116 | apt (already the latest stable) | waveform viewing |
| CMake | 4.5.1 | Kitware apt repo (`apt.kitware.com`, noble) | builds Yosys ≥ 0.71 (needs ≥ 3.28) |
| Ninja | 1.11.1 | apt | build backend |

Third-party apt repos added: `apt.llvm.org` (`/etc/apt/sources.list.d/llvm-23.list`)
and `apt.kitware.com` (`/etc/apt/sources.list.d/kitware.list`).

Note: an `apt-get autoremove` during setup also removed three unrelated,
pre-existing orphan packages (`libfwupd2`, `libllvm19`, `libwoff1`). They were
reinstalled and re-marked as auto. **Don't run `autoremove` blindly on this
machine.**

Removed from apt in favour of the newer versions: `verilator`, `yosys`,
`wabt`, `z3`, `boolector`, `clang`/`lld` 18.

## Python (project venv)

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

`requirements.txt` pins cocotb 2.1.0 (needs Verilator ≥ 5.036), wasmtime 51.0.0
(reference Wasm engine, plus `wat2wasm` from Python) and pytest 9.2.0.

## On the board (benchmarks and the demo)

The board has no internet. `make board-bench` and `make board-demo` fetch on the
host and copy over:

- **Wasmtime 51.0.1** (CLI, `aarch64-linux` release tarball, SHA-256 pinned in the
  `Makefile`) for the demo;
- **WAMR 2.4.6** (sources, built on the board: `iwasm` with the fast interpreter
  for the demo, the classic and fast interpreters embedded in `bench_rt.c` for the
  benchmarks);
- Wasm3 for the benchmarks.

## Rebuilding from source

```sh
git clone --depth 1 -b v5.054 https://github.com/verilator/verilator && cd verilator
autoconf && ./configure --prefix=/usr/local && make -j$(nproc) && sudo make install

git clone --depth 1 -b v0.71 --recurse-submodules https://github.com/YosysHQ/yosys && cd yosys
cmake --preset release -DCMAKE_INSTALL_PREFIX=/usr/local
cmake --build build-rel --config Release --parallel $(nproc) && sudo cmake --install build-rel
# (Yosys dropped the old Makefile flow: `make config-gcc` no longer exists.)

git clone --depth 1 https://github.com/YosysHQ/sby && cd sby && sudo make install PREFIX=/usr/local
```

Build dependencies (apt): `help2man perl make autoconf g++ flex bison ccache
libgoogle-perftools-dev numactl libfl2 libfl-dev zlib1g-dev build-essential
libreadline-dev gawk tcl-dev libffi-dev graphviz xdot pkg-config
libboost-{system,python,filesystem}-dev python3-dev`.
