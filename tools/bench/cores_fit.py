#!/usr/bin/env python3
"""How large is a core, and do two fit? (docs/r4.md §1; Vivado, out of context)

  tools/bench/cores_fit.py [--dry] [NAME ...]

One core is synthesized; two (`k26-4`, `zu3-2`) are placed and routed at 100 MHz, without
the interconnect around them. 13 to 55 minutes each, one at a time. Results go to
build/cores/NAME. --dry only writes the scripts."""
import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "riscv"))
import area  # noqa: E402

OUT = ROOT / "build" / "cores"
K26 = "xck26-sfvc784-2LV-c"
BOARD = dict(NCTX=8, CODE_AW=23, STACK_AW=15, CSTACK_AW=12, GLOBALS_AW=10, TABLE_AW=12, MEM_AW=28)  # wpu_top.v
FOUR = BOARD | dict(NCTX=4, STACK_AW=14, CSTACK_AW=11, GLOBALS_AW=9, TABLE_AW=11)    # as much for each context
TWO = FOUR | dict(NCTX=2, STACK_AW=13, CSTACK_AW=10, NKW=4, NBP=1, NWP=1)
SMALL = dict(CACHE_AW=9, IC_AW=9)                                                       # 32 KiB caches
# name: (part, cores, parameters)
RUNS = {
    "eight": (area.PART, 1, BOARD),
    "four": (area.PART, 1, FOUR),
    "four-cache": (area.PART, 1, FOUR | SMALL),
    "four-lean": (area.PART, 1, FOUR | SMALL | dict(NKW=4, NBP=1, NWP=1)),
    "two": (area.PART, 1, TWO),
    # without the float unit (D-107)
    "eight-nofpu": (area.PART, 1, BOARD | dict(FPU=0)),
    "two-lean": (area.PART, 1, TWO | SMALL),
    "two-lean-nofpu": (area.PART, 1, TWO | SMALL | dict(FPU=0)),
    "k26-4": (K26, 2, FOUR | SMALL),
    "zu3-2": (area.PART, 2, TWO | SMALL),
}


def wrapper(n: int, params: dict) -> str:
    """n cores side by side, each with ports of its own."""
    src = (ROOT / "rtl" / "core" / "wpu_core.sv").read_text()
    ports = re.findall(r"^    (input  wire|output logic)\s+(\[[^\]]+\])?\s*(\w+),?\s*(?://.*)?$",
                       src[:src.index("\n);")], re.M)
    ports = [(d, w.replace("NCTX", str(params["NCTX"])), p) for d, w, p in ports if p not in ("clk", "rst_n")]
    return ("module cores (\n    input wire clk, input wire rst_n,\n"
            + ",\n".join(f"    {d} [{n - 1}:0]{w} {p}" for d, w, p in ports) + "\n);\n"
            f"    for (genvar i = 0; i < {n}; i++) begin : g_core\n"
            f"        (* DONT_TOUCH = \"yes\" *) wpu_core #({', '.join(f'.{k}({v})' for k, v in params.items())}) u (\n"
            f"            .clk, .rst_n, {', '.join(f'.{p}({p}[i])' for _, _, p in ports)});\n    end\nendmodule\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("names", nargs="*", default=list(RUNS))
    args = ap.parse_args()
    core = list(area.WPU_SRC)
    for name in args.names:
        area.PART, n, params = RUNS[name]
        d, t = OUT / name, time.time()
        d.mkdir(parents=True, exist_ok=True)
        area.OUT, area.WPU_SRC = OUT, core
        area.DESIGNS[name] = ("wpu_core", "clk", params, {})
        if n > 1:
            (d / "cores.sv").write_text(wrapper(n, params))
            area.WPU_SRC = core + [d / "cores.sv"]
            area.DESIGNS[name] = ("wpu_core", "clk", {}, {})
        tcl = area.tcl(name, 10.0)
        if n > 1:
            tcl = tcl.replace("-top wpu_core", "-top cores")
        else:                                     # (synthesis only)
            tcl = "\n".join(x for x in tcl.split("\n")
                            if x not in ("place_design", "phys_opt_design", "route_design")
                            and not x.startswith("report_power"))
        (d / "run.tcl").write_text(tcl)
        if args.dry:
            continue
        r = subprocess.run(["bash", "-c", f"source {area.VIVADO / 'settings64.sh'} && vivado -mode batch "
                            "-nojournal -log vivado.log -source run.tcl"], cwd=d, capture_output=True, text=True)
        m = re.search(r"AREA-RESULT wns=(-?[\d.]+)", r.stdout)
        if r.returncode or not m:
            sys.exit(f"{name}: Vivado failed (see {d / 'vivado.log'})")
        rpt = (d / "utilization.rpt").read_text()
        use = {k: re.search(rf"^\| {k}\*?\s*\|\s*([\d.]+)", rpt, re.M)[1]
               for k in ("CLB LUTs", "CLB Registers", "Block RAM Tile", "DSPs")}
        print(name, use, f"slack {m[1]} ns, {time.time() - t:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
