"""cocotb tests for the M3 board shell (rtl/shell/axi/axil_wpu.sv: core v0 behind AXI4-Lite).

The board's manager (sw/wpu/device.py, synchronous) runs here unchanged against the
simulated shell with the board's RAM sizes: a cocotb AXI4-Lite master stands in for
the PS, and cocotb's bridge/resume runs the blocking driver code. What passes here is
what runs on the Ultra96 (tools/board/wpu_board.py).

    .venv/bin/pytest tests/rtl/test_shell.py
Environment:
    WPU_CORPUS=<pkl>          recorded M1 contexts (default build/corpus/m1.pkl)
    WPU_SHELL_EVERY=<n>       replay every n-th record (default 6)
    WPU_SHELL_LIMIT=<n>       only the first n of those
    WPU_TESTCASE=<a>[,<b>]    run only these cocotb tests
    WPU_JOBS=<n>              simulations side by side (default 3): the replay is cut into n parts
    WPU_BOARD=small           the sizes of one core of two on the Ultra96 (R4 step C)
"""

from __future__ import annotations

import dataclasses
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import cocotb  # noqa: E402
from cocotb.task import bridge, resume  # noqa: E402
from cocotb.triggers import ClockCycles, FallingEdge, First, Lock, Timer  # noqa: E402
from cocotb.utils import get_sim_time  # noqa: E402

from wpu.device import Transport  # noqa: E402

SMALL = os.environ.get("WPU_BOARD") == "small"
BUILD = ROOT / "build" / "sim" / ("shell-small" if SMALL else "shell")
CORPUS = Path(os.environ.get("WPU_CORPUS", ROOT / "build" / "corpus" / "m1.pkl"))
PART = 500                                      # calls of a record replayed in one context
PAGES = 64                                      # memory a record may have (a page is read back in 40 s)
BUILD_ID = 0x5157_0001
BOARD = {"NCTX": 8, "CODE_AW": 23, "STACK_AW": 15, "CSTACK_AW": 12, "GLOBALS_AW": 10,   # D-088
         "TABLE_AW": 12, "MEM_AW": 26}
if SMALL:                                       # boards/ultra96v2/wpu/build.tcl, two cores
    BOARD = {"NCTX": 2, "CODE_AW": 23, "STACK_AW": 13, "CSTACK_AW": 10, "GLOBALS_AW": 9, "TABLE_AW": 11,
             "MEM_AW": 26, "CACHE_AW": 9, "IC_AW": 9, "NBP": 1, "NWP": 1, "NKW": 4}


