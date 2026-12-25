"""wpu_fpu (the core's float unit, D-064) against wpu.flt, the reference the model
and the manager use: every operation on special values (zeros, infinities, NaNs,
subnormals, limits, ties, integer edges) and on random bit patterns. Results must
match bit for bit, traps included.

`test_fpu_native` compares it with this machine's floats, millions of cases a minute.

    .venv/bin/pytest -q tests/rtl/test_fpu.py        (FPU_N=<random vectors per op>,
                                                      FPU_M=<million rounds of all ops>)
"""

from __future__ import annotations

import os
import random
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "tests")]

import cocotb  # noqa: E402
from cocotb.clock import Clock  # noqa: E402
from cocotb.triggers import ReadOnly, RisingEdge  # noqa: E402

from wpu import flt, isa  # noqa: E402

BUILD = ROOT / "build" / "sim" / "fpu"
N = int(os.environ.get("FPU_N", "3000"))


def _f32(x: float) -> int:
    return struct.unpack("<I", struct.pack("<f", x))[0]


def _f64(x: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", x))[0]


F32_SPECIAL = [0, 1 << 31, 0x7F80_0000, 0xFF80_0000, 0x7FC0_0000, 0xFFC0_0000, 0x7F80_0001,
               0x7FA0_0000, 1, 0x8000_0001, 0x007F_FFFF, 0x807F_FFFF, 0x0080_0000, 0x8080_0000,
               0x7F7F_FFFF, 0xFF7F_FFFF, 0x3F80_0000, 0xBF80_0000, 0x3F00_0000, 0xBF00_0000,
               _f32(1.5), _f32(2.5), _f32(-2.5), _f32(0.49999997), _f32(3.5), _f32(-0.75),
               _f32(2.0**31), _f32(-2.0**31), _f32(2.0**32), _f32(2.0**63), _f32(-2.0**63),
               _f32(2.0**64), _f32(4294967040.0), _f32(2.0**24 + 2), _f32(8388607.5),
               _f32(-1.0e-40), _f32(1.0e30), _f32(3.0e38)]
F64_SPECIAL = [0, 1 << 63, 0x7FF0 << 48, 0xFFF0 << 48, 0x7FF8 << 48, 0xFFF8 << 48,
               (0x7FF0 << 48) | 1, (0x7FF4 << 48), 1, (1 << 63) | 1, (1 << 52) - 1,
               1 << 52, 0x7FEF_FFFF_FFFF_FFFF, 0xFFEF_FFFF_FFFF_FFFF, _f64(1.0), _f64(-1.0),
               _f64(0.5), _f64(-0.5), _f64(1.5), _f64(2.5), _f64(-2.5), _f64(0.49999999999999994),
               _f64(4503599627370495.5), _f64(2.0**31), _f64(-2.0**31), _f64(2.0**31 - 0.5),
               _f64(-2.0**31 - 0.5), _f64(-2.0**31 - 1), _f64(2.0**32), _f64(2.0**32 - 1),
               _f64(2.0**63), _f64(-2.0**63), _f64(2.0**64), _f64(2.0**53 + 2), _f64(1e300),
               _f64(1e-300), _f64(3.0e38), _f64(1.0e-45), _f64(3.4028235677973366e38),
               _f64(1.401298464324817e-45), _f64(7.006492321624085e-46), _f64(-0.0) | 5]
INT_SPECIAL = [0, 1, 0xFFFF_FFFF, 0x7FFF_FFFF, 0x8000_0000, (1 << 24) + 1, (1 << 53) + 1,
               (1 << 64) - 1, (1 << 63), (1 << 63) - 1, 0xFFFF_FFFF_0000_0001, 16777217,
               (1 << 25) - 1, 0x8000_0000_0000_0001, 0x0020_0000_0000_0001]


def _rand_float(r: random.Random, w64: bool) -> int:
    k = r.random()
    if k < 0.4:
        return r.getrandbits(64 if w64 else 32)
    if k < 0.7:                                  # moderate magnitudes, both signs
        x = r.uniform(-1, 1) * 2.0 ** r.randint(-30, 70)
        return _f64(x) if w64 else _f32(x)
    if k < 0.85:                                 # near-integers
        x = r.randint(-2**40, 2**40) + r.choice((0, 0.5, -0.5, 0.25, 1e-9))
        return _f64(x) if w64 else _f32(x)
    sp = F64_SPECIAL if w64 else F32_SPECIAL
    return r.choice(sp)


def _vectors(info, r: random.Random):
    """Operand lists for one operation."""
    key = isa.FLT_KEY[info.name]
    nargs = flt.OPS[key][0]
    src64 = info.name.startswith("F64") if info.cls == isa.Cls.FLT else None
    if info.cls == isa.Cls.FCV:
        n = info.name
        if "CONVERT" not in n:                   # CONVERT: an integer source
            src64 = n.endswith(("F64", "F64_S", "F64_U"))
    if info.cls == isa.Cls.FCV and src64 is None:
        pool = INT_SPECIAL + [r.getrandbits(64) for _ in range(N)] + \
            [r.getrandbits(r.randint(1, 64)) for _ in range(N)]
        return [[v] for v in pool]
    sp = F64_SPECIAL if src64 else F32_SPECIAL
    if nargs == 1:
        return [[v] for v in sp] + [[_rand_float(r, src64)] for _ in range(N)]
    out = [[x, z] for x in sp for z in sp]
    out += [[_rand_float(r, src64), _rand_float(r, src64)] for _ in range(N)]
    # close operands: cancellation in add/sub, ties in compare
    for _ in range(N // 4):
        x = _rand_float(r, src64)
        out.append([x, x ^ r.getrandbits(3)])
        out.append([x, x ^ (1 << (63 if src64 else 31)) ^ r.getrandbits(2)])
    return out


@cocotb.test()
async def fpu_matches_flt(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst_n.value = 0
    dut.start.value = 0
    for _ in range(3):
        await RisingEdge(dut.clk)
    dut.rst_n.value = 1
    r = random.Random(int(os.environ.get("FPU_SEED", "1")))
    ops = [o for o in isa.OPS.values() if o.cls in (isa.Cls.FLT, isa.Cls.FCV)]
    total = 0
    for info in ops:
        key = isa.FLT_KEY[info.name]
        bad = []
        vecs = _vectors(info, r)
        for args in vecs:
            try:
                want = (flt.execute(key, list(args)), 0)
            except flt.FloatTrap as e:
                want = (0, 1 if e.kind == "nan" else 2)
            await RisingEdge(dut.clk)
            dut.start.value = 1
            dut.cv.value = int(info.cls == isa.Cls.FCV)
            dut.op.value = info.op
            dut.a.value = args[0]
            dut.b.value = args[1] if len(args) > 1 else 0
            await RisingEdge(dut.clk)
            dut.start.value = 0
            while True:
                await ReadOnly()
                if dut.done.value:
                    break
                await RisingEdge(dut.clk)
            trap = int(dut.trap.value)
            got = (0 if trap else int(dut.y.value), trap)
            if got != want:
                bad.append((args, got, want))
        total += len(vecs)
        dut._log.info(f"{info.name:22} {len(vecs):6} vectors, {len(bad)} wrong")
        assert not bad, (info.name, [(tuple(hex(v) for v in a), hex(g[0]), g[1], hex(w[0]), w[1])
                                     for a, g, w in bad[:6]])
    dut._log.info(f"{total} vectors, all equal to wpu.flt")


def test_fpu_verilator():
    from cocotb_tools.runner import get_runner
    BUILD.mkdir(parents=True, exist_ok=True)
    runner = get_runner("verilator")
    runner.build(sources=[ROOT / "rtl/core/wpu_fpu.sv"], hdl_toplevel="wpu_fpu",
                 build_args=["-Wall", "-Wno-DECLFILENAME", "-O3", "--timing",
                             "--timescale", "1ns/1ps"],
                 build_dir=BUILD, always=True)
    runner.test(hdl_toplevel="wpu_fpu", test_module="test_fpu", test_dir=Path(__file__).parent,
                build_dir=BUILD)


def test_fpu_native():
    """Every operation but abs, neg and copysign against the host's floats, on the edge
    cases of sw/softfloat/check.c (one round: about 50 operations)."""
    d = ROOT / "build" / "sim" / "fpu-native"
    d.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cc", "-O2", "-msse4.1", "-ffp-contract=off", "-w", "-DRTL", "-c", "-o", d / "check.o",
                    ROOT / "sw/softfloat/check.c"], check=True)
    subprocess.run(["verilator", "--cc", "--exe", "--build", "-O3", "-Wno-fatal", "--top-module", "wpu_fpu",
                    "-CFLAGS", "-O2", "--Mdir", d / "obj", ROOT / "rtl/core/wpu_fpu.sv",
                    ROOT / "tests/rtl/fpu_native.cpp", d / "check.o"], check=True, capture_output=True)
    r = subprocess.run([d / "obj" / "Vwpu_fpu", os.environ.get("FPU_M", "0.1"), os.environ.get("FPU_SEED", "1")],
                       capture_output=True, text=True)
    print(r.stdout)
    assert r.returncode == 0 and " 0 wrong" in r.stdout, r.stdout
