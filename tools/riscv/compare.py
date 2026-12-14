#!/usr/bin/env python3
"""The WPU against a microcontroller-class RISC-V core running Wasm interpreters,
on the same benchmarks (docs/benchmarks.md (the RISC-V comparison)).

    tools/riscv/compare.py [--configs small,maxperf] [--only SUBSTR] [--reps N]

Steps, each skipped when its output is newer than its inputs:
1. sims: Ibex's simple_system in Verilator, one per configuration (FuseSoC, with
   Ibex's own configurations from ibex_configs.yaml). RAM: 1 MiB, one-cycle access.
2. libs: WAMR 2.4.6 (classic and fast interpreters) and Wasm3 for rv32imc, bare
   metal (tools/riscv/CMakeLists.txt, wamr_platform/).
3. firmware: one ELF per runtime and benchmark (bench_rv.c): native C (-O2, no
   isolation), WAMR classic, WAMR fast, Wasm3; the same .wasm files as the board
   benchmarks (build/board/programs, `make board-files`).
4. run: every firmware on every configuration, one simulation at a time; the timed
   call's cycles and retired instructions come from Ibex's mcycle and minstret.
   Every runtime must return native's result.

Writes build/riscv/results.json. The WPU's cycles come from the board benchmarks
(build/ultra96v2/wpu/bench-results.json, `make board-bench`).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "tools" / "riscv"
TP = ROOT / "build" / "third_party"
OUT = ROOT / "build" / "riscv"
IBEX = TP / "ibex"
WAMR = TP / "wamr"
WASM3 = TP / "wasm3"
GCC = TP / "riscv-gcc-dl" / "xpack-riscv-none-elf-gcc-15.2.0-1" / "bin" / "riscv-none-elf-gcc"
FUSESOC_VENV = TP / "ibex-venv"
PROGRAMS = ROOT / "build" / "board" / "programs"
WPU_RESULTS = ROOT / "build" / "ultra96v2" / "wpu" / "bench-results.json"

# the same benchmarks as tools/bench/wpu_bench.py: name, program, setup calls, timed call
BENCH = [
    ("fib_rec(25)", "fib", [], "fib_rec:25"),
    ("fib_iter(93)", "fib", [], "fib_iter:93"),
    ("crc32 4 KiB", "crc32", ["init", "fill:1234,4096"], "crc32:4096"),
    ("sha256 4 KiB", "sha256", ["fill:4096"], "sha256:4096"),
    ("sort 2048", "sort", [], "run:9,2048"),
]
OPTS = ("O2", "O0")
RUNTIMES = ("native", "wamr_classic", "wamr_fast", "wasm3")
ARCH = ["-march=rv32imc_zicsr", "-mabi=ilp32"]
WAMR_HEAP = 512 * 1024
WASM_STACK = 64 * 1024      # as on the board (tools/bench/bench_rt.c)
MAX_CYCLES = 4_000_000_000


def run(cmd, **kw):
    r = subprocess.run(cmd, **kw)
    if r.returncode:
        sys.exit(f"failed ({r.returncode}): {' '.join(map(str, cmd))}")
    return r


def newer(out: Path, *ins: Path) -> bool:
    if not out.exists():
        return False
    t = out.stat().st_mtime
    return all(p.stat().st_mtime <= t for p in ins)


def sim_path(cfg: str) -> Path:
    return OUT / f"ibex-{cfg}" / "lowrisc_ibex_ibex_simple_system_0" / "sim-verilator" / "Vibex_simple_system"


def build_sim(cfg: str) -> Path:
    """Ibex simple_system for one configuration. FuseSoC sets it up; the build then
    - drops the instruction tracer (it formats every instruction as a string even
      when its log is off: 2.4x slower) and waveform tracing (its FST writer needs
      lz4); neither changes a cycle count;
    - makes Verilator 5's newer warnings non-fatal and compiles for speed."""
    exe = sim_path(cfg)
    if exe.exists():
        return exe
    env = dict(os.environ, PATH=f"{FUSESOC_VENV / 'bin'}:{os.environ['PATH']}")
    opts = subprocess.run([FUSESOC_VENV / "bin" / "python", "util/ibex_config.py", cfg, "fusesoc_opts"],
                          cwd=IBEX, env=env, capture_output=True, text=True, check=True).stdout.split()
    log = OUT / f"ibex-{cfg}.log"
    with open(log, "w") as f:
        run([FUSESOC_VENV / "bin" / "fusesoc", "--cores-root=.", "run", "--target=sim", "--setup",
             f"--build-root={OUT / f'ibex-{cfg}'}", "lowrisc:ibex:ibex_simple_system", *opts],
            cwd=IBEX, env=env, stdout=f, stderr=subprocess.STDOUT)
    d = exe.parent
    tr = d / "src" / "lowrisc_ibex_ibex_top_tracing_0.1" / "rtl" / "ibex_top_tracing.sv"
    sv = tr.read_text()
    old = "`ifdef RVFI\n  ibex_tracer\n"
    if sv.count(old) != 1:
        sys.exit(f"{tr}: tracer instance not found")
    tr.write_text(sv.replace(old, "`ifdef WPU_IBEX_TRACER\n  ibex_tracer\n"))
    mk = (d / "config.mk").read_text()
    mk = mk.replace(" --trace --trace-fst --trace-structs --trace-params --trace-max-array 1024", "")
    mk = mk.replace(" -DVM_TRACE_FMT_FST", "").replace("-DTOPLEVEL_NAME=ibex_simple_system -g",
                                                       "-DTOPLEVEL_NAME=ibex_simple_system -O2")
    mk = re.sub(r"--unroll-count 72$",
                "--unroll-count 72 -Wno-fatal -O3 --x-assign fast --x-initial fast --noassert",
                mk, flags=re.M)
    mk = re.sub(r"^MAKE_OPTIONS *:=.*$", 'MAKE_OPTIONS := OPT_FAST="-O3 -march=native" OPT_SLOW="-O1"',
                mk, flags=re.M)
    (d / "config.mk").write_text(mk)
    with open(log, "a") as f:
        run(["make", "-j4"], cwd=d, env=env, stdout=f, stderr=subprocess.STDOUT)
    return exe


