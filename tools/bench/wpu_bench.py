#!/usr/bin/env python3
"""M5 benchmarks on the board (D-053): the WPU against software runtimes on the A53.

Runs on the Ultra96 (PYNQ venv, as root for the overlay), from the directory that
`make board-bench` fills: wpu.bit/.hwh, wpu/ (the manager), programs/*.wasm, and
bin/ (bench_wamr_classic, bench_wamr_fast, bench_wasm3, bench_native_<prog>, built
on the board from tools/bench).

    python3 wpu_bench.py wpu.bit [--reps N] [--only SUBSTR] [--json out.json]

For each benchmark (a program, setup calls, one timed call) and each runtime:
- compute: the timed call alone (median of the repetitions). For the WPU this is the
  core's own cycle count at the PL clock; "wpu (host)" adds the manager's Python and
  MMIO cost around the call.
- end to end: from the module's bytes to the first result: load (parse, validate,
  compile or convert), instantiate, setup calls, one timed call.
Every runtime must return the same result.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]

# name, program, setup calls, timed call
BENCH = [
    ("fib_rec(25)", "fib", [], "fib_rec:25"),
    ("fib_iter(93)", "fib", [], "fib_iter:93"),
    ("crc32 4 KiB", "crc32", ["init", "fill:1234,4096"], "crc32:4096"),
    ("sha256 4 KiB", "sha256", ["fill:4096"], "sha256:4096"),
    ("sort 2048", "sort", [], "run:9,2048"),
]
OPTS = ("O2", "O0")
SW_RUNTIMES = ("wamr_classic", "wamr_fast", "wasm3")


def parse_call(s: str) -> tuple[str, list[int]]:
    name, _, args = s.partition(":")
    return name, [int(a, 0) for a in args.split(",")] if args else []


def run_bin(cmd: list[str]) -> dict:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()}")
    d = json.loads(r.stdout)
    med = statistics.median(d["call_us"])
    return dict(compute_us=med, e2e_us=d["load_us"] + d["inst_us"] + d["setup_us"] + d["call_us"][0],
                load_us=d["load_us"] + d["inst_us"], result=d["result"])


def run_wasmtime(wasm: bytes, setup: list[str], timed: str, reps: int) -> dict:
    import wasmtime
    t0 = time.perf_counter()
    engine = wasmtime.Engine()
    store = wasmtime.Store(engine)
    module = wasmtime.Module(engine, wasm)
    t1 = time.perf_counter()
    inst = wasmtime.Instance(store, module, [])
    t2 = time.perf_counter()
    ex = inst.exports(store)
    for c in setup:
        n, a = parse_call(c)
        ex[n](store, *a)
    t3 = time.perf_counter()
    n, a = parse_call(timed)
    f = ex[n]
    times, res = [], None
    for _ in range(reps):
        s = time.perf_counter()
        res = f(store, *a)
        times.append(time.perf_counter() - s)
    res = res & 0xFFFF_FFFF_FFFF_FFFF if res is not None and res < 0 else res
    if n != "fib_iter" and res is not None:
        res &= 0xFFFF_FFFF
    return dict(compute_us=statistics.median(times) * 1e6,
                e2e_us=(t3 - t0 + times[0]) * 1e6, load_us=(t2 - t0) * 1e6, result=res)


def run_wpu(wpu, wasm: bytes, setup: list[str], timed: str, reps: int) -> tuple[dict, dict]:
    from wpu.device import Program
    t0 = time.perf_counter()
    p = Program(wpu, wasm)
    t1 = time.perf_counter()
    for c in setup:
        n, a = parse_call(c)
        p.invoke(n, *a)
    t2 = time.perf_counter()
    n, a = parse_call(timed)
    cyc, wall, res, insn = [], [], None, 0
    for _ in range(reps):
        c0, r0 = p.dev.cycles, p.dev.retired
        s = time.perf_counter()
        out = p.invoke(n, *a)
        wall.append(time.perf_counter() - s)
        cyc.append(p.dev.cycles - c0)
        insn = p.dev.retired - r0
        res = out[0] if out else None
    p.close()
    hz = p.dev.clock_hz
    core = dict(compute_us=statistics.median(cyc) / hz * 1e6,
                e2e_us=(t2 - t0 + wall[0]) * 1e6, load_us=(t1 - t0) * 1e6, result=res,
                instructions=insn, cpi=round(statistics.median(cyc) / max(insn, 1), 3))
    host = dict(core, compute_us=statistics.median(wall) * 1e6)
    return core, host


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bit")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--only", default="")
    ap.add_argument("--json", default=str(HERE / "bench-results.json"))
    args = ap.parse_args()

    from pynq import MMIO, Overlay
    from wpu.device import MMIOTransport, Wpu
    ol = Overlay(args.bit)
    ip = ol.ip_dict["wpu_0"]
    wpu = Wpu(MMIOTransport(MMIO(ip["phys_addr"], ip["addr_range"])))
    mhz = wpu.contexts[0].clock_hz / 1e6
    try:
        a53 = int(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").read_text()) / 1e3
    except OSError:
        a53 = 0.0
    print(f"WPU at {mhz:.0f} MHz, BUILD {wpu.info()['BUILD']:#010x}; A53 at {a53:.0f} MHz")

    rows, bad = [], 0
    for opt in OPTS:
        for name, prog, setup, timed in BENCH:
            label = f"{name} -{opt}"
            if args.only and args.only not in label:
                continue
            path = HERE / "programs" / f"{prog}.{opt}.wasm"
            wasm = path.read_bytes()
            r = {}
            r["wpu"], r["wpu (host)"] = run_wpu(wpu, wasm, setup, timed, max(3, args.reps // 2))
            r["wasmtime"] = run_wasmtime(wasm, setup, timed, args.reps)
            for rt in SW_RUNTIMES:
                r[rt] = run_bin([str(HERE / "bin" / f"bench_{rt}"), str(path), str(args.reps),
                                 *setup, timed])
            r["native"] = run_bin([str(HERE / "bin" / f"bench_native_{prog}"), str(args.reps),
                                   *setup, timed])
            want = r["native"]["result"]
            agree = all(v["result"] == want for v in r.values())
            bad += not agree
            rows.append(dict(bench=label, results=r, agree=agree))
            print(f"\n{label}: {r['wpu']['instructions']} WPU instructions, "
                  f"{r['wpu']['cpi']} cycles each; results {'agree' if agree else 'DIFFER'}")
            print(f"  {'runtime':<13}{'compute us':>12}{'vs wpu':>9}{'end-to-end us':>15}")
            base = r["wpu"]["compute_us"]
            for k, v in r.items():
                print(f"  {k:<13}{v['compute_us']:>12.1f}{v['compute_us'] / base:>9.2f}"
                      f"{v['e2e_us']:>15.1f}" + ("" if v["result"] == want else f"  result {v['result']}"))
    Path(args.json).write_text(json.dumps(dict(mhz=mhz, a53_mhz=a53, rows=rows), indent=1))
    print(f"\nwrote {args.json}; {bad} benchmarks with differing results")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
