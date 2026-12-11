"""cocotb tests for the M3 board shell (rtl/shell/axi/axil_wpu.sv: core v0 behind AXI4-Lite).

The board's manager (sw/wpu/device.py, synchronous) runs here unchanged against the
simulated shell with the board's RAM sizes: a cocotb AXI4-Lite master stands in for
the PS, and cocotb's bridge/resume runs the blocking driver code. What passes here is
what runs on the Ultra96 (tools/board/wpu_board.py).

    .venv/bin/pytest tests/rtl/test_shell.py
Environment:
    WPU_CORPUS=<pkl>          recorded M1 contexts (default build/corpus/m1.pkl)
    WPU_SHELL_EVERY=<n>       replay every n-th record (default 6)
    WPU_TESTCASE=<name>       run one cocotb test
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import cocotb  # noqa: E402
from cocotb.task import bridge, resume  # noqa: E402
from cocotb.triggers import ClockCycles, FallingEdge, First, Timer  # noqa: E402

from wpu.device import Transport  # noqa: E402

BUILD = ROOT / "build" / "sim" / "shell"
CORPUS = Path(os.environ.get("WPU_CORPUS", ROOT / "build" / "corpus" / "m1.pkl"))
BUILD_ID = 0x5157_0001
BOARD = {"CODE_AW": 16, "STACK_AW": 14, "CSTACK_AW": 10, "GLOBALS_AW": 10,
         "TABLE_AW": 12, "MEM_AW": 19}


class AxiSim(Transport):
    """AXI4-Lite master on the simulated shell, callable from a bridge thread."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.clk
        self.ops = 0

    async def _read(self, addr: int) -> int:
        d = self.dut
        await FallingEdge(self.clk)
        d.s_axil_araddr.value = addr
        d.s_axil_arvalid.value = 1
        while not d.s_axil_arready.value:
            await FallingEdge(self.clk)
        await FallingEdge(self.clk)                   # accepted at the rising edge between
        d.s_axil_arvalid.value = 0
        d.s_axil_rready.value = 1
        while not d.s_axil_rvalid.value:
            await FallingEdge(self.clk)
        v = int(d.s_axil_rdata.value)
        assert int(d.s_axil_rresp.value) == 0
        await FallingEdge(self.clk)
        d.s_axil_rready.value = 0
        self.ops += 1
        return v

    async def _write(self, addr: int, value: int, strb: int = 0xF) -> None:
        d = self.dut
        await FallingEdge(self.clk)
        d.s_axil_awaddr.value = addr
        d.s_axil_awvalid.value = 1
        d.s_axil_wdata.value = value
        d.s_axil_wstrb.value = strb
        d.s_axil_wvalid.value = 1
        aw = w = False
        while not (aw and w):
            aw = aw or bool(d.s_axil_awready.value)
            w = w or bool(d.s_axil_wready.value)
            await FallingEdge(self.clk)
            if aw:
                d.s_axil_awvalid.value = 0
            if w:
                d.s_axil_wvalid.value = 0
        d.s_axil_bready.value = 1
        while not d.s_axil_bvalid.value:
            await FallingEdge(self.clk)
        assert int(d.s_axil_bresp.value) == 0
        await FallingEdge(self.clk)
        d.s_axil_bready.value = 0
        self.ops += 1

    async def _wait_stop(self, cycles: int) -> bool:
        if self.dut.o_running.value:
            await First(FallingEdge(self.dut.o_running), Timer(10 * cycles, unit="ns"))
        return not self.dut.o_running.value

    # blocking API (wpu.device.Transport)
    def read(self, addr: int) -> int:
        return resume(self._read)(addr)

    def write(self, addr: int, value: int) -> None:
        resume(self._write)(addr, value)

    def write_strb(self, addr: int, value: int, strb: int) -> None:
        resume(self._write)(addr, value, strb)

    def wait_stop(self, timeout_s: float) -> bool:
        return resume(self._wait_stop)(int(min(timeout_s, 5.0) * 100e6))


async def _setup(dut) -> AxiSim:
    for s in ("awvalid", "wvalid", "bready", "arvalid", "rready"):
        getattr(dut, "s_axil_" + s).value = 0
    dut.s_axil_awaddr.value = 0
    dut.s_axil_araddr.value = 0
    dut.s_axil_wdata.value = 0
    dut.s_axil_wstrb.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 2)
    return AxiSim(dut)


@cocotb.test()
async def shell_registers(dut):
    """Identity, board capacities, partial writes dropped, STATE rules, SIG/STOP."""
    from wpu.device import CORE_ID, Device, S_HALTED, S_READY
    t = await _setup(dut)

    def body():
        dev = Device(t)
        info = dev.info()
        assert info["ID"] == CORE_ID and info["VERSION"] == 3, info
        assert info["BUILD"] == BUILD_ID, info
        for k, aw in (("CODE_MAX", "CODE_AW"), ("STACK_MAX", "STACK_AW"),
                      ("CSTACK_MAX", "CSTACK_AW"), ("GLOBALS_MAX", "GLOBALS_AW"),
                      ("TABLE_MAX", "TABLE_AW"), ("MEM_MAX", "MEM_AW")):
            assert info[k] == 1 << BOARD[aw], (k, info[k])
        dev.set("ENTRY", 0x1234_5678)
        t.write_strb(0x01C, 0xFFFF_FFFF, 0x3)              # partial write: dropped
        assert dev.reg("ENTRY") == 0x1234_5678
        dev.set64("SIG", 0x0123_4567_89AB_CDEF)
        assert dev.reg64("SIG") == 0x0123_4567_89AB_CDEF
        dev.set64("STOP", 0xFEDC_BA98_7654_3210)
        assert dev.reg64("STOP") == 0xFEDC_BA98_7654_3210
        dev.set("STATE", 1)                                 # cannot force RUNNING
        assert dev.state == S_READY
        dev.set("STATE", S_HALTED)                          # HALTED is allowed (checkpoints)
        assert dev.state == S_HALTED
        dev.set("STATE", S_READY)
        dev.wr(0x0800_0000 + 64, 0xDEAD_BEEF)               # memory region at 0x0800_0000
        assert dev.rd(0x0800_0000 + 64) == 0xDEAD_BEEF
        t.write_strb(0x0800_0000 + 64, 0, 0x1)
        assert dev.rd(0x0800_0000 + 64) == 0xDEAD_BEEF
    await bridge(body)()