def build_libs(mode: str) -> Path:
    d = OUT / f"lib-{mode}"
    if not newer(d / "libvmlib.a", HERE / "CMakeLists.txt", HERE / "riscv.cmake", *HERE.glob("wamr_platform/*")):
        run(["cmake", "-S", HERE, "-B", d, f"-DCMAKE_TOOLCHAIN_FILE={HERE / 'riscv.cmake'}",
             f"-DRISCV_GCC={GCC}", f"-DWAMR_ROOT={WAMR}", f"-DWASM3_ROOT={WASM3}",
             f"-DWAMR_FAST={'ON' if mode == 'fast' else 'OFF'}"], stdout=subprocess.DEVNULL)
        run(["make", "-C", d, "-j4", "-s"], stdout=subprocess.DEVNULL)
    return d


def c_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def firmware(rt: str, bname: str, prog: str, opt: str, setup: list[str], timed: str, reps: int) -> Path:
    tag = re.sub(r"[^A-Za-z0-9]+", "_", bname).strip("_")
    name = f"{rt}-{tag}" + ("" if rt == "native" else f"-{opt}")
    d = OUT / "fw"
    d.mkdir(parents=True, exist_ok=True)
    elf = d / f"{name}.elf"
    calls = setup + [timed]
    hdr = [f"static const char *CALLS[] = {{{', '.join(map(c_string, calls))}}};",
           f"#define NCALLS {len(calls)}", f"#define REPS {reps}"]
    inputs = [HERE / "bench_rv.c", HERE / "crt0.S", HERE / "sys.c", HERE / "link.ld"]
    flags = [*ARCH, "-O2", "-ffunction-sections", "-fdata-sections", "-Wall", "-Wno-attributes"]
    libs: list[str | Path] = []
    if rt == "native":
        src = ROOT / "tests" / "programs" / f"{prog}.c"
        inputs.append(src)
        flags += [f"-DRT_NATIVE", f"-DPROG_{prog.upper()}"]
        extra_include = [src]
    else:
        wasm = PROGRAMS / f"{prog}.{opt}.wasm"
        inputs.append(wasm)
        data = wasm.read_bytes()
        hdr.append(f"static uint8_t WASM[{len(data)}] = {{{', '.join(str(b) for b in data)}}};")
        hdr.append(f"#define WASM_STACK {WASM_STACK}")
        extra_include = []
        if rt.startswith("wamr"):
            lib = build_libs(rt.split("_")[1])
            flags += ["-DRT_WAMR", f'-DRT_WAMR_NAME="{rt}"', f"-DWAMR_HEAP={WAMR_HEAP}",
                      f"-I{WAMR / 'core' / 'iwasm' / 'include'}"]
            libs = [lib / "libvmlib.a"]
        else:
            lib = build_libs("classic")
            flags += ["-DRT_WASM3", "-Dd_m3MaxNativeStack=49152", f"-I{WASM3 / 'source'}"]
            libs = [lib / "libwasm3.a"]
        inputs += libs
    h = d / f"{name}.h"
    text = "#include <stdint.h>\n" + "\n".join(hdr) + "\n"
    if not h.exists() or h.read_text() != text:
        h.write_text(text)
    inputs.append(h)
    if newer(elf, *inputs):
        return elf
    includes = ["-include", str(h)] + [a for s in extra_include for a in ("-include", str(s))]
    obj = d / f"{name}.o"
    run([GCC, *flags, *includes, "-c", HERE / "bench_rv.c", "-o", obj])
    run([GCC, *ARCH, "-O2", "-Wall", "-nostartfiles", "-T", HERE / "link.ld", "-Wl,--gc-sections",
         HERE / "crt0.S", HERE / "sys.c", obj, *libs, "-lm", "-o", elf])
    return elf


