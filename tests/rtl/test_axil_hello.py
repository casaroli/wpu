"""cocotb tests for rtl/shell/axi/axil_hello.sv (M0 "hello PL").

Run with:  .venv/bin/pytest tests/rtl/test_axil_hello.py
"""

from __future__ import annotations

import os
import random
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from common.axil import AxiLiteMaster  # noqa: E402

BUILD_ID = 0x1234ABCD
ID, VERSION = 0x57505530, 0x00000001
R_ID, R_VERSION, R_BUILD, R_SCRATCH = 0x00, 0x04, 0x08, 0x0C
R_CYC_LO, R_CYC_HI, R_A, R_B, R_SUM = 0x10, 0x14, 0x18, 0x1C, 0x20
RW_REGS = (R_SCRATCH, R_A, R_B)
M32 = 0xFFFF_FFFF


async def setup(dut, max_delay=0, seed=0):
    Clock(dut.clk, 10, unit="ns").start()
    m = AxiLiteMaster(dut, dut.clk, rng=random.Random(seed), max_delay=max_delay)
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await RisingEdge(dut.clk)
    return m


async def rd(m, addr):
    data, resp = await m.read(addr)
    assert resp == 0, f"RRESP={resp} at 0x{addr:x}"
    return data


@cocotb.test()
async def test_identity(dut):
    m = await setup(dut)
    assert await rd(m, R_ID) == ID
    assert await rd(m, R_VERSION) == VERSION
    assert await rd(m, R_BUILD) == BUILD_ID
    for reg in RW_REGS + (R_SUM,):
        assert await rd(m, reg) == 0, f"0x{reg:x} not zero after reset"


@cocotb.test()
async def test_read_only_regs_ignore_writes(dut):
    m = await setup(dut)
    for reg in (R_ID, R_VERSION, R_BUILD, R_SUM, 0x40, 0xFFC):
        assert await m.write(reg, 0xFFFFFFFF) == 0
    assert await rd(m, R_ID) == ID
    assert await rd(m, R_VERSION) == VERSION
    assert await rd(m, R_BUILD) == BUILD_ID
    assert await rd(m, R_SUM) == 0
    assert await rd(m, 0x40) == 0


@cocotb.test()
async def test_cycle_counter(dut):
    m = await setup(dut)
    lo1 = await rd(m, R_CYC_LO)
    hi1 = await rd(m, R_CYC_HI)
    await ClockCycles(dut.clk, 100)
    lo2 = await rd(m, R_CYC_LO)
    hi2 = await rd(m, R_CYC_HI)
    t1, t2 = (hi1 << 32) | lo1, (hi2 << 32) | lo2
    assert 100 < t2 - t1 < 120, (t1, t2)


@cocotb.test()
async def test_random_traffic(dut):
    """Random reads/writes/strobes with random channel skew and backpressure,
    checked against a Python model of the register file."""
    seed = int(os.environ.get("AXIL_SEED", "1"))
    rng = random.Random(seed)
    m = await setup(dut, max_delay=3, seed=seed)
    model = {r: 0 for r in RW_REGS}
    for _ in range(600):
        if rng.random() < 0.5:
            reg = rng.choice(RW_REGS)
            data = rng.getrandbits(32)
            strb = rng.choice((0xF, 0xF, rng.getrandbits(4)))
            assert await m.write(reg, data, strb) == 0
            old = model[reg]
            model[reg] = sum(((data if strb >> i & 1 else old) & (0xFF << 8 * i))
                             for i in range(4))
        else:
            reg = rng.choice(RW_REGS + (R_SUM, R_ID))
            got = await rd(m, reg)
            want = {R_SUM: (model[R_A] + model[R_B]) & M32, R_ID: ID}.get(reg, model.get(reg))
            assert got == want, f"0x{reg:x}: got 0x{got:08x}, want 0x{want:08x}"


def test_axil_hello_verilator():
    from cocotb_tools.runner import get_runner

    runner = get_runner("verilator")
    build_dir = ROOT / "build" / "sim" / "axil_hello"
    runner.build(
        sources=[ROOT / "rtl/shell/axi/axil_hello.sv"],
        hdl_toplevel="axil_hello",
        parameters={"BUILD_ID": BUILD_ID},
        build_args=["-Wall", "-Wno-DECLFILENAME", "--timing"],
        build_dir=build_dir,
        always=True,
        waves=bool(os.environ.get("WAVES")),
    )
    runner.test(
        hdl_toplevel="axil_hello",
        test_module="test_axil_hello",
        test_dir=Path(__file__).parent,
        build_dir=build_dir,
        waves=bool(os.environ.get("WAVES")),
    )
