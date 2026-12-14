#!/usr/bin/env python3
"""Area and maximum clock of the WPU core and of Ibex, each alone, on the Ultra96's
part (docs/benchmarks.md (the RISC-V comparison)).

    tools/riscv/area.py [--designs wpu8,wpu1,ibex-small,ibex-maxperf,ibex-cheriot]
                        [--period NS]

Vivado (non-project, out of context): synthesis, placement, routing, against one
clock of --period ns (tighter than any design meets, so the tool works for speed);
the maximum clock is 1 / (period - worst slack). One design at a time, one job.
Ibex comes from the sources FuseSoC gathered for compare.py's simulation (the same
RTL the cycle counts come from), with its FPGA register file, in Ibex's own
configurations (ibex_configs.yaml); `cheriot` is maxperf with the CHERIoT base ISA
switchable at run time.

Writes build/riscv/area.json and the reports under build/riscv/area/<design>/.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "tools" / "riscv"
OUT = ROOT / "build" / "riscv" / "area"
PART = "xczu3eg-sbva484-1-i"
VIVADO = Path(os.environ.get("VIVADO_DIR", Path.home() / "Xilinx" / "2025.1" / "Vivado"))
IBEX_SIM = ROOT / "build" / "riscv" / "ibex-small" / "lowrisc_ibex_ibex_simple_system_0" / "sim-verilator"

WPU_SRC = [ROOT / "rtl" / "core" / f for f in
           ("wpu_isa_pkg.sv", "wpu_ram2.sv", "wpu_mcache.sv", "wpu_icache.sv", "wpu_fpu.sv", "wpu_core.sv")]
# the board's core (rtl/shell/axi/axil_wpu.sv), and one context with the core's own defaults
WPU_BOARD = dict(NCTX=8, CODE_AW=16, STACK_AW=14, CSTACK_AW=10, GLOBALS_AW=10, TABLE_AW=12, MEM_AW=26)
WPU_ONE = dict(NCTX=1)

IBEX_COMMON = dict(IBEX_BASE_ISA="ibex_pkg::BaseIsaRV32I", IBEX_RV32B="ibex_pkg::RV32BNone",
                   IBEX_REGFILE="ibex_pkg::RegFileFPGA", IBEX_PMP="1'b0", IBEX_PMP_REGIONS="4")
IBEX_CFG = {
    "small": dict(IBEX_RV32M="ibex_pkg::RV32MFast", IBEX_RV32ZC="ibex_pkg::RV32Zca",
                  IBEX_BTALU="1'b0", IBEX_WB="1'b0"),
    "maxperf": dict(IBEX_RV32M="ibex_pkg::RV32MSingleCycle", IBEX_RV32ZC="ibex_pkg::RV32ZcaZcbZcmp",
                    IBEX_BTALU="1'b1", IBEX_WB="1'b1"),
}
IBEX_CFG["cheriot"] = dict(IBEX_CFG["maxperf"], IBEX_BASE_ISA="ibex_pkg::BaseIsaRV32IorCHERIoT")

DESIGNS = {
    "wpu8": ("wpu_core", "clk", WPU_BOARD, {}),
    "wpu1": ("wpu_core", "clk", WPU_ONE, {}),
    "ibex-small": ("ibex_ooc", "clk_i", {}, dict(IBEX_COMMON, **IBEX_CFG["small"])),
    "ibex-maxperf": ("ibex_ooc", "clk_i", {}, dict(IBEX_COMMON, **IBEX_CFG["maxperf"])),
    "ibex-cheriot": ("ibex_ooc", "clk_i", {}, dict(IBEX_COMMON, **IBEX_CFG["cheriot"])),
}

SKIP = re.compile(r"ibex_simple_system|ibex_top_tracing|ibex_tracer|sim_shared|prim_clock_gating|"
                  r"prim_cdc_rand_delay|_dv_|memutil|simutil|pcounts")


def ibex_files() -> tuple[list[Path], list[Path]]:
    if not (IBEX_SIM / "lowrisc_ibex_ibex_simple_system_0.vc").exists():
        sys.path.insert(0, str(HERE))
        import compare
        compare.build_sim("small")
    vc = (IBEX_SIM / "lowrisc_ibex_ibex_simple_system_0.vc").read_text().split("\n")
    srcs = [IBEX_SIM / l for l in vc if l.endswith(".sv") and not SKIP.search(l)]
    incs = [IBEX_SIM / l[len("+incdir+"):] for l in vc if l.startswith("+incdir+")]
    return srcs + [HERE / "fpga" / "prim_clock_gating.sv", HERE / "fpga" / "ibex_ooc.sv"], incs


def tcl(design: str, period: float) -> str:
    top, clk, generics, defines = DESIGNS[design]
    if top == "wpu_core":
        srcs, incs = WPU_SRC, []
    else:
        srcs, incs = ibex_files()
    d = OUT / design
    lines = [
        f"create_project -in_memory -part {PART}",
        "set_param general.maxThreads 1",
        f"read_verilog -sv {{{' '.join(map(str, srcs))}}}",
        f"set fh [open {d / 'clock.xdc'} w]",
        f'puts $fh "create_clock -name clk -period {period} \\[get_ports {clk}\\]"',
        "close $fh",
        f"read_xdc -mode out_of_context {d / 'clock.xdc'}",
        "synth_design -top {} -part {} -mode out_of_context {} {} {}".format(
            top, PART,
            f"-include_dirs {{{' '.join(map(str, incs))}}}" if incs else "",
            f"-verilog_define {{{' '.join(f'{k}={v}' for k, v in defines.items())}}}" if defines else "",
            f"-generic {{{' '.join(f'{k}={v}' for k, v in generics.items())}}}" if generics else ""),
        "opt_design", "place_design", "phys_opt_design", "route_design",
        f"report_utilization -file {d / 'utilization.rpt'}",
        f"report_utilization -hierarchical -hierarchical_depth 3 -file {d / 'utilization_hier.rpt'}",
        f"report_timing_summary -max_paths 5 -file {d / 'timing.rpt'}",
        f"report_power -file {d / 'power.rpt'}",
        "set wns [get_property SLACK [get_timing_paths -max_paths 1 -nworst 1 -setup]]",
        'puts "AREA-RESULT wns=$wns"',
    ]
    return "\n".join(lines) + "\n"


def util(rpt: str) -> dict:
    def num(label: str) -> float:
        m = re.search(r"^\|\s*" + re.escape(label) + r"\s*\|\s*([\d.]+)", rpt, re.M)
        return float(m.group(1)) if m else 0.0
    return {"luts": int(num("CLB LUTs")), "lutram": int(num("LUT as Memory")),
            "regs": int(num("CLB Registers")), "bram36": num("Block RAM Tile"),
            "dsp": int(num("DSPs")), "carry8": int(num("CARRY8"))}


def power(rpt: str) -> dict:
    def num(label: str) -> float:
        m = re.search(r"^\|\s*" + re.escape(label) + r"\s*\|\s*([\d.<]+)", rpt, re.M)
        return float(m.group(1).lstrip("<")) if m else 0.0
    return {"dynamic_w": num("Dynamic (W)"), "static_w": num("Device Static (W)")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--designs", default=",".join(DESIGNS))
    ap.add_argument("--period", type=float, default=4.0)
    ap.add_argument("--json", default=str(OUT.parent / "area.json"))
    args = ap.parse_args()
    path = Path(args.json)
    results = json.loads(path.read_text()) if path.exists() else {}
    for design in args.designs.split(","):
        d = OUT / design
        d.mkdir(parents=True, exist_ok=True)
        (d / "run.tcl").write_text(tcl(design, args.period))
        cmd = (f"source {VIVADO / 'settings64.sh'} && vivado -mode batch -nojournal -log vivado.log "
               f"-source run.tcl")
        r = subprocess.run(["bash", "-c", cmd], cwd=d, capture_output=True, text=True)
        m = re.search(r"AREA-RESULT wns=(-?[\d.]+)", r.stdout)
        if r.returncode or not m:
            print(r.stdout[-3000:], r.stderr[-2000:])
            sys.exit(f"{design}: Vivado failed (see {d / 'vivado.log'})")
        wns = float(m.group(1))
        res = util((d / "utilization.rpt").read_text())
        res.update(power((d / "power.rpt").read_text()))
        res.update(period_ns=args.period, wns_ns=wns, fmax_mhz=round(1000 / (args.period - wns), 1),
                   params=DESIGNS[design][2] or DESIGNS[design][3])
        results[design] = res
        path.write_text(json.dumps(results, indent=1))
        print(f"{design:13} {res['luts']:6} LUTs {res['regs']:6} regs {res['bram36']:5} BRAM36 "
              f"{res['dsp']:3} DSP  fmax {res['fmax_mhz']} MHz  dyn {res['dynamic_w']} W", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