class AxiSim(Transport):
    """AXI4-Lite master on the simulated shell, callable from bridge threads (one
    transaction at a time, like the PS master port)."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.clk
        self.lock = Lock()
        self.ops = 0

    def ddr_window(self, win: int) -> tuple[int, int]:
        return 0, win                         # tests/rtl/wpu_ddr_sim.sv at address 0

    async def _read(self, addr: int) -> int:
        d = self.dut
        async with self.lock:
            await FallingEdge(self.clk)
            d.s_axil_araddr.value = addr
            d.s_axil_arvalid.value = 1
            while not d.s_axil_arready.value:
                await FallingEdge(self.clk)
            await FallingEdge(self.clk)               # accepted at the rising edge between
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
        async with self.lock:
            await FallingEdge(self.clk)
            d.s_axil_awaddr.value = addr
            d.s_axil_awvalid.value = 1
            d.s_axil_wdata.value = value & 0xFFFF_FFFF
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

    async def _wait_stop(self, ctx: int, cycles: int) -> bool:
        end = get_sim_time("ns") + 10 * cycles
        while (int(self.dut.o_run.value) >> ctx) & 1:
            left = end - get_sim_time("ns")
            if left <= 0:
                return False
            await First(self.dut.o_run.value_change, Timer(left, unit="ns"))
        return True

    # blocking API (wpu.device.Transport)
    def read(self, addr: int) -> int:
        return resume(self._read)(addr)

    def write(self, addr: int, value: int) -> None:
        resume(self._write)(addr, value)

    def write_strb(self, addr: int, value: int, strb: int) -> None:
        resume(self._write)(addr, value, strb)

    def write_be(self, addr: int, value: int, be: int) -> None:
        resume(self._write)(addr, value, be)

    def wait_stop(self, ctx: int, timeout_s: float) -> bool:
        return resume(self._wait_stop)(ctx, int(min(timeout_s, 5.0) * 100e6))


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
    """Identity, board capacities, partial writes dropped (but byte writes to linear
    memory, R2), per-context registers, STATE rules, SIG/STOP, physical pool access."""
    from wpu.device import CORE_ID, CTX_REGS, R, REG, S_HALTED, S_READY, VERSION, Wpu
    t = await _setup(dut)

    def body():
        wpu = Wpu(t)
        info = wpu.info()
        assert info["ID"] == CORE_ID and info["VERSION"] == VERSION, info
        assert info["BUILD"] == BUILD_ID and info["NCTX"] == BOARD["NCTX"], info
        for k, aw in (("CODE_MAX", "CODE_AW"), ("STACK_MAX", "STACK_AW"),
                      ("CSTACK_MAX", "CSTACK_AW"), ("GLOBALS_MAX", "GLOBALS_AW"),
                      ("TABLE_MAX", "TABLE_AW")):
            assert info[k] == 1 << BOARD[aw], (k, info[k])
        # linear memory is the window below the code area (D-067)
        assert info["MEM_MAX"] == (1 << BOARD["MEM_AW"]) - (1 << BOARD["CODE_AW"]), info
        d0, d7 = wpu.contexts[0], wpu.contexts[-1]
        d0.set("ENTRY", 0x1234_5678)
        d7.set("ENTRY", 0x0BAD_F00D)
        t.write_strb(REG | CTX_REGS | R["ENTRY"], 0xFFFF_FFFF, 0x3)   # partial: dropped
        assert (d0.reg("ENTRY"), d7.reg("ENTRY")) == (0x1234_5678, 0x0BAD_F00D)
        d0.set64("SIG", 0x0123_4567_89AB_CDEF)
        assert d0.reg64("SIG") == 0x0123_4567_89AB_CDEF
        d0.set64("STOP", 0xFEDC_BA98_7654_3210)
        assert d0.reg64("STOP") == 0xFEDC_BA98_7654_3210
        d0.set("STATE", 1)                                  # cannot force RUNNING
        assert d0.state == S_READY
        d0.set("STATE", S_HALTED)                           # HALTED is allowed (checkpoints)
        assert d0.state == S_HALTED
        d0.set("STATE", S_READY)
        top = 0x0800_0000 + (1 << BOARD["MEM_AW"]) - 4      # last word of the memory pool
        for a in (0x0800_0000 + 64, top):
            d0.wr(a, 0xDEAD_BEEF)
            assert d0.rd(a) == 0xDEAD_BEEF
            t.write_strb(a, 0, 0x1)                         # linear memory: byte 0 only
            assert d0.rd(a) == 0xDEAD_BE00
            t.write_strb(a, 0x1122_3344, 0x6)               # bytes 1 and 2
            assert d0.rd(a) == 0xDE22_3300
            t.write_bytes(a + 3, b"\x77")
            assert d0.rd(a) == 0x7722_3300
    await bridge(body)()


@cocotb.test()
async def shell_corpus(dut):
    """Recorded M1 contexts through AXI with the board's manager, WPU_SHELL_LANES
    contexts side by side (default 2, so most records fit their share of the pools):
    outcomes, commit signatures, globals and all of linear memory equal the model's."""
    from tests.common.record import load
    from tests.common.simcore import run_jobs
    from wpu.device import ReplayStats, Wpu, replay
    from wpu.image import Image
    t = await _setup(dut)
    every = int(os.environ.get("WPU_SHELL_EVERY", "6"))
    lanes = int(os.environ.get("WPU_SHELL_LANES", "2"))
    recs = load(CORPUS)[::every]
    if os.environ.get("WPU_SHELL_LIMIT"):
        recs = recs[:int(os.environ["WPU_SHELL_LIMIT"])]
    wpu = (await run_jobs([lambda: Wpu(t)]))[0]
    devs = (await run_jobs([lambda: wpu.carve(lanes)]))[0]
    for d in devs:
        d.caps["MEM_MAX"] = min(d.caps["MEM_MAX"], PAGES << 16)
    # a record of very many calls in parts, each from a new context (the model runs the
    # same part): one lane would work on it long after the others are done
    parts = []
    for rec in recs:
        n = len(rec.calls)
        whole = n <= PART or rec.host_log or Image.from_bytes(rec.image).start is not None
        parts += [rec] if whole else [dataclasses.replace(rec, calls=rec.calls[i:i + PART]) for i in range(0, n, PART)]
    shard, shards = (int(x) for x in os.environ.get("WPU_SHELL_PART", "0/1").split("/"))
    parts = parts[shard::shards]                # (the runner's other simulations do the rest)
    todo = iter(enumerate(parts))               # (a lane takes the next one when it is free)
    lock = threading.Lock()
    stats = [ReplayStats() for _ in devs]
    t0 = time.monotonic()

    def lane(k):
        def f():
            while True:
                with lock:
                    i, rec = next(todo, (0, None))
                if rec is None:
                    return
                if i % 25 == 0:
                    dut._log.info(f"lane {k}: {i}/{len(parts)} {rec.name}: "
                                  f"{sum(s.calls for s in stats)} calls, {time.monotonic() - t0:.0f} s")
                replay(devs[k], rec, stats[k], check_memory=256)
        return f
    await run_jobs([lane(k) for k in range(lanes)])
    st = ReplayStats()
    for s in stats:
        st.add(s)
    dut._log.info(f"shell corpus: {lanes} lanes, {st.jobs} contexts ({st.clamped} with "
                  f"board limits), {st.calls} calls, {st.retired} instructions, "
                  f"{st.cycles} cycles ({st.cycles / max(1, st.retired):.2f} per instruction "
                  f"while in the core); skipped {st.skipped}")
    assert st.calls > 0


