#!/usr/bin/env python3
"""Tables for docs/benchmarks.md (the RISC-V comparison) from the comparison's results:
build/riscv/results.json (compare.py: Ibex cycles), build/riscv/area.json (area.py:
area and maximum clock) and build/ultra96v2/wpu/bench-results.json (`make
board-bench`: the WPU's cycles on the board).

    tools/riscv/report.py            prints Markdown
"""
from __future__ import annotations

import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "build" / "riscv" / "results.json"
AREA = ROOT / "build" / "riscv" / "area.json"
BOARD = ROOT / "build" / "ultra96v2" / "wpu" / "bench-results.json"

RUNTIMES = [("native", "native C"), ("wamr_classic", "WAMR classic"), ("wamr_fast", "WAMR fast"),
            ("wasm3", "Wasm3")]
INTERP = ("wamr_classic", "wamr_fast", "wasm3")


def geomean(xs):
    xs = [x for x in xs if x > 0]
    return math.exp(sum(map(math.log, xs)) / len(xs)) if xs else float("nan")


def fmt(n: float) -> str:
    if n >= 1e6:
        return f"{n / 1e6:.2f} M"
    if n >= 1e3:
        return f"{n / 1e3:.1f} k"
    return f"{n:.0f}"


def main() -> None:
    res = json.loads(RES.read_text())
    board = json.loads(BOARD.read_text())
    area = json.loads(AREA.read_text()) if AREA.exists() else {}
    wpu = {r["bench"]: r["results"]["wpu"] for r in board["rows"]}
    a53 = {r["bench"]: r["results"] for r in board["rows"]}
    rows = res["rows"]
    benches = [b for b in rows if b in wpu]
    cfgs = [c for c in ("small", "maxperf") if any(c in rows[b] for b in benches)]

    def cyc(b, cfg, rt):
        return rows[b][cfg][rt]["cycles"][-1]

    def wcyc(b):
        return wpu[b]["compute_us"] * board["mhz"]

    # ---- cycles
    print("**Cycles for the timed call** (Ibex `small`; in brackets, how many times the WPU's "
          "cycles)\n")
    print("| Benchmark | Wasm instructions | WPU | " + " | ".join(n for _, n in RUNTIMES) + " |")
    print("|---|---|---|" + "---|" * len(RUNTIMES))
    for b in benches:
        w = wcyc(b)
        # native C is built at -O2 only: against the WPU's -O0 runs it means nothing
        cells = [("—" if rt == "native" and b.endswith("-O0") else
                  f"{fmt(cyc(b, 'small', rt))} ({cyc(b, 'small', rt) / w:.2g}×)") for rt, _ in RUNTIMES]
        print(f"| {b} | {fmt(wpu[b]['instructions'])} | {fmt(w)} | " + " | ".join(cells) + " |")
    print()

    # ---- geometric means against the WPU, per configuration
    print("**Cycles against the WPU, geometric mean over the benchmarks** (above 1: the WPU needs "
          "fewer cycles)\n")
    print("| Ibex | " + " | ".join(n for _, n in RUNTIMES) + " |")
    print("|---|" + "---|" * len(RUNTIMES))
    for cfg in cfgs:
        for opt in ("-O2", "-O0"):
            bs = [b for b in benches if b.endswith(opt) and cfg in rows[b]]
            cells = [("—" if rt == "native" and opt == "-O0" else
                      f"{geomean([cyc(b, cfg, rt) / wcyc(b) for b in bs]):.2f}") for rt, _ in RUNTIMES]
            print(f"| `{cfg}`, Wasm {opt} | " + " | ".join(cells) + " |")
    print()

    # ---- A53 for reference: cycles per cycle
    print("**The same interpreters on the A53** (board, 1.2 GHz; A53 cycles against the WPU's, "
          "geometric mean)\n")
    print("| Wasm | WAMR classic | WAMR fast | Wasm3 | native (A53) |")
    print("|---|---|---|---|---|")
    for opt in ("-O2", "-O0"):
        bs = [b for b in benches if b.endswith(opt)]
        cells = []
        for rt in ("wamr_classic", "wamr_fast", "wasm3", "native"):
            if rt == "native" and opt == "-O0":
                cells.append("—")
                continue
            cells.append(f"{geomean([a53[b][rt]['compute_us'] * board['a53_mhz'] / wcyc(b) for b in bs]):.2f}")
        print(f"| {opt} | " + " | ".join(cells) + " |")
    print()

    # ---- memory
    print("**Memory on the RISC-V core** (bytes; heap: what one instance takes after instantiation, "
          "of which 64 KiB linear memory and a 64 KiB Wasm stack as on the board)\n")
    print("| Runtime | firmware code (text) | heap per instance |")
    print("|---|---|---|")
    b0 = next(b for b in benches if b.startswith("sha256") and b.endswith("-O2"))
    for rt, name in RUNTIMES:
        r = rows[b0]["small"][rt]
        heap = "—" if rt == "native" else f"{r['heap_inst']:,}"
        print(f"| {name} | {r['elf']['text']:,} | {heap} |")
    print()

    if not area:
        return
    # ---- area
    print("**Area and maximum clock, each core alone** (Vivado 2025.1, out of context, "
          "xczu3eg-sbva484-1)\n")
    print("| Design | LUTs | registers | block RAM (36 Kb) | DSP | maximum clock | dynamic power (estimate) |")
    print("|---|---|---|---|---|---|---|")
    names = {"wpu8": "WPU core, 8 contexts (as on the board)", "wpu1": "WPU core, 1 context",
             "ibex-small": "Ibex `small`", "ibex-maxperf": "Ibex `maxperf`",
             "ibex-cheriot": "Ibex `maxperf` + CHERIoT"}
    for d, n in names.items():
        if d in area:
            a = area[d]
            print(f"| {n} | {a['luts']:,} | {a['regs']:,} | {a['bram36']:g} | {a['dsp']} | "
                  f"{a['fmax_mhz']:.0f} MHz | {a['dynamic_w']:.3f} W |")
    print()

    # ---- time and per area
    wds = [(d, n) for d, n in (("wpu8", "8 contexts"), ("wpu1", "1 context")) if d in area]
    ibexes = [(c, f"Ibex `{c}`") for c in cfgs if f"ibex-{c}" in area]

    def ratio(cfg, rt, opt, w, ia, per_lut):
        """Geometric mean over the benchmarks of (Ibex time / WPU time), times
        (Ibex LUTs / WPU LUTs) if per_lut: above 1, the WPU does more."""
        if rt == "native" and opt != "-O2":
            return None  # native C has no -O0 counterpart of the WPU's runs
        bs = [b for b in benches if b.endswith(opt) and cfg in rows[b]]
        wa = area[w]
        speed = geomean([(cyc(b, cfg, rt) / ia["fmax_mhz"]) / (wcyc(b) / wa["fmax_mhz"])
                         for b in bs])
        return speed * ia["luts"] / wa["luts"] if per_lut else speed

    def cell(x):
        return "—" if x is None else f"{x:.2f}"

    w0, w0n = wds[0]
    print(f"**Time per call, each core at its own maximum clock** (geometric mean over the "
          f"benchmarks; how many times longer than the WPU core with {w0n}, "
          f"{area[w0]['fmax_mhz']:.0f} MHz)\n")
    print("| RISC-V core | Wasm | " + " | ".join(n for _, n in RUNTIMES) + " |")
    print("|---|---|" + "---|" * len(RUNTIMES))
    for cfg, cn in ibexes:
        ia = area[f"ibex-{cfg}"]
        for opt in ("-O2", "-O0"):
            print(f"| {cn} ({ia['fmax_mhz']:.0f} MHz) | {opt} | " +
                  " | ".join(cell(ratio(cfg, rt, opt, w0, ia, False)) for rt, _ in RUNTIMES) + " |")
    print()

    print("**Work per second per LUT: the WPU core against a RISC-V core** (geometric mean over "
          "the benchmarks; each core at its own maximum clock; above 1: the WPU does more per "
          "LUT)\n")
    print("| WPU core | RISC-V core | Wasm | " + " | ".join(n for _, n in RUNTIMES) + " |")
    print("|---|---|---|" + "---|" * len(RUNTIMES))
    cher = area.get("ibex-cheriot")
    for w, wn in wds:
        for cfg, cn in ibexes:
            ia = area[f"ibex-{cfg}"]
            for opt in ("-O2", "-O0"):
                print(f"| {wn} | {cn} | {opt} | " +
                      " | ".join(cell(ratio(cfg, rt, opt, w, ia, True)) for rt, _ in RUNTIMES) + " |")
        if cher and "maxperf" in cfgs:
            # CHERIoT's own cycles need its toolchain: estimated with `maxperf`'s
            # rv32imc cycles, at the CHERIoT core's area and clock.
            print(f"| {wn} | Ibex CHERIoT (estimate) | -O2 | "
                  f"{cell(ratio('maxperf', 'native', '-O2', w, cher, True))} | — | — | — |")
    print()

if __name__ == "__main__":
    main()