@cocotb.test()
async def shell_corpus(dut):
    """Recorded M1 contexts through AXI with the board driver: outcomes, commit
    signatures, globals and all of linear memory equal the model's."""
    from tests.common.record import load
    from wpu.device import Device, ReplayStats, replay
    t = await _setup(dut)
    every = int(os.environ.get("WPU_SHELL_EVERY", "6"))
    recs = load(CORPUS)[::every]
    stats = ReplayStats()

    def body():
        dev = Device(t)
        t0 = time.monotonic()
        for i, rec in enumerate(recs):
            replay(dev, rec, stats)
            if i % 50 == 0:
                dut._log.info(f"{i}/{len(recs)} {rec.name}: {stats.calls} calls, "
                              f"{stats.retired} instructions, {time.monotonic() - t0:.0f} s")
    await bridge(body)()
    dut._log.info(f"shell corpus: {stats.jobs} contexts ({stats.clamped} with board limits), "
                  f"{stats.calls} calls, {stats.retired} instructions, {stats.cycles} cycles "
                  f"({stats.cycles / max(1, stats.retired):.2f} per instruction); "
                  f"skipped {stats.skipped}")
    assert stats.calls > 0


WAT_DEBUG = (ROOT / "tests" / "programs" / "debug_demo.wat").read_text()


@cocotb.test()
async def debug_session(dut):
    """Step, checkpoints, run-to and reverse step: at every instruction count the
    device's SP and commit signature equal the model's after that many instructions;
    re-execution answers host calls from the log (the host function runs once per call)."""
    import wasmtime
    from wpu.convert import convert
    from wpu.device import S_DONE, S_HALTED, Device, Session
    from wpu.model import Context
    t = await _setup(dut)
    img = convert(wasmtime.wat2wasm(WAT_DEBUG))
    n = 12
    expect = {}
    ctx = Context(img, imports={0: lambda a: [a[0] * 3 + 1]}, sign=True,
                  trace=lambda line: expect.__setitem__(ctx.retired, (ctx.sp, ctx.signature)))
    result = ctx.invoke("run", [n])
    total = ctx.retired
    host_calls = []

    def h(args):
        host_calls.append(args[0])
        return [args[0] * 3 + 1]

    def body():
        dev = Device(t)
        dev.load(Context(img, imports={0: h}), 1, {0: h})
        f = img.func_by_wasm_index(img.export("run").index)
        s = Session(dev, f.entry_pc, [n], img.types[f.type_id].params, checkpoint_every=16)
        assert s.state == S_HALTED and s.retired == 0, (s.state, s.retired)

        def check(k):
            assert s.retired == k, (s.retired, k)
            got = (dev.reg("SP"), dev.reg64("SIG"))
            assert got == expect[k], f"after {k}: device {got}, model {expect[k]}"

        for k in range(1, 40):                       # forward, one instruction at a time
            assert s.step() == S_HALTED
            check(k)
        for k in range(38, 0, -1):                   # and back again
            s.reverse_step()
            check(k)
        for k in (57, 3, total - 1, 20, 21, 100, 99, 1):    # jumps both ways
            s.goto(k)
            check(k)
        assert s.cont() == S_DONE
        assert dev.retired == total
        assert dev.rd64(0x0200_0000, 0) & 0xFFFF_FFFF == result[0]
        assert dev.reg64("SIG") == ctx.signature
        assert host_calls == list(range(n)), host_calls     # never re-run by replays
        dut._log.info(f"debug session: {total} instructions, {len(s.checkpoints)} checkpoints, "
                      f"{t.ops} AXI transactions")
    await bridge(body)()


# ------------------------------------------------------------------ pytest runner
def test_shell_verilator():
    from cocotb_tools.runner import get_runner
    sys.path.insert(0, str(Path(__file__).parent))
    from test_core import _ensure_corpus

    _ensure_corpus()
    BUILD.mkdir(parents=True, exist_ok=True)
    runner = get_runner("verilator")
    runner.build(
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram.sv",
                 ROOT / "rtl/core/wpu_core.sv", ROOT / "rtl/shell/axi/axil_wpu.sv",
                 ROOT / "tests/rtl/wpu_shell_tb.sv"],
        hdl_toplevel="wpu_shell_tb",
        parameters=dict(BOARD, BUILD_ID=BUILD_ID),
        build_args=["-Wall", "-Wno-DECLFILENAME", "--assert", "-O3", "--timing",
                    "--timescale", "1ns/1ps", "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD,
        always=True,
        waves=bool(os.environ.get("WAVES")),
    )
    runner.test(
        hdl_toplevel="wpu_shell_tb",
        test_module="test_shell",
        test_dir=Path(__file__).parent,
        build_dir=BUILD,
        testcase=os.environ.get("WPU_TESTCASE") or None,
        waves=bool(os.environ.get("WAVES")),
    )