WAT_DEBUG = (ROOT / "tests" / "programs" / "debug_demo.wat").read_text()


@cocotb.test()
async def debug_session(dut):
    """Step, checkpoints, run-to and reverse step: at every instruction count the
    device's SP and commit signature equal the model's after that many instructions;
    re-execution answers host calls from the log (the host function runs once per call)."""
    import wasmtime
    from wpu.convert import convert
    from wpu.device import S_DONE, S_HALTED, Session, Wpu
    from wpu.model import Context
    t = await _setup(dut)
    img = convert(wasmtime.wat2wasm(WAT_DEBUG))
    n = 12
    room = {"stack_slots": 4096, "call_depth": 256}          # (a small core's is 8,192 and 1,024)
    expect = {}
    ctx = Context(img, imports={0: lambda a: [a[0] * 3 + 1]}, sign=True, **room,
                  trace=lambda line: expect.__setitem__(ctx.retired, (ctx.sp, ctx.signature)))
    result = ctx.invoke("run", [n])
    total = ctx.retired
    host_calls = []

    def h(args):
        host_calls.append(args[0])
        return [args[0] * 3 + 1]

    def body():
        dev = Wpu(t).carve(1)[0]
        dev.load(Context(img, imports={0: h}, **room), 1, {0: h})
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
        assert dev.rd64(dev.STACK, 0) & 0xFFFF_FFFF == result[0]
        assert dev.reg64("SIG") == ctx.signature
        assert host_calls == list(range(n)), host_calls     # never re-run by replays
        dut._log.info(f"debug session: {total} instructions, {len(s.checkpoints)} checkpoints, "
                      f"{t.ops} AXI transactions")
    await bridge(body)()


# ------------------------------------------------------------------ pytest runner
def test_shell_verilator():
    from cocotb_tools.runner import get_results, get_runner
    sys.path.insert(0, str(Path(__file__).parent))
    from test_core import _ensure_corpus

    _ensure_corpus()
    BUILD.mkdir(parents=True, exist_ok=True)
    runner = get_runner("verilator")
    runner.build(
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram2.sv",
                 ROOT / "rtl/core/wpu_mcache.sv", ROOT / "rtl/core/wpu_icache.sv",
                 ROOT / "rtl/core/wpu_fpu.sv",
                 ROOT / "rtl/core/wpu_core.sv",
                 ROOT / "rtl/shell/axi/axil_wpu.sv", ROOT / "tests/rtl/wpu_ddr_sim.sv",
                 ROOT / "tests/rtl/wpu_shell_tb.sv"],
        hdl_toplevel="wpu_shell_tb",
        parameters=dict(BOARD, BUILD_ID=BUILD_ID),
        build_args=["-Wall", "-Wno-DECLFILENAME", "--assert", "-O3", "--timing",
                    "--timescale", "1ns/1ps", "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD,
        always=True,
        waves=bool(os.environ.get("WAVES")),
    )
    every = ["shell_registers", "debug_session", "shell_corpus"]
    names = [x for x in os.environ.get("WPU_TESTCASE", "").split(",") if x] or every
    jobs = 1 if os.environ.get("WAVES") else int(os.environ.get("WPU_JOBS", min(3, max(1, (os.cpu_count() or 2) - 1))))
    todo = [(n, f"{k}/{jobs}") for n in names for k in range(jobs if n == "shell_corpus" else 1)]

    def one(job: tuple[str, str]) -> str | None:
        name, part = job
        run = BUILD / f"run-{name}-{part.replace('/', '-')}"
        run.mkdir(exist_ok=True)
        (run / "results.xml").unlink(missing_ok=True)
        try:
            get_runner("verilator").test(
                hdl_toplevel="wpu_shell_tb", hdl_toplevel_lang="verilog", test_module="test_shell",
                test_dir=Path(__file__).parent, build_dir=BUILD, test_filter=rf"\.{name}$",
                extra_env={"WPU_SHELL_PART": part}, results_xml=str(run / "results.xml"),
                log_file=run / "sim.log", waves=bool(os.environ.get("WAVES")))
        except SystemExit:
            log = (run / "sim.log").read_text(errors="replace").splitlines()
            return f"{name} {part}:\n" + "\n".join([ln[:1000] for ln in log if "ERROR" in ln][:20] or log[-20:])
        if get_results(run / "results.xml")[0] != 1:
            return f"{name}: not one test ran"
        for ln in (run / "sim.log").read_text(errors="replace").splitlines():
            if "shell corpus:" in ln or "debug session:" in ln:
                print(f"{part} {ln.strip()}")
        return None

    with ThreadPoolExecutor(jobs) as ex:
        bad = [e for e in ex.map(one, todo) if e]
    assert not bad, "\n".join(bad)