def simulate(cfg: str, elf: Path) -> dict:
    d = OUT / "run" / cfg / elf.stem
    d.mkdir(parents=True, exist_ok=True)
    log = d / "ibex_simple_system.log"
    if log.exists():
        log.unlink()
    r = subprocess.run([sim_path(cfg), f"--meminit=ram,{elf}", "-c", str(MAX_CYCLES)], cwd=d,
                       capture_output=True, text=True)
    (d / "sim.out").write_text(r.stdout + r.stderr)
    text = log.read_text() if log.exists() else ""
    m = re.search(r"^RESULT (\{.*\})$", text, re.M)
    if not m:
        raise RuntimeError(f"{cfg} {elf.name}: no result\n{text[-2000:]}\n{r.stdout[-2000:]}")
    return json.loads(m.group(1))


def elf_size(elf: Path) -> dict:
    size = GCC.with_name("riscv-none-elf-size")
    out = subprocess.run([size, elf], capture_output=True, text=True, check=True).stdout.split("\n")[1].split()
    return {"text": int(out[0]), "data": int(out[1]), "bss": int(out[2])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--configs", default="small,maxperf")
    ap.add_argument("--runtimes", default=",".join(RUNTIMES))
    ap.add_argument("--only", default="", help="only benchmarks whose name contains this")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--json", default=str(OUT / "results.json"))
    args = ap.parse_args()
    configs = args.configs.split(",")
    runtimes = args.runtimes.split(",")
    OUT.mkdir(parents=True, exist_ok=True)
    for cfg in configs:
        build_sim(cfg)

    path = Path(args.json)
    results = json.loads(path.read_text()) if path.exists() else {"rows": {}}
    results["ibex_commit"] = subprocess.run(["git", "rev-parse", "HEAD"], cwd=IBEX, capture_output=True,
                                            text=True).stdout.strip()
    rows = results["rows"]
    for bname, prog, setup, timed in BENCH:
        if args.only not in bname:
            continue
        for opt in OPTS:
            key = f"{bname} -{opt}"
            row = rows.setdefault(key, {})
            for rt in runtimes:
                elf = firmware(rt, bname, prog, opt, setup, timed, args.reps)
                for cfg in configs:
                    res = simulate(cfg, elf)
                    res["elf"] = elf_size(elf)
                    row.setdefault(cfg, {})[rt] = res
                    print(f"{cfg:8} {key:20} {rt:13} result {res['result']:>22} "
                          f"cycles {res['cycles']} load {res['load_cycles']} heap {res['heap_inst']}",
                          flush=True)
            for cfg in configs:
                got = {rt: r["result"] for rt, r in row.get(cfg, {}).items()}
                if len(set(got.values())) > 1:
                    sys.exit(f"{key} on {cfg}: results differ: {got}")
            path.write_text(json.dumps(results, indent=1))
    if WPU_RESULTS.exists():
        results["wpu_board"] = json.loads(WPU_RESULTS.read_text())
        path.write_text(json.dumps(results, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
