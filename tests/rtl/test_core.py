"""cocotb tests for rtl/core/wpu_core.sv (M2 core, M4 contexts and isolation).

The board's manager (wpu.device: Wpu, Device, Program) drives the core's host port
through `PortSim`, one bridge thread per context, so several contexts run at once as
on the board. Lockstep against the reference model (D-024): every retired
instruction's commit-log line (demultiplexed by context), every call outcome, the
commit signature, the retired count, memory size and globals must match, and the
fence never blocks an access.

    .venv/bin/pytest tests/rtl/test_core.py
Environment:
    WPU_CORPUS=<pkl>         recorded M1 contexts (default build/corpus/m1.pkl; made if missing)
    WPU_CORPUS_FILTER=<str>  only records whose test id contains <str>
    WPU_CORPUS_LIMIT=<n>     at most n records
    WPU_CORPUS_PART=<k>/<n>  every n-th record from the k-th
    WPU_LANES=<n>            contexts replaying records side by side (default 8)
    WPU_RAND_SEEDS=<a>:<b>   random-image seeds (default 0:1000)
    WPU_TESTCASE=<a>[,<b>]   run these cocotb tests
    WPU_JOBS=<n>             simulations at once (default: up to 3)
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import cocotb  # noqa: E402
import pytest  # noqa: E402
from cocotb.triggers import RisingEdge  # noqa: E402

# WPU_FPU=0: a core without the float unit (D-107), built beside the other
FPU = os.environ.get("WPU_FPU", "1") != "0"
BUILD = ROOT / "build" / "sim" / ("core" if FPU else "core-nofpu")
RUN = Path(os.environ.get("WPU_RUN_DIR", BUILD))    # one simulation's own files
TRACE = RUN / "trace.log"
CORPUS = Path(os.environ.get("WPU_CORPUS", ROOT / "build" / "corpus" / "m1.pkl"))
PROGRAMS = ROOT / "tests" / "programs"
# Pools large enough that 8 contexts each get the recorded default configuration
# (16 K stack slots, 1 K frames), 512 KiB of code and 8 MiB of linear memory.
PARAMS = {"NCTX": 8, "CODE_AW": 22, "STACK_AW": 17, "CSTACK_AW": 13, "GLOBALS_AW": 12,
          "TABLE_AW": 16, "MEM_AW": 26, "FPU": int(FPU)}


async def _setup(dut):
    from tests.common.simcore import PortSim, TraceDemux, reset
    from wpu.model import Context
    Context.float_unit = FPU
    await reset(dut)
    return PortSim(dut), TraceDemux(TRACE)


def _fence_clear(wpu):
    assert wpu.g("FENCE") == 0, f"the fence blocked {wpu.g('FENCE')} accesses"


def _wasm(name: str) -> bytes:
    import wasmtime
    return wasmtime.wat2wasm((PROGRAMS / f"{name}.wat").read_text())


def _c(name: str, opt: str = "O2") -> bytes:
    """A demo program: one 64 KiB page of memory with an 8 KiB stack."""
    out = RUN / f"{name}.{opt}.wasm"
    subprocess.run(["clang", "--target=wasm32", "-mcpu=mvp", f"-{opt}", "-nostdlib",
                    "-Wl,--no-entry", "-Wl,--export-memory", "-Wl,-z,stack-size=8192",
                    "-Wl,--initial-memory=65536", "-Wl,--max-memory=65536", "-o", str(out),
                    str(PROGRAMS / f"{name}.c")], check=True)
    return out.read_bytes()


def _recs():
    from tests.common.record import load
    recs = load(CORPUS)
    flt = os.environ.get("WPU_CORPUS_FILTER")
    if flt:
        recs = [r for r in recs if flt in r.name]
    if os.environ.get("WPU_CORPUS_LIMIT"):
        recs = recs[:int(os.environ["WPU_CORPUS_LIMIT"])]
    k, n = map(int, os.environ.get("WPU_CORPUS_PART", "0/1").split("/"))
    recs = recs[k::n]
    return recs


async def _wpu(t, carve: bool = False):
    from tests.common.simcore import run_jobs
    from wpu.device import Wpu

    def f():
        w = Wpu(t)
        if carve:
            w.carve()
        return w
    return (await run_jobs([f]))[0]


def _dump_caches(dut):
    """Log the caches' and the arbiter's state (a context that never finishes)."""
    c = dut.u_core
    names = {"ic": c.u_code, "mc": c.u_mem, "arb": c.u_rd_arb}
    for k, h in names.items():
        try:
            vals = {s: int(getattr(h, s).value) for s in
                    ("cs", "p_v", "own", "drained", "f_line", "bv", "half", "beat",
                     "wb_cnt", "b_out", "inv_all_p") if hasattr(h, s)}
        except Exception as e:  # noqa: BLE001 - diagnostics only
            vals = {"error": str(e)}
        dut._log.error(f"{k}: {vals}")
    for s in ("m_stall", "i_stall", "us", "cur", "hs"):
        if hasattr(c, s):
            dut._log.error(f"core.{s} = {getattr(c, s).value}")


async def _lanes(dut, demux, wpu, items, job):
    """Run job(dev, item, stats, trace) for every item on WPU_LANES contexts side by
    side (item i on lane i % lanes); returns the summed stats."""
    from tests.common.simcore import run_jobs
    from wpu.device import ReplayStats
    n = int(os.environ.get("WPU_LANES", PARAMS["NCTX"]))
    devs = wpu.contexts[:n]
    stats = [ReplayStats() for _ in devs]

    def lane(k):
        def f():
            mine = items[k::n]
            for i, item in enumerate(mine):
                job(devs[k], item, stats[k], demux.reader(devs[k].index))
                if k == 0 and i % 25 == 0:
                    dut._log.info(f"lane 0: {i}/{len(mine)} items, {stats[k].calls} calls")
        return f
    try:
        await run_jobs([lane(k) for k in range(n)])
    except BaseException:
        _dump_caches(dut)
        raise
    total = ReplayStats()
    for s in stats:
        total.add(s)
    return total


# ------------------------------------------------------------------ tests
@cocotb.test()
async def registers(dut):
    """Identity, pools, per-context registers, limit clamping, STATE rules, debug units."""
    from tests.common.simcore import run_jobs
    from wpu.device import CORE_ID, CTX_REGS, R, S_HALTED, S_READY, VERSION, Wpu
    t, _ = await _setup(dut)

    def body():
        wpu = Wpu(t)
        info = wpu.info()
        assert info["ID"] == CORE_ID and info["VERSION"] == VERSION, info
        assert info["NCTX"] == PARAMS["NCTX"], info
        assert wpu.caps["STACK_MAX"] == 1 << PARAMS["STACK_AW"]
        # linear memory is the window below the code area (D-067)
        assert wpu.caps["MEM_MAX"] == (1 << PARAMS["MEM_AW"]) - (1 << PARAMS["CODE_AW"])
        d0, d1 = wpu.contexts[0], wpu.contexts[1]
        assert d1.reg("CTX") == 1
        d0.set("ENTRY", 0x1111)                             # registers are per context
        d1.set("ENTRY", 0x2222)
        assert (d0.reg("ENTRY"), d1.reg("ENTRY")) == (0x1111, 0x2222)
        # a limit is clamped to the pool from the region's base; writing the base clears it
        stack = wpu.caps["STACK_MAX"]
        d0.set("STACK_BASE", stack - 100)
        d0.set("STACK_LIM", 0xFFFF_FFFF)
        assert d0.reg("STACK_LIM") == 100
        d0.set("STACK_BASE", 0)
        assert d0.reg("STACK_LIM") == 0
        d0.set("MEM_BASE", 0x1001)                          # word-aligned
        assert d0.reg("MEM_BASE") == 0x1000
        d0.set("MEM", 0xFFFF_FFFF)
        assert d0.reg("MEM") == wpu.caps["MEM_MAX"] - 0x1000
        d0.set("MEM_BASE", 0)
        d0.set("STATE", 1)                                  # cannot force RUNNING
        assert d0.state == S_READY
        d0.set("STATE", S_HALTED)                           # HALTED: allowed (checkpoints)
        assert d0.state == S_HALTED
        assert wpu.states()[:2] == [S_HALTED, S_READY]
        d0.set("STATE", S_READY)
        d0.set64("SIG", 0x0123_4567_89AB_CDEF)
        assert d0.reg64("SIG") == 0x0123_4567_89AB_CDEF and d1.reg64("SIG") == 0
        assert d0.reg("GEN") == 0
        wpu.set_breakpoint(1, 5, 0x40)
        assert t.read(0x110) == 0x501 and t.read(0x114) == 0x40
        wpu.set_watchpoint(1, 3, 0x10, 0x1F, loads=False)
        assert t.read(0x190) == 0x302 and (t.read(0x194), t.read(0x198)) == (0x10, 0x1F)
        wpu.set_breakpoint(1, None)
        wpu.set_watchpoint(1, None)
        assert t.read(CTX_REGS | PARAMS["NCTX"] << 8 | R["CTX"]) == 0     # no such context
        _fence_clear(wpu)
    await run_jobs([body])


@cocotb.test()
async def corpus(dut):
    """Every context the M1 test suite created, replayed in lockstep on 8 contexts
    side by side."""
    from tests.common.simcore import run_jobs
    from wpu.device import replay
    t, demux = await _setup(dut)
    wpu = await _wpu(t, carve=True)
    recs = _recs()
    stats = await _lanes(dut, demux, wpu, recs,
                         lambda dev, rec, st, tr: replay(dev, rec, st, check_memory=False,
                                                         trace=tr))
    sw = (await run_jobs([lambda: wpu.g("SWITCHES")]))[0]
    dut._log.info(f"corpus: {stats.jobs} contexts, {stats.calls} calls, {stats.retired} "
                  f"instructions in lockstep ({stats.clamped} clamped); skipped "
                  f"{stats.skipped}; {sw} context switches; host ops {t.ops}")
    await run_jobs([lambda: _fence_clear(wpu)])
    assert stats.jobs > 0.95 * len(recs), stats.skipped


@cocotb.test()
async def random_images(dut):
    """Hostile images straight into the core, 8 contexts at once: lockstep with the
    model, and the fence never blocks (the instruction checks catch everything)."""
    from tests.common import randimg
    from tests.common.simcore import run_jobs
    from wpu.device import replay
    t, demux = await _setup(dut)
    wpu = await _wpu(t, carve=True)
    a, b = map(int, os.environ.get("WPU_RAND_SEEDS", "0:1000").split(":"))

    def job(dev, seed, st, tr):
        _, rec = randimg.generate(seed)
        replay(dev, rec, st, check_memory=False, trace=tr,
               hosts=lambda: randimg.host_functions(seed, rec.import_keys))
    stats = await _lanes(dut, demux, wpu, list(range(a, b)), job)
    dut._log.info(f"random images: {stats.jobs} images, {stats.calls} calls, "
                  f"{stats.retired} instructions; skipped {stats.skipped}")
    await run_jobs([lambda: _fence_clear(wpu)])
    assert stats.jobs == b - a, stats.skipped


@cocotb.test()
async def single_step(dut):
    """Step mode: one instruction per RESUME, same commit log as free running."""
    from wpu.device import replay
    t, demux = await _setup(dut)
    wpu = await _wpu(t, carve=True)
    recs = [r for r in _recs() if "test_control" in r.name or "test_ops" in r.name][:16]
    stats = await _lanes(dut, demux, wpu, recs,
                         lambda dev, rec, st, tr: replay(dev, rec, st, step=True, trace=tr))
    dut._log.info(f"single step: {stats.calls} calls, {stats.retired} instructions")
    assert stats.retired > 0


@cocotb.test()
async def halt_and_memory(dut):
    """HALT stops one running context while another keeps running; its state can be
    inspected; RESUME finishes it. Linear memory read back equals the model's."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_HALT, CMD_RESUME, S_HALTED, S_RUNNING, Program, Wpu, compare_memory
    from wpu.model import Context
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm("""
      (module (memory (export "m") 1)
        (func (export "fill") (param $n i32) (local $i i32)
          (loop $l
            (i32.store (i32.mul (local.get $i) (i32.const 4))
                       (i32.mul (local.get $i) (i32.const 2654435761)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br_if $l (i32.lt_u (local.get $i) (local.get $n))))))"""))

    def body():
        wpu = Wpu(t)
        p = Program(wpu, img, ctx=2)
        other = Program(wpu, img, ctx=5)
        p.start("fill", 4000)
        other.start("fill", 3000)
        for _ in range(300):                      # let both loops run a while
            wpu.g("ID")
        p.dev.set("CMD", CMD_HALT)
        assert t.wait_stop(2, 1.0)
        assert p.dev.state == S_HALTED
        assert other.dev.state == S_RUNNING       # the neighbour is not affected
        ret = p.dev.retired
        assert 0 < ret < 4000 * 6, ret
        assert p.dev.reg("NLOC") == 2             # param + local
        i = p.dev.rd64(p.dev.STACK, p.dev.reg("FP") + 1)    # inspect local $i
        assert 0 < i < 4000
        p.dev.command(CMD_RESUME)
        assert p.wait().kind == "ok"
        assert other.wait().kind == "ok"
        for prog, n in ((p, 4000), (other, 3000)):
            ctx = Context(img)
            ctx.invoke("fill", [n])
            assert prog.dev.retired == ctx.retired
            compare_memory(prog.dev, ctx, f"fill {n}")
        _fence_clear(wpu)
    await run_jobs([body])


def _tenant_modules() -> dict:
    """The isolation scenario's modules (wpu.tenants), built like the board's."""
    from wpu.tenants import TENANTS
    return {t.name: _c(t.name) if t.name in ("fib", "crc32") else _wasm(t.name)
            for t in TENANTS}


@cocotb.test()
async def isolation(dut):
    """The demo (wpu.tenants): well-behaved and hostile tenants at once. Each evil
    module is stopped by its own check; every tenant's outcome, commit signature and
    memory equal a run of that module alone on the model."""
    from tests.common.simcore import run_jobs
    from wpu import tenants
    from wpu.convert import convert
    from wpu.device import Wpu
    t, _ = await _setup(dut)
    printed = []
    modules = {k: convert(v) for k, v in _tenant_modules().items()}

    def body():
        wpu = Wpu(t)
        progs = tenants.load(wpu, modules, printed)
        out = tenants.run(wpu, progs)
        _fence_clear(wpu)
        return tenants.verify(modules, progs, out), wpu.g("SWITCHES")
    rep, sw = (await run_jobs([body]))[0]
    assert sorted(printed) == [(2, 25)] * 3 + [(5, 21)], printed
    for line in rep:
        dut._log.info("isolation: " + line)
    dut._log.info(f"isolation: {sw} context switches")


@cocotb.test()
async def debug_units(dut):
    """Breakpoints and watchpoints are per context and need the debug capability;
    without it BRK traps ILLEGAL_OP and step does nothing; RESUME needs the current
    generation."""
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_RESUME, CTRL_STEP, S_DONE, S_HALTED, S_TRAPPED, Program, Wpu
    from wpu.isa import Trap
    from wpu.model import Context
    t, _ = await _setup(dut)
    img = convert(_wasm("debug_demo"))
    trace = []
    Context(img, imports={0: lambda a: [a[0] * 3 + 1]}, trace=trace.append).invoke("run", [6])
    lines = [ln.split() for ln in trace]
    pc_bp = int(lines[10][1], 16)                       # a pc in the loop body
    first_bp = next(int(x[0]) for x in lines if int(x[1], 16) == pc_bp) - 1
    st = next(x for x in lines if len(x) > 5)           # the first store
    st_addr, st_ret = int(st[5][2:].split("]")[0], 16), int(st[0])
    BRK = 0x2C2                                         # BRK, 64-bit form (word 0)
    # a pc reached straight from a simple instruction: fetched ahead in its X stage
    simple = {"LOCAL_GET", "LOCAL_SET", "LOCAL_TEE", "I32_CONST", "I32_ADD", "I32_SUB"}
    k = next(i for i in range(1, len(lines)) if lines[i - 1][2] in simple
             and int(lines[i][1], 16) == int(lines[i - 1][1], 16) + 8)
    pc_pf = int(lines[k][1], 16)
    first_pf = next(int(x[0]) for x in lines if int(x[1], 16) == pc_pf) - 1

    def body():
        wpu = Wpu(t)
        h = {"env.h": lambda a: [a[0] * 3 + 1]}
        a = Program(wpu, img, h, ctx=1)
        b = Program(wpu, img, h, ctx=3)
        nodbg = Program(wpu, img, h, ctx=4, debug=False)
        # a breakpoint for context 1 only: context 3 runs the same code past it
        wpu.set_breakpoint(0, 1, pc_bp)
        a.start("run", 6)
        b.start("run", 6)
        assert a.wait().kind == "halted"
        assert a.dev.reg("PC") == pc_bp and a.dev.retired == first_bp
        assert a.dev.reg("DBG") == 0x05                     # BREAKPOINT, index 0
        assert b.wait().kind == "ok"
        a.dev.command(CMD_RESUME)                           # steps over the breakpoint ...
        assert a.wait().kind == "halted"                    # ... and stops at it next time
        wpu.set_breakpoint(0, None)
        a.dev.command(CMD_RESUME)
        assert a.wait().kind == "ok"
        # the same after a fetch-ahead (the decode stage checks the breakpoint)
        wpu.set_breakpoint(0, 1, pc_pf)
        before = a.dev.retired
        a.start("run", 6)
        assert a.wait().kind == "halted"
        assert a.dev.reg("PC") == pc_pf and a.dev.retired == before + first_pf
        wpu.set_breakpoint(0, None)
        a.dev.command(CMD_RESUME)
        assert a.wait().kind == "ok"
        # a watchpoint on the first stored word, stores only
        wpu.set_watchpoint(1, 3, st_addr, st_addr + 3, loads=False)
        before = b.dev.retired                              # RETIRED counts across calls
        b.start("run", 6)
        assert b.wait().kind == "halted"
        assert b.dev.retired == before + st_ret, (b.dev.retired, before, st_ret)
        assert b.dev.reg("DBG") == 0x16, b.dev.reg("DBG")   # WATCHPOINT, index 1
        b.dev.command(CMD_RESUME)
        assert b.wait().kind == "ok"
        wpu.set_watchpoint(1, None)
        # no debug capability: breakpoints and step are ignored, both where the decode
        # stage checks them (pc_bp, fetched ahead) and where the fetch stage does (the
        # body's first instruction: INVOKE runs ENTER, then fetches it in U_F)
        for pc in (pc_bp, nodbg._func("run")[0] + 8):
            wpu.set_breakpoint(2, 4, pc)
            nodbg.start("run", 6, ctrl=CTRL_STEP)
            o = nodbg.wait()
            assert o.kind == "ok", (hex(pc), o)
            wpu.set_breakpoint(2, None)
        # BRK: halts with the capability, traps ILLEGAL_OP without it
        for p, want in ((a, S_HALTED), (nodbg, S_TRAPPED)):
            w0 = p.dev.rd(p.dev.CODE + pc_bp)
            p.dev.wr(p.dev.CODE + pc_bp, BRK)
            p.start("run", 6)
            o = p.wait()
            assert p.dev.state == want, (o, p.dev.state)
            if want == S_TRAPPED:
                assert o.trap == Trap.ILLEGAL_OP
            else:
                assert p.dev.reg("DBG") == 0x01
            p.dev.wr(p.dev.CODE + pc_bp, w0)
        a.dev.command(CMD_RESUME)                           # BRK gone: finishes
        assert a.wait().kind == "ok"
        # stale generation: a RESUME carrying an old GEN is ignored
        a.start("run", 6, ctrl=CTRL_STEP)
        assert a.wait().kind == "halted" and a.dev.reg("DBG") == 0x07     # at the entry
        a.dev.set("CMD", CMD_RESUME | ((a.dev.gen - 1) & 0xFFFF) << 16)
        assert a.dev.state == S_HALTED
        a.dev.set("CTRL", 0)
        a.dev.command(CMD_RESUME)
        assert a.wait().kind == "ok" and a.dev.state == S_DONE
        _fence_clear(wpu)
    await run_jobs([body])


@cocotb.test()
async def scheduling(dut):
    """Round-robin with a quantum: spinning tenants share the core fairly and never
    block a short job."""
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CTRL_YIELD, Program, Wpu
    t, _ = await _setup(dut)
    spin = convert(_wasm("evil_spin"))
    fib = convert(_c("fib"))

    def body():
        wpu = Wpu(t)
        wpu.gset("QUANTUM", 32)
        spinners = [Program(wpu, spin, ctx=c) for c in range(4)]
        short = Program(wpu, fib, ctx=6)
        for p in spinners:
            p.start("run", fuel=20000, ctrl=CTRL_YIELD)
        short.start("fib_iter", 40)
        assert short.wait().values == (102334155,)
        done = [p.dev.retired for p in spinners]
        # the short job finished while every spinner was still going, in fair shares
        assert all(0 < r < 20000 for r in done), done
        assert max(done) - min(done) <= 3 * 32, done
        for p in spinners:
            assert p.wait().kind == "preempted"
            assert p.dev.retired == 20000
        sw = wpu.g("SWITCHES")
        assert sw > 2000, sw
        _fence_clear(wpu)
        return done, sw
    done, sw = (await run_jobs([body]))[0]
    dut._log.info(f"scheduling: spinners at {done} when fib finished; {sw} switches")


@cocotb.test()
async def host_edited_state(dut):
    """Host-written state the converter never produces (debugger, checkpoint restore):
    an SP past the stack limit makes the slow path's push (mul) trap STACK_OVERFLOW; a
    CODE_LEN that cuts an instruction in half traps CODE_OOB at that instruction. The
    fence never fires."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_RESUME, CTRL_STEP, S_HALTED, Program, Wpu
    from wpu.isa import Trap
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm("""
      (module (func (export "f") (result i32) (i32.mul (i32.const 3) (i32.const 5))))"""))

    def body():
        wpu = Wpu(t)
        p = Program(wpu, img, ctx=4)
        p.start("f", ctrl=CTRL_STEP)              # halts at the entry, nothing retired
        assert t.wait_stop(4, 1.0) and p.dev.state == S_HALTED
        pc = p.dev.reg("PC")
        p.dev.set("PC", pc + 16)                  # skip the two constants: at i32.mul
        p.dev.set("SP", p.dev.reg("STACK_LIM") + 2)
        p.dev.set("CTRL", 0)
        p.dev.command(CMD_RESUME)
        o = p.wait()
        assert o.kind == "trap" and o.trap == Trap.STACK_OVERFLOW, o
        assert o.pc == pc + 16, o
        # CODE_LEN ends between the two words of the first instruction
        p.start("f", ctrl=CTRL_STEP)
        assert t.wait_stop(4, 1.0) and p.dev.state == S_HALTED
        p.dev.set("CODE_LEN", pc + 4)
        p.dev.set("CTRL", 0)
        p.dev.command(CMD_RESUME)
        o = p.wait()
        assert o.kind == "trap" and o.trap == Trap.CODE_OOB and o.pc == pc, o
        _fence_clear(wpu)
    await run_jobs([body])


@cocotb.test()
async def stop_interrupt(dut):
    """The stop interrupt (D-069): a context leaving RUNNING (a host call, the end of
    the call) sets its IRQ_PEND bit; the line is high while an enabled bit is pending;
    writing 1s clears bits; a disabled context's stop is pending but keeps the line low."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Program, Wpu
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm("""
      (module (import "env" "h" (func $h (param i32) (result i32)))
        (func (export "f") (param i32) (result i32) (call $h (local.get 0))))"""))
    seen = []

    async def watch():
        while True:
            await RisingEdge(dut.clk)
            seen.append(int(dut.o_irq.value))
    w = cocotb.start_soon(watch())

    def phase1():
        wpu = Wpu(t)
        assert wpu.g("IRQ_EN") == 0 and wpu.g("IRQ_PEND") == 0
        wpu.gset("IRQ_EN", 1 << 3)
        p = Program(wpu, img, imports={"env.h": lambda a: [a[0] * 2]}, ctx=3)
        assert p.invoke("f", 21) == [42]           # stops twice: the host call, the end
        assert wpu.g("IRQ_PEND") == 1 << 3
        wpu.gset("IRQ_PEND", 1 << 3)
        assert wpu.g("IRQ_PEND") == 0
        q = Program(wpu, img, imports={"env.h": lambda a: [a[0] + 1]}, ctx=5)
        assert q.invoke("f", 1) == [2]
        assert wpu.g("IRQ_PEND") == 1 << 5          # pending, but not enabled
        _fence_clear(wpu)
    await run_jobs([phase1])
    assert 1 in seen, "the line never rose for an enabled context"
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert int(dut.o_irq.value) == 0, "a disabled context raised the line"

    def phase2():
        wpu = Wpu(t)
        wpu.gset("IRQ_EN", (1 << 3) | (1 << 5))
    await run_jobs([phase2])
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert int(dut.o_irq.value) == 1, "enabling a pending context did not raise the line"

    def phase3():
        wpu = Wpu(t)
        wpu.gset("IRQ_PEND", 0xFF)
        assert wpu.g("IRQ_PEND") == 0
    await run_jobs([phase3])
    for _ in range(3):
        await RisingEdge(dut.clk)
    assert int(dut.o_irq.value) == 0, "clearing did not lower the line"
    w.cancel()


@cocotb.test()
async def small_window(dut):
    """A buffer smaller than 2**MEM_AW (D-069): the code area moves to the top of the
    buffer (DDR_SIZE), MEM_MAX shrinks to what is below it, and programs run."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Program, Wpu
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm("""
      (module (memory 1)
        (func (export "f") (param i32) (result i32)
          (i32.store (i32.const 100) (local.get 0))
          (i32.add (i32.load (i32.const 100)) (i32.const 1))))"""))
    half = 1 << (PARAMS["MEM_AW"] - 1)

    class Half:
        """The simulator's DDR buffer, but only its lower half handed to the WPU."""
        def __getattr__(self, n):
            return getattr(t, n)

        def ddr_window(self, win):
            b, sz = t.ddr_window(win)
            return b, sz // 2

    def body():
        wpu = Wpu(Half())
        assert wpu.g("DDR_SIZE") == half
        assert wpu.caps["MEM_MAX"] == half - (1 << PARAMS["CODE_AW"])
        for c, a in ((1, 41), (6, 99)):
            p = Program(wpu, img, ctx=c)
            assert p.invoke("f", a) == [a + 1]
        assert wpu.g("ICACHE") >> 16 == 0 and wpu.g("MCACHE") >> 16 == 0, "AXI errors"
        _fence_clear(wpu)
        assert Wpu(t).g("DDR_SIZE") == 1 << PARAMS["MEM_AW"]     # back to the whole buffer
    await run_jobs([body])


@cocotb.test()
async def code_offset(dut):
    """CODE_OFF (D-069): the code area moved to the middle of the window; a linear-
    memory region is clamped to the window and kept out of the code area (below it,
    inside it, above it); programs run with code there. The window registers ignore
    writes while a context runs."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_HALT, CTX_REGS, REG, R, Program, Wpu
    t, _ = await _setup(dut)
    win, code = 1 << PARAMS["MEM_AW"], 1 << PARAMS["CODE_AW"]
    mid = win // 2
    img = convert(wasmtime.wat2wasm("""
      (module (memory 1)
        (func (export "f") (param i32) (result i32)
          (i32.store (i32.const 64) (local.get 0))
          (i32.mul (i32.load (i32.const 64)) (i32.const 3))))"""))
    spin = convert(wasmtime.wat2wasm("""
      (module (func (export "f") (loop $l (br $l))))"""))

    def body():
        wpu = Wpu(t)
        assert wpu.g("CODE_OFF") == win - code
        wpu.gset("CODE_OFF", mid)
        wpu.gset("MCACHE", 1)
        assert wpu.g("CODE_OFF") == mid and wpu.g("MEM_MAX") == mid
        wpu.gset("CODE_OFF", win)                  # past the window: clamped
        assert wpu.g("CODE_OFF") == win - code
        wpu.gset("CODE_OFF", mid)
        r = REG | CTX_REGS | 7 << 8

        def region(base, n):
            t.write(r | R["MEM_BASE"], base)
            t.write(r | R["MEM"], n)
            return t.read(r | R["MEM"])
        assert region(mid - 0x1000, 0x10000) == 0x1000             # up to the code area
        assert region(mid + 0x40, 0x1000) == 0                      # inside it
        assert region(mid + code, 0x1000) == 0x1000                 # above it
        assert region(win - 0x800, 0x1000) == 0x800                 # up to the window's end
        t.write(r | R["MEM"], 0)
        wpu2 = Wpu(t)                              # same window: CODE_OFF stays
        assert wpu2.caps["MEM_MAX"] == mid
        for c, a in ((2, 5), (5, 1000)):
            assert Program(wpu2, img, ctx=c).invoke("f", a) == [3 * a]
        # a running context locks the window
        sp = Program(wpu2, spin, ctx=4)
        sp.start("f")
        size = wpu.g("DDR_SIZE")
        wpu.gset("DDR_SIZE", size // 2)
        wpu.gset("CODE_OFF", 0)
        wpu.gset("DDR_BASE", 0x1000)
        assert (wpu.g("DDR_SIZE"), wpu.g("CODE_OFF"), wpu.g("DDR_BASE")) == (size, mid, 0), "window changed"
        sp.dev.command(CMD_HALT)
        assert t.wait_stop(4, 1.0)
        assert wpu.g("ICACHE") >> 16 == 0 and wpu.g("MCACHE") >> 16 == 0, "AXI errors"
        _fence_clear(wpu)
        wpu.gset("DDR_SIZE", size)                 # the default layout again
        assert wpu.g("CODE_OFF") == win - code
    await run_jobs([body])


SWAP_WAT = """
      (module (import "env" "h" (func $h (param i32 i32) (result i32)))
        (type $t (func (param i32) (result i32)))
        (global $g (mut i32) (i32.const 7))
        (memory 1)
        (table 2 funcref) (elem (i32.const 0) $k $k)
        (func $k (param i32) (result i32) (i32.add (local.get 0) (i32.const 100)))
        (func $inner (param i32) (result i32)
          (i32.add (call $h (local.get 0) (i32.const 3)) (global.get $g)))
        (func (export "f") (param i32) (result i32)
          (i32.store (i32.const 64) (local.get 0))
          (global.set $g (i32.add (global.get $g) (local.get 0)))
          (i32.add (i32.mul (local.get 0) (i32.const 1000))
            (i32.add (call $inner (local.get 0))
              (i32.add (i32.load (i32.const 64))
                (call_indirect (type $t) (local.get 0) (i32.const 1)))))))"""


@cocotb.test()
async def swap_context(dut):
    """Context swapping (D-072): a program stopped in a host call, with values live on
    its stack and call stack, in a global, in memory and in its table, is saved
    (registers and the used parts of its pool regions) and restored into another
    context whose regions lie elsewhere in the pools; STATE = HOSTCALL and the HC
    registers restore the pending call, which the host then answers there. The result,
    retired count and commit signature match an unswapped run. Then PORT_BASE: the
    host port's linear-memory region shows the window from PORT_BASE."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_RESUME, MEM, S_DONE, S_HOSTCALL, S_READY, Program, Wpu
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(SWAP_WAT))
    h = {"env.h": lambda a: [a[0] * a[1] + 1]}
    want = 5 * 1000 + (5 * 3 + 1 + 12) + 5 + 105
    kept = ("PC", "FP", "NLOC", "SP", "CSP", "RET_LO", "RET_HI", "SIG_LO", "SIG_HI",
            "CYC_LO", "CYC_HI", "TABLE_LEN", "HC_KIND", "HC_IDX", "HC_NARGS", "HC_NRES")

    def body():
        wpu = Wpu(t)
        ref = Program(wpu, img, imports=dict(h), ctx=3)
        assert ref.invoke("f", 5) == [want]
        ref_sig, ref_ret = ref.dev.reg64("SIG"), ref.dev.reg64("RET")

        p = Program(wpu, img, imports=dict(h), ctx=2)
        q = Program(wpu, img, imports=dict(h), ctx=6)
        d, e = p.dev, q.dev
        assert d.reg("STACK_BASE") != e.reg("STACK_BASE"), "the regions must differ"
        p.start("f", 5)
        assert t.wait_stop(2, 1.0) and d.state == S_HOSTCALL
        # swap out: registers, the used stack (up to SP + the call's arguments), the
        # call stack, globals, table; code and linear memory stay where they are
        regs = {k: d.reg(k) for k in kept}
        sp, nargs = regs["SP"], regs["HC_NARGS"]
        assert nargs == 2 and regs["HC_NRES"] == 1
        stack = d.rd64_block(d.STACK, sp + nargs)
        cstack = d.rd64_block(d.CSTACK, regs["CSP"])
        glob = d.rd64_block(d.GLOBALS, d.reg("N_GLOBALS"))
        table = d.rd64_block(d.TABLE, regs["TABLE_LEN"])
        code = (d.reg("CODE_BASE"), d.reg("CODE_LEN"))
        mem = (d.reg("MEM_BASE"), d.reg("MEM"))
        assert stack[sp:sp + nargs] == [5, 3]
        # the old context is given to someone else: its regions are overwritten
        d.set("STATE", S_READY)
        d.wr64_block(d.STACK, [0xDEAD] * (sp + nargs))
        d.wr64_block(d.CSTACK, [0] * len(cstack))
        d.wr64_block(d.GLOBALS, [0] * len(glob))
        # swap in to context 6, regions elsewhere
        e.set("CODE_BASE", code[0]); e.set("CODE_LEN", code[1])
        e.set("MEM_BASE", mem[0]); e.set("MEM", mem[1])
        for k in kept:
            e.set(k, regs[k])
        e.wr64_block(e.STACK, stack)
        e.wr64_block(e.CSTACK, cstack)
        e.wr64_block(e.GLOBALS, glob)
        e.wr64_block(e.TABLE, table)
        e.set("STATE", S_HOSTCALL)
        assert e.state == S_HOSTCALL
        assert {k: e.reg(k) for k in kept} == regs
        # answer the call there
        e.wr64(e.STACK, sp, 5 * 3 + 1)
        e.gen = e.reg("GEN")
        e.command(CMD_RESUME)
        assert t.wait_stop(6, 1.0) and e.state == S_DONE, e.state
        assert e.rd64(e.STACK, 0) == want
        assert (e.reg64("SIG"), e.reg64("RET")) == (ref_sig, ref_ret), "not the same execution"
        assert wpu.g("ICACHE") >> 16 == 0 and wpu.g("MCACHE") >> 16 == 0, "AXI errors"
        _fence_clear(wpu)

        # PORT_BASE: 64-byte aligned, shifts the host port's view of the window
        off = (1 << PARAMS["MEM_AW"]) // 2 - 0x1000
        t.write(MEM + off, 0x12345678)
        t.write(MEM + off + 0x40, 0x9ABCDEF0)
        wpu.gset("PORT_BASE", off + 0x7)
        assert wpu.g("PORT_BASE") == off
        assert t.read(MEM) == 0x12345678 and t.read(MEM + 0x40) == 0x9ABCDEF0
        t.write(MEM + 4, 0x0BADF00D)
        wpu.gset("PORT_BASE", 0)
        assert t.read(MEM + off + 4) == 0x0BADF00D
    await run_jobs([body])


@cocotb.test()
async def hazards(dut):
    """Pairs the pipeline and the one-word memory path must keep apart, each checked
    against the model: global.set of one global then global.get of another (one
    globals port), a store whose successor uses the value below it (tos reload: the
    stack RAM is right either way, only the tos register would be stale), sub-word stores
    (byte enables), a call without result then a tos consumer (tos reload), local.set then local.get of the same local (forwarding), a
    two-operand instruction right after a load or store (its operand read in LW/SW), and
    loads of each width at each offset, including words that cross (slow path)."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Program, Wpu
    from wpu.model import Context
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm("""
      (module (memory 1)
        (global $a (mut i32) (i32.const 0)) (global $b (mut i32) (i32.const 11))
        (func (export "gsg") (result i32)
          i32.const 5 global.set $a global.get $b global.get $a i32.const 1000 i32.mul i32.add)
        (func (export "below") (param $v i32) (result i32)
          local.get $v i32.const 8 local.get $v i32.const 3 i32.add i32.store
          i32.popcnt i32.const 8 i32.load i32.const 16 i32.shl i32.xor)
        (func (export "bytes") (param $o i32) (result i64)
          (i64.store (i32.const 64) (i64.const -1))
          (i32.store8 (i32.add (i32.const 64) (local.get $o)) (i32.const 0x12))
          (i32.store16 (i32.add (i32.const 66) (local.get $o)) (i32.const 0x3456))
          (i64.store32 (i32.add (i32.const 68) (local.get $o)) (i64.const 0x789abcde))
          (i64.xor (i64.load (i32.const 64)) (i64.rotl (i64.load (i32.const 72)) (i64.const 1))))
        (func $void (local i32) i32.const 12345 local.set 0)
        (func $void1 (param i32) (local i32) i32.const 12345 local.set 1)
        (func (export "vcall") (param $x i32) (result i32)
          local.get $x call $void i32.popcnt
          local.get $x i32.const 99 call $void1 i32.popcnt i32.add)
        (func (export "ldop") (param $x i32) (result i32)
          (i32.store (i32.const 8) (local.get $x))
          i32.const 7 i32.const 1000 i32.const 8 i32.load i32.sub i32.mul
          i32.const 7 i32.const 1000 i32.const 12 local.get $x i32.store i32.sub i32.add)
        (func (export "fwd") (param $x i32) (result i32)
          local.get $x i32.const 1 i32.add local.set $x local.get $x
          local.get $x i32.mul)
        (func (export "loads") (param $o i32) (result i64)
          (local $s i64)
          (i64.store (i32.const 128) (i64.const 0x8877665544332211))
          (i64.store (i32.const 136) (i64.const 0xffeeddccbbaa9988))
          (local.set $s (i64.load8_s (i32.add (i32.const 128) (local.get $o))))
          (local.set $s (i64.add (local.get $s) (i64.load16_u (i32.add (i32.const 128) (local.get $o)))))
          (local.set $s (i64.add (local.get $s) (i64.load32_s (i32.add (i32.const 128) (local.get $o)))))
          (local.set $s (i64.add (local.get $s) (i64.extend_i32_u
                           (i32.load16_s (i32.add (i32.const 129) (local.get $o))))))
          (i64.add (local.get $s) (i64.load (i32.add (i32.const 128) (local.get $o))))))"""))
    calls = ([("gsg",)] + [("below", v) for v in (1, 0x7fffffff)] +
             [("bytes", o) for o in range(4)] + [("fwd", 6), ("vcall", 0x70f), ("ldop", 3)] + [("loads", o) for o in range(8)])

    def body():
        wpu = Wpu(t)
        p = Program(wpu, img)
        ctx = Context(img)
        for fn, *args in calls:
            got, want = p.invoke(fn, *args), ctx.invoke(fn, list(args))
            assert got == want, (fn, args, got, want)
        assert p.dev.retired == ctx.retired
        _fence_clear(wpu)
    await run_jobs([body])


@cocotb.test()
async def profile_v1(dut):
    """Profile v1 on the core, against the model: floats twice, on the core's float
    unit and through the manager's float import (including a conversion it answers
    with a trap), multi-value results and block
    parameters (keep > 1), typed select, memory.copy / memory.fill (inline loops,
    overlapping both ways, and the up-front bounds check), and memory.init / data.drop
    of a passive segment (the manager's bulk import, D-068: in bounds, out of the
    segment, out of memory, after the drop), and table 0 with function references
    (tests/sw/test_tables.py: get/set/size/grow/fill/init/copy, elem.drop, call_indirect
    through changed entries), and tail calls (tests/sw/test_tail.py: recursion far
    deeper than the call-depth limit, direct and indirect, and their traps)."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Program, Wpu
    from wpu.model import Context, TrapError
    t, _ = await _setup(dut)
    wat = wasmtime.wat2wasm("""
      (module (memory 1)
        (func (export "fl") (param $x i32) (result i64)
          (local $f f64)
          (local.set $f (f64.div (f64.convert_i32_s (local.get $x)) (f64.const 3)))
          (i64.add (i64.trunc_f64_s (f64.mul (local.get $f) (f64.const 1e6)))
                   (i64.extend_i32_u (i32.trunc_sat_f32_u (f32.neg (f32.sqrt
                      (f32.abs (f32.convert_i32_s (local.get $x)))))))))
        (func (export "ftrap") (param $x i32) (result i32)
          (i32.trunc_f32_s (f32.mul (f32.convert_i32_s (local.get $x)) (f32.const 1e30))))
        (func $swap (param i32 i64) (result i64 i32) local.get 1 local.get 0)
        (func (export "mv") (param $x i32) (result i64)
          (local.get $x) (i64.const 7) (call $swap)
          (block (param i64 i32) (result i64 i32)
            (br_if 0 (i32.const 1)))
          (i64.extend_i32_u) (i64.mul))
        (func (export "sel") (param $c i32) (result f32)
          (select (result f32) (f32.const 1.5) (f32.const -2.5) (local.get $c)))
        (func (export "bulk") (param $d i32) (param $s i32) (param $n i32) (result i64)
          (local $i i32)
          (loop $l (i32.store8 (local.get $i) (i32.add (local.get $i) (i32.const 1)))
            (br_if $l (i32.lt_u (local.tee $i (i32.add (local.get $i) (i32.const 1)))
                                (i32.const 64))))
          (memory.fill (i32.const 48) (i32.const 0xA5) (i32.const 11))
          (memory.copy (local.get $d) (local.get $s) (local.get $n))
          (i64.xor (i64.xor (i64.load (i32.const 0)) (i64.load (i32.const 8)))
                   (i64.xor (i64.load (i32.const 16)) (i64.rotl (i64.load (i32.const 40))
                                                                 (i64.const 7)))))
        (data $p "\\01\\02\\03\\04\\05\\06\\07\\08\\09\\0a\\0b\\0c\\0d\\0e\\0f\\10")
        (func (export "init") (param $d i32) (param $s i32) (param $n i32) (param $drop i32)
                              (result i64)
          (if (local.get $drop) (then (data.drop $p)))
          (memory.init $p (local.get $d) (local.get $s) (local.get $n))
          (i64.xor (i64.load (i32.const 200)) (i64.rotl (i64.load (i32.const 208))
                                                         (i64.const 13)))))""")
    calls = ([("fl", x) for x in (1, -7, 1000)] + [("ftrap", x) for x in (0, 1, -1)] +
             [("mv", 5), ("sel", 0), ("sel", 1)] +
             [("bulk", d, s_, n) for d, s_, n in ((0, 3, 20), (3, 0, 20), (16, 16, 9),
                                                (1, 30, 0), (65530, 0, 7), (0, 65536, 0))] +
             [("init", d, s_, n, dr) for d, s_, n, dr in (
                 (200, 0, 16, 0), (203, 4, 8, 0), (200, 10, 7, 0), (65530, 0, 7, 0),
                 (200, 16, 0, 0), (200, 0, 0, 1), (200, 0, 1, 0))])

    from tests.sw.test_tables import CALLS as TABLE_CALLS, WAT as TABLE_WAT
    from tests.sw.test_tail import CALLS as TAIL_CALLS, WAT as TAIL_WAT

    def body():
        wpu = Wpu(t)
        assert wpu.g("FEATURES") == int(FPU)
        for floats in ("unit", "soft", "host"):       # ("unit" without one: each a trap, as the model)
            check(wpu, convert(wat, floats=floats))
        check(wpu, convert(wasmtime.wat2wasm(TABLE_WAT)), TABLE_CALLS)
        check(wpu, convert(wasmtime.wat2wasm(TAIL_WAT)), TAIL_CALLS, depth=16)
        _fence_clear(wpu)

    def check(wpu, img, calls=calls, depth=None):
        kw = {} if depth is None else {"call_depth": depth}
        p = Program(wpu, img, **kw)
        ctx = Context(img, **kw)
        for fn, *args in calls:
            try:
                want = ctx.invoke(fn, list(args))
            except TrapError as e:
                want = ("trap", e.code)
            try:
                got = p.invoke(fn, *args)
            except TrapError as e:
                got = ("trap", e.code)
            assert got == want, (fn, args, got, want)
        assert p.dev.retired == ctx.retired
        p.close()
    await run_jobs([body])


@cocotb.test()
async def blocks(dut):
    """memory.copy and memory.fill (VERSION 15, D-106) against the model, in lockstep by
    the commit signature: every alignment, lengths around a word and a line, overlaps
    both ways, both ends of memory (tests/sw/test_bulk.py); two contexts that take turns
    between the pieces; fuel that ends between two; single steps; watchpoints on one byte
    of the source or the destination. Prints the cycles of some lengths."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from tests.sw.test_bulk import WAT, cases
    from wpu.convert import convert
    from wpu.device import CMD_RESUME, CTRL_STEP, CTRL_YIELD, Program, Wpu
    from wpu.model import Context, TrapError
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(WAT))
    cyc = {}

    def outcome(f, *args):
        try:
            return f(*args)
        except TrapError as e:
            return "trap", e.code, e.pc

    def body():
        wpu = Wpu(t)
        progs = [(Program(wpu, img, ctx=c), Context(img, sign=True)) for c in (0, 1)]
        for p, ctx in progs:
            p.invoke("init")
            ctx.invoke("init", [])

        def same(p, ctx, what):
            assert p.dev.retired == ctx.retired, what
            assert p.dev.reg64("SIG") == ctx.signature, what
            assert p.memory_read(0, 1100) == bytes(ctx.mem[:1100]), what
            assert p.memory_read(65400, 136) == bytes(ctx.mem[65400:]), what
        p, ctx = progs[0]
        for fn, *args in cases(int(os.environ.get("WPU_BLOCKS", 400))):
            ctx.signature = 0
            got, want = outcome(p.invoke, fn, *args), outcome(ctx.invoke, fn, args)
            assert got == want, (fn, args, got, want)
            same(p, ctx, (fn, args))

        # two contexts, a switch every 3 instructions
        wpu.gset("QUANTUM", 3)
        sw0 = wpu.g("SWITCHES")
        runs = (("copy", 3, 70, 900), ("copy", 77, 5, 901))
        for (p, ctx), (fn, *args) in zip(progs, runs):
            p.start(fn, *args)
            ctx.signature = 0
            ctx.invoke(fn, args)
        for (p, ctx), r in zip(progs, runs):
            assert p.wait().kind == "ok"
            same(p, ctx, r)
        assert wpu.g("SWITCHES") - sw0 >= 8
        wpu.gset("QUANTUM", 1024)

        # fuel ends between two pieces, single steps: the context can stop there
        p, ctx = progs[0]
        for (fn, *args), kw in ((("copy", 130, 9, 700), dict(fuel=7, ctrl=CTRL_YIELD)),
                                (("fill", 13, 0x77, 700), dict(ctrl=CTRL_STEP))):
            ctx.signature = 0
            ctx.invoke(fn, args)
            p.start(fn, *args, **kw)
            stops, pcs = 0, []
            while (o := p.wait()).kind != "ok":
                assert o.kind in ("preempted", "halted"), o
                pcs.append(p.dev.reg("PC"))
                stops += 1
                if o.kind == "preempted":
                    p.dev.set64("FUEL", 1)
                p.dev.command(CMD_RESUME)
            assert max(map(pcs.count, pcs)) >= 7, pcs      # (at the copy, between its pieces)
            p.dev.set("CTRL", 0)
            same(p, ctx, (fn, args))

        # watchpoints: the piece that touches the byte is the last before the stop
        for (fn, *args), lo, kw, left in (
                (("copy", 128, 512, 200), 128 + 64 + 5, dict(loads=False), 200 - 128),
                (("copy", 128, 512, 200), 512 + 64 + 5, dict(stores=False), 200 - 128),
                (("copy", 512, 128, 200), 512 + 128 - 1, dict(loads=False), 64),
                (("fill", 130, 1, 100), 130 + 99, dict(loads=False), 0)):
            wpu.set_watchpoint(0, 0, lo, lo, **kw)
            p.start(fn, *args)
            assert p.wait().kind == "halted", (fn, args)
            if left:
                sp = p.dev.reg("SP")
                assert p.dev.rd64(p.dev.STACK, sp - 1) == left, (fn, args)
            wpu.set_watchpoint(0, None)
            p.dev.command(CMD_RESUME)
            assert p.wait().kind == "ok"
            ctx.invoke(fn, args)
        assert p.memory_read(0, 1100) == bytes(ctx.mem[:1100])

        for fn, *args in ([("copy", 8192, 4096, n) for n in (8, 32, 64, 256, 4096)] +
                          [("copy", 8193, 4096, 4096), ("copy", 4160, 4096, 4096)] +
                          [("fill", 8192, 0, n) for n in (8, 64, 4096)]):
            for _ in range(2):                             # (the second: the source cached)
                c0 = p.dev.cycles
                p.invoke(fn, *args)
                cyc[fn, *args] = p.dev.cycles - c0
        _fence_clear(wpu)
    await run_jobs([body])
    for (fn, d, _s, n), c in cyc.items():
        dut._log.info(f"blocks: {fn} {n:>5} bytes to {d}: {c} cycles, {n / c:.2f} bytes a cycle")


@cocotb.test()
async def wasi(dut):
    """WASI preview 1 through the manager on the core: the hand-written wasip1 command
    tests/wasi/hello.wat (args, environ, stdin, stdout, clock, random, proc_exit)
    gives the same output and exit status as on the model."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.device import Wpu
    from wpu.wasi import Wasi, run_device, run_model
    t, _ = await _setup(dut)
    mod = wasmtime.wat2wasm((ROOT / "tests/wasi/hello.wat").read_text())

    def make(buf):
        return Wasi(args=["hello", "a1", "second arg"], env={"USER": "wpu"},
                    stdin=b"echo me\n", stdout=buf.append)

    def body():
        want: list = []
        code_m = run_model(mod, make(want), max_pages=4)
        got: list = []
        code_d, _ = run_device(Wpu(t), mod, make(got), max_pages=4)
        assert (code_d, b"".join(got)) == (code_m, b"".join(want)) == (7, b"".join(want))
        assert b"hello from the WPU" in b"".join(got)
        # unmodified C (wasi-sdk) and Rust (wasm32-wasip1) programs, if built
        # (make wasi-progs): same output and status as the model
        for prog, args in (("textstats", ["textstats", "to", "be", "or", "not", "to", "be"]),
                           ("primes", ["primes", "300"])):
            path = ROOT / f"build/board/wasi/{prog}.wasm"
            if not path.exists():
                dut._log.warning(f"{path} not built: skipped (make wasi-progs)")
                continue
            outs = []
            for run in (run_model, run_device):
                buf: list = []
                w = Wasi(args=args, env={"USER": "wpu"}, stdout=buf.append,
                         clock=lambda: 1_800_000_000 * 10**9, random=lambda n: bytes(n))
                if run is run_model:
                    r = run_model(path.read_bytes(), w, max_pages=32)
                else:
                    r, _ = run_device(Wpu(t), path.read_bytes(), w, max_pages=32)
                outs.append((r, b"".join(buf)))
            assert outs[0] == outs[1], (prog, outs)
            dut._log.info(f"{prog}: exit {outs[1][0]}\n{outs[1][1].decode()}")
    await run_jobs([body])


@cocotb.test()
async def wasi_p2(dut):
    """WASI 0.2 (R3, D-095, D-096): the C and Rust programs built for wasm32-wasip2
    (components) give the same output and status on the core as on the model. Their
    lists and strings (arguments, environment, stdin) come back through the
    program's cabi_realloc, called inside the host call."""
    from tests.common.simcore import run_jobs
    from wpu.device import Wpu
    from wpu.wasi import run_device, run_model
    from wpu.wasi2 import Wasi2
    t, _ = await _setup(dut)
    TEXT = b"to be or not to be\nthat is the question\n"

    def body():
        ran = 0
        for prog, args, stdin in (("textstats", ["textstats"], TEXT),
                                  ("textstats", ["textstats"], b""),
                                  ("primes", ["primes", "300"], b"")):
            path = ROOT / f"build/board/wasi/p2/{prog}.wasm"
            if not path.exists():
                dut._log.warning(f"{path} not built: skipped (make wasi-progs)")
                continue
            outs = []
            for run in (run_model, run_device):
                buf: list = []
                w = Wasi2(args=args, env={"USER": "wpu"}, stdin=stdin, stdout=buf.append,
                          stderr=buf.append, clock=lambda: 1_800_000_000 * 10**9,
                          random=lambda n: bytes(n))
                if run is run_model:
                    r = run_model(path.read_bytes(), w, max_pages=32)
                else:
                    r, _ = run_device(Wpu(t), path.read_bytes(), w, max_pages=32)
                outs.append((r, b"".join(buf), dict(w.calls)))
            assert outs[0] == outs[1], (prog, outs)
            assert outs[1][2].get("wasi:cli/environment.get-arguments") == 1
            dut._log.info(f"{prog} (wasip2): exit {outs[1][0]}, calls {outs[1][2]}\n"
                          f"{outs[1][1].decode()}")
            ran += 1
        assert ran, "no wasip2 program built (make wasi-progs)"
    await run_jobs([body])


@cocotb.test()
async def more_imports(dut):
    """A module with more imports than the core has capability bits (D-099): those from
    the 62nd on share one, beside bulk memory's; results as on the model, and a call
    of one that is not granted is denied."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from tests.sw import more_imports as mi
    from wpu.convert import convert
    from wpu.device import Program, Wpu
    from wpu.model import Context, TrapError
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(mi.wat()))

    def body():
        wpu = Wpu(t)
        for granted in (set(range(mi.N)), set(range(mi.N)) - {63}, set(range(61))):
            fs = {i: mi.host(i) for i in granted}
            ctx, p = Context(img, imports=fs, max_pages=1), Program(wpu, img, imports=fs, max_pages=1)
            for name, args in (("one", [1 << 40]), ("run", [])):
                out = []
                for call in (lambda: ctx.invoke(name, args), lambda: p.invoke(name, *args)):
                    try:
                        out.append(list(call()))
                    except TrapError as e:
                        out.append(e.code.name)
                assert out[0] == out[1], (name, out)
                dut._log.info(f"more_imports: {len(granted)} granted, {name}: {out[0]}")
            p.close()
    await run_jobs([body])


async def _wasi_p3(dut, which: str):
    """WASI 0.3 programs (R3 step C) on the core: the async ABI's cases (p3_cases.py), and
    those with async calls between programs (p3_compose.py), end and print as on the model, which Wasmtime confirms (tests/sw/test_wasi3.py). The
    task's storage is a global of the core; every context is free afterwards."""
    from tests.common.simcore import run_jobs
    sys.path.insert(0, str(ROOT / "tests" / "sw"))
    import p3_cases
    cases = __import__(which)
    from wpu import compose
    from wpu.device import Wpu
    from wpu.model import TrapError
    from wpu.wasi2 import AbiTrap, Wasi2
    t, _ = await _setup(dut)

    def body():
        wpu = Wpu(t)
        for name in cases.NAMES:
            data, out = cases.build(name), []
            for make in (compose.model, lambda d, w, **k: compose.device(wpu, d, w, **k)):
                said: list = []
                r = make(data, Wasi2(stdout=said.append), max_pages=1)
                try:
                    with p3_cases.own_clock():
                        end = r.run()
                except (TrapError, AbiTrap):
                    end = "trap"
                out.append((end, b"".join(said)))
            r.close()
            assert not any(d.allocated for d in wpu.contexts), "a context is not free"
            assert out[0] == out[1], (name, out)
            dut._log.info(f"wasi_p3 {name}: {end}, {len(out[1][1])} bytes, as on the model")
    await run_jobs([body])


@cocotb.test()
async def wasi_p3(dut):
    await _wasi_p3(dut, "p3_cases")


@cocotb.test()
async def wasi_p3_calls(dut):
    await _wasi_p3(dut, "p3_compose")


@cocotb.test()
async def compositions(dut):
    """Compositions (R3 step B, D-098), each program in a context of its own: over
    random types and the ABI's edges both memories are those of the model (their hash,
    which Wasmtime confirms in tests/sw/test_compose.py), resources with a destructor,
    a trap in a call; every context is free afterwards."""
    import shutil
    import tempfile
    from tests.common.simcore import run_jobs
    from tests.sw import compose_cases as cc
    from wpu import compose
    from wpu.device import Wpu
    from wpu.model import TrapError
    from wpu.wasi2 import Wasi2
    t, _ = await _setup(dut)
    assert shutil.which("wasm-tools"), "compositions are built by wasm-tools"
    src = (ROOT / "tests" / "sw" / "compose_resource.wat").read_text()

    def wat(text):
        return subprocess.run(["wasm-tools", "parse", "-"], input=text.encode(), check=True,
                              capture_output=True).stdout

    def body():
        wpu = Wpu(t)
        ran = calls = 0

        def both(data):
            nonlocal ran, calls
            out = []
            for make in (compose.model, lambda d, w, **k: compose.device(wpu, d, w, **k)):
                r = make(data, Wasi2(), max_pages=1)
                try:
                    end = r.run()
                except TrapError as e:
                    end = e.code.name
                out.append((end, r.calls, [[h and h[1] for h in p.w.handles] for p in r.parts]))
            r.close()
            assert not any(d.allocated for d in wpu.contexts), "a context is not free"
            assert out[0] == out[1], out
            ran, calls = ran + 1, calls + r.calls
            return end
        # resources: as they should be; WASI's, lent and given; a handle given away; a
        # trap in the callee
        with tempfile.TemporaryDirectory(dir=RUN) as d:
            assert both(cc.stream(Path(d))) == 0
        assert both(wat(src)) == 0
        for old, new in (("(call $drop (local.get $b))", "(call $drop (local.get $a))"),
                         ("(call $drop (local.get $h)) (local.get $r)", "unreachable")):
            assert src.count(old) == 1
            end = both(wat(src.replace(old, new)))
            assert end == "UNREACHABLE", end
            dut._log.info(f"compositions: trap {end}")
        for seed in range(-len(cc.EDGES), 4):
            ty = cc.EDGES[seed] if seed < 0 else cc.random_type(random.Random(seed))
            with tempfile.TemporaryDirectory(dir=RUN) as d:
                m = compose.model(cc.build(ty, seed, Path(d)), Wasi2(), max_pages=1)
                assert m.run() == 1
                want = int.from_bytes(m.parts[-1].mem.read(0, 4), "little")
                assert both(cc.build(ty, seed, Path(d), want)) == 0, (seed, ty)
            dut._log.info(f"compositions: type {seed}, {calls} calls")
        dut._log.info(f"compositions: {ran} as on the model, {calls} calls between programs")
    await run_jobs([body])


@cocotb.test()
async def threads(dut):
    """Threads (R2, D-076..D-078): wasi-threads programs on several contexts, served by
    the manager's loop (wpu.threads.DeviceThreads): spawn, wait and notify in the
    core, timed waits and memory.grow in the manager. The model then replays the
    interleaving the core ran, from the commit log (wpu.threads.Replay): every
    instruction must match, then the memory, the output and the exit status."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from tests.sw.test_threads import GROW, SPAWN3, TIMED, TIMED_NOTIFY, WAKE
    from wpu.device import Wpu
    from wpu.threads import Deadlock, DeviceThreads, Replay
    from wpu.wasi import Wasi
    t, demux = await _setup(dut)
    if demux.f:
        demux.f.close()                 # the replay reads the log whole

    def make(buf, args):
        return Wasi(args=args, env={"USER": "wpu"}, stdout=buf.append, stderr=buf.append,
                    clock=lambda: 1_800_000_000 * 10**9, random=lambda n: bytes(n))

    def u32s(mem, addr, n):
        return [int.from_bytes(mem[addr + 4 * i:addr + 4 * i + 4], "little")
                for i in range(n)]

    def one(name, wasm, args=("t",), **kw):
        pos = TRACE.stat().st_size
        out: list = []
        run = DeviceThreads(Wpu(t), wasm, make(out, list(args)), **kw)
        code = run.run()
        lines = [x for x in TRACE.read_bytes()[pos:].decode().splitlines()
                 if x.startswith("@")]
        mout: list = []
        rp = Replay(run, make(mout, list(args)))
        rp.feed(lines)
        rp.finish()
        assert run.main.dev.reg("MEM") == len(rp.memory), name
        # (the log already compares every load and store; a whole read-back of a
        # large memory costs minutes of simulation)
        mem = bytes(rp.memory)
        if len(rp.memory) <= 1 << 20:
            mem = run.main.memory_read(0, len(rp.memory))
            assert mem == bytes(rp.memory), f"{name}: memory differs from the model's"
        assert b"".join(out) == b"".join(mout), name
        run.close()
        dut._log.info(f"{name}: exit {code}, {rp.lines} instructions in {rp.groups} "
                      f"slices, {len(run.spawns)} spawns, {len(run.wakes)} host wakes, "
                      f"{run.grows} grows, {run.host_notifies} host notifies")
        return code, b"".join(out), mem

    def body():
        w = wasmtime.wat2wasm
        code, _, mem = one("wake", w(WAKE), max_pages=1)
        assert code == 0 and u32s(mem, 16, 3) == [0, 0, 0] and u32s(mem, 32, 3) == [2, 1, 0]
        code, _, mem = one("timed", w(TIMED), max_pages=1)
        assert code == 0 and u32s(mem, 16, 3) == [2, 1, 2]
        code, _, mem = one("timed and untimed waiters", w(TIMED_NOTIFY), max_pages=1)
        assert code == 0 and u32s(mem, 8, 1) == [2] and u32s(mem, 16, 2) == [0, 0]
        code, _, mem = one("spawn limit", w(SPAWN3), max_threads=3, max_pages=1)
        assert code == 0 and u32s(mem, 0, 3) == [1, 2, 0xFFFF_FFFF]
        code, _, mem = one("grow", w(GROW), max_pages=4)
        assert code == 0 and len(mem) == 2 * 65536
        assert u32s(mem, 4, 1) == [2] and u32s(mem, 65536, 2) == [100, 101]
        dl = DeviceThreads(Wpu(t), w("""(module (memory 1 1 shared)
          (func (export "_start")
            (drop (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))))"""),
            make([], ["t"]), max_pages=1)
        try:
            dl.run()
            raise AssertionError("a wait nobody can end was not reported")
        except Deadlock:
            pass
        finally:
            dl.close()
        # unmodified threaded programs (make wasi-progs), if built
        def work(i):
            x = i
            for _ in range(16):
                x = (x * 6364136223846793005 + 1442695040888963407) & (1 << 64) - 1
            return x >> 40
        nt, ni = int(os.environ.get("WPU_THREADS", 3)), int(os.environ.get("WPU_ITEMS", 60))
        total = sum(work(i) for i in range(ni))
        for prog, want, pages in (
                ("pthreads", f"{nt} threads, {ni} items ({ni} by the workers): sum {total}, "
                             "correct\n", 16),
                ("threads", f"{nt} threads, {ni} items: sum {total}, correct\n", 160)):
            path = ROOT / f"build/board/wasi/{prog}.wasm"
            if not path.exists():
                dut._log.warning(f"{path} not built: skipped (make wasi-progs)")
                continue
            code, out, _ = one(prog, path.read_bytes(), [prog, str(nt), str(ni)],
                               max_pages=pages)
            assert (code, out.decode()) == (0, want), (prog, code, out)
    await run_jobs([body])


V10 = """
(module
  (memory 1 2 shared)
  (func (export "waiter") (result i32)
    (local $r i32)
    (local.set $r (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))
    (drop (i32.atomic.rmw.add (i32.const 8) (i32.const 1)))
    (local.get $r))
  (func (export "notify") (param $a i32) (param $n i32) (result i32)
    (memory.atomic.notify (local.get $a) (local.get $n)))
  ;; n compare-exchanges that fail ([16] stays 0, 1 expected)
  (func (export "cas_fail") (param $n i32) (result i32)
    (local $i i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (drop (i32.atomic.rmw.cmpxchg (i32.const 16) (i32.const 1) (i32.const 2)))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (local.get $i))
  ;; n compare-exchanges that succeed and change [20]
  (func (export "cas_ok") (param $n i32) (result i32)
    (local $i i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (drop (i32.atomic.rmw.cmpxchg (i32.const 20) (local.get $i)
                                    (i32.add (local.get $i) (i32.const 1))))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (i32.atomic.load (i32.const 20)))
  ;; n read-modify-writes that leave [24] as it is
  (func (export "or0") (param $n i32) (result i32)
    (local $i i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (drop (i32.atomic.rmw.or (i32.const 24) (i32.const 0)))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (local.get $i))
  (func (export "spin") (param $n i32) (result i32)
    (local $i i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (local.get $i))
  ;; runs until the memory has 2 pages, then uses the second
  (func (export "wait_size") (result i32)
    (block $d (loop $l
      (br_if $d (i32.eq (memory.size) (i32.const 2)))
      (br $l)))
    (i32.store (i32.const 65536) (i32.const 7))
    (i32.load (i32.const 65536)))
)
"""


@cocotb.test()
async def version10(dut):
    """VERSION 10 (R2, r2.md section 9): PARK takes a waiter out of the core's waits, only
    while a notify on its address reaches the host (the address in the filter, or its
    SWAIT bit set), and a WAITING context ignores INVOKE, STATE writes and a PARK with
    a stale GEN; the
    notify filter sends a notify on a kept wait's address to the host, and no other;
    a grow by region reaches every context on the program's memory, a running one
    too, and no other region, and never shrinks one; an atomic that leaves memory
    unchanged ends the slice (D-081), one that changes it does not."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import (CMD_HALT, CMD_INVOKE, CMD_PARK, CMD_RESUME, CTRL_YIELD, G,
                            HC_NOTIFY, PAGE, S_DONE, S_HALTED, S_HOSTCALL, S_READY,
                            S_WAITING, Program, Wpu)
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(V10))

    def until(f, what):
        for _ in range(10000):
            if f():
                return
        raise AssertionError(f"timed out waiting for {what}")

    def body():
        wpu = Wpu(t)
        assert wpu.g("NKW") == 8
        main = Program(wpu, img, ctx=0, max_pages=2)
        w = Program(wpu, img, ctx=1, mem_of=main)
        d = w.dev
        # ---- PARK
        w.start("waiter")
        until(lambda: d.state == S_WAITING, "the wait")
        gen = d.reg("GEN")
        pa = d.reg("WAIT_PA")
        assert pa == d.reg("MEM_BASE")
        d.set("STATE", S_READY)                     # ignored while WAITING
        d.set("CMD", CMD_INVOKE)                    # ignored, GEN unchanged
        d.command(CMD_PARK)                         # no filter, no SWAIT: refused
        assert d.state == S_WAITING and d.reg("GEN") == gen
        wpu.gset("KW", (pa + 4) | 1)                # another address: refused
        assert wpu.g("KW") == (pa + 4) | 1
        d.command(CMD_PARK)
        assert d.state == S_WAITING
        wpu.gset("KW", pa | 1)
        d.set("CMD", CMD_PARK | (gen + 1 & 0xFFFF) << 16)   # stale GEN: refused
        assert d.state == S_WAITING
        d.command(CMD_PARK)
        assert d.state == S_HALTED and d.reg("WAIT_PA") == pa and d.reg("WAIT_INFO") & 1 == 0
        d.command(CMD_PARK)                         # not WAITING: nothing
        assert d.state == S_HALTED
        # the filter: a notify on a kept address stops to the host (the core has no
        # waiter there now) ...
        md = main.dev

        def host_notify(addr, result):
            main.start("notify", addr, 1)
            assert t.wait_stop(md.index, 1.0) and md.state == S_HOSTCALL
            assert md.reg("HC_KIND") == HC_NOTIFY and md.reg("WAIT_PA") == pa + addr
            assert md.reg("WAIT_INFO") >> 8 & 31 == 0
            md.wr64(md.STACK, md.reg("SP"), result)
            md.command(CMD_RESUME)
            assert main.wait().values == (result,)
        host_notify(0, 1)                           # the manager woke the parked one
        # ... and on another it does not
        wpu.gset("KW", (pa + 4) | 1)
        assert main.invoke("notify", 0, 1) == [0]
        host_notify(4, 0)
        wpu.gset("KW", 0)
        assert main.invoke("notify", 4, 1) == [0]
        # the parked thread continues after its wait (result 0)
        d.command(CMD_RESUME)
        assert w.wait().values == (0,)
        assert int.from_bytes(main.memory_read(8, 4), "little") == 1
        # PARK with the waiter's SWAIT bit set (the manager's fallback, any address)
        w.start("waiter")
        until(lambda: d.state == S_WAITING, "the wait")
        wpu.gset("SWAIT", 1 << d.index)
        d.command(CMD_PARK)
        assert d.state == S_HALTED
        wpu.gset("SWAIT", 0)
        d.command(CMD_RESUME)
        assert w.wait().values == (0,)
        # ---- grow by region: a running context sees it; another region does not
        other = Program(wpu, img, ctx=2, max_pages=2)
        w.start("wait_size")
        until(lambda: d.retired > 50, "the size loop")
        md.set("GROW", 2 * PAGE)
        assert w.wait().values == (7,)
        assert md.reg("MEM") == d.reg("MEM") == 2 * PAGE
        assert other.dev.reg("MEM") == PAGE
        md.set("GROW", PAGE)                        # never smaller
        assert md.reg("MEM") == d.reg("MEM") == 2 * PAGE
        other.close()
        # ---- D-081: an atomic that leaves memory unchanged ends the slice
        wpu.gset("QUANTUM", 64)
        spinner = Program(wpu, img, ctx=3)
        n = 100

        def switches(fn):
            spinner.start("spin", 1 << 30, fuel=1 << 20, ctrl=CTRL_YIELD)
            s0 = wpu.g("SWITCHES")
            r = main.invoke(fn, n)
            s = wpu.g("SWITCHES") - s0
            spinner.dev.set("CMD", CMD_HALT)
            assert t.wait_stop(spinner.dev.index, 1.0)
            return r, s
        r, s_fail = switches("cas_fail")
        assert r == [n] and s_fail >= 2 * n - 4, s_fail
        r, s_or = switches("or0")
        assert r == [n] and s_or >= 2 * n - 4, s_or
        # (about 15 instructions an iteration: two switches per quantum of 64)
        r, s_ok = switches("cas_ok")
        assert r == [n] and s_ok < n, s_ok
        spinner.close()
        w.close()
        main.close()
        _fence_clear(wpu)
        return s_fail, s_or, s_ok
    s_fail, s_or, s_ok = (await run_jobs([body]))[0]
    dut._log.info(f"version10: switches over {100} atomics beside a spinner (QUANTUM 64): "
                  f"failed cmpxchg {s_fail}, rmw.or 0 {s_or}, cmpxchg that writes {s_ok}")


V11 = """
(module
  (import "env" "h" (func $h (param i32) (result i32)))
  (memory 1 1)
  (func (export "spin") (param $n i32) (result i32)
    (local $i i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (local.get $i))
  ;; a load and a store a line apart, over the whole page: misses after each switch
  (func (export "touch") (param $n i32) (result i32)
    (local $i i32) (local $a i32)
    (block $d (loop $l
      (br_if $d (i32.ge_u (local.get $i) (local.get $n)))
      (local.set $a (i32.and (i32.mul (local.get $i) (i32.const 64)) (i32.const 0xFFC0)))
      (i32.store (local.get $a) (i32.add (i32.load (local.get $a)) (i32.const 1)))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br $l)))
    (local.get $i))
  (func (export "call") (param $x i32) (result i32)
    (i32.add (call $h (local.get $x)) (i32.const 1)))
)
"""


async def _slot_monitor(dut, stop: list, out: dict):
    """Every cycle while slots run: a context in the core while a domain runs is of
    that domain, and the fill moves only shortly after a cycle its domain could run.
    Per slot: its domain, the grid offset it started at (sl_t), the cycles to its first
    load, to the pad, to the core empty, and the switch (pad to caches idle)."""
    from cocotb.triggers import ReadOnly
    c = dut.u_core
    nctx = PARAMS["NCTX"]
    dom = [c.dom_b[i] for i in range(nctx)]
    fx_len = [c.fx_len[i] for i in range(nctx)]          # each context's fill
    fx_dom = [c.fx_dom[i] for i in range(nctx)]
    mc_cs, ic_cs = c.u_mem.cs, c.u_code.cs           # C_INIT 0: an invalidate's walk
    slots, viol = [], []
    n, prev_run, prev_flushed, prev_mcs = 0, 0, 0, 1
    last_fill_ok, prev_f = [-1 << 30] * nctx, [0] * nctx
    rec = None
    while not stop[0]:
        await RisingEdge(dut.clk)
        await ReadOnly()
        n += 1
        if not int(c.sl_on.value):
            prev_run = 0
            continue
        run, t, runw = int(c.sl_run.value), int(c.sl_t.value), int(c.sl_runw.value)
        go = run and t < runw
        loaded, cur, sdom = int(c.loaded.value), int(c.cur.value), int(c.sl_dom.value)
        flushed = int(c.sl_flushed.value)
        mcs = int(mc_cs.value)
        if go and mcs == 0 and prev_mcs != 0:
            out["walks"] = out.get("walks", 0) + 1
        prev_mcs = mcs
        if loaded and go and int(dom[cur].value) != sdom:
            viol.append(f"cycle {n}: context {cur} of domain {int(dom[cur].value)} in "
                        f"domain {sdom}'s slot")
        for i in range(nctx):
            f_len, f_dom = int(fx_len[i].value), int(fx_dom[i].value)
            if go and f_len and f_dom == sdom:
                last_fill_ok[i] = n
            if f_len < prev_f[i] and n - last_fill_ok[i] > 16:
                viol.append(f"cycle {n}: context {i}'s fill (domain {f_dom}) moved in domain "
                            f"{sdom}'s slot")
            prev_f[i] = f_len
        if run and not prev_run:
            rec = dict(dom=sdom, start=n, t=t, load=None, pad=None, empty=None, switch=None,
                       mc=False, ic=False, phase=out.get("phase"))
            slots.append(rec)
        if rec is not None:
            k = n - rec["start"]
            if loaded and rec["load"] is None and rec["pad"] is None:
                rec["load"] = k
            if not go and rec["pad"] is None and run == 0:
                rec["pad"] = k
            if rec["pad"] is not None and rec["empty"] is None and not loaded:
                rec["empty"] = k - rec["pad"]
            if rec["pad"] is not None and rec["switch"] is None:
                rec["mc"] |= int(mc_cs.value) == 0
                rec["ic"] |= int(ic_cs.value) == 0
            if flushed and not prev_flushed and rec["pad"] is not None:
                rec["switch"] = k - rec["pad"]
        prev_run, prev_flushed = run, flushed
    out["slots"], out["viol"], out["cycles"] = slots, viol, n


@cocotb.test()
async def version11(dut):
    """VERSION 11 (D-089): slots and domains in the core. Only the slot's domain runs;
    each slot starts on its grid cycle and its domain's first context is loaded the
    same number of cycles after, whatever the other domain did before (computed, missed
    and stored over its memory, idled or was halted): the switch (the context leaves,
    both caches emptied, DDR current) fits in the pad. A fill runs only in its domain's
    slots and holds up nothing else; HALT stops a context out of the core at once (back
    to HOSTCALL if its host call has not completed); a FILL while one runs is ignored."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import (CMD_FILL, CMD_HALT, CMD_RESUME, M32, PAGE, S_HALTED,
                            S_HOSTCALL, S_RUNNING, Program, Wpu)
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(V11))
    L, P = 6000, 1500                        # cycles a slot, of them the pad
    stop, mon = [False], {}
    task = cocotb.start_soon(_slot_monitor(dut, stop, mon))

    def body():
        wpu = Wpu(t)
        assert wpu.g("VERSION") >= 11
        h = {"env.h": lambda a: [a[0] * 2 & M32]}
        A = Program(wpu, img, ctx=0, imports=h)
        B = Program(wpu, img, ctx=1, imports=h)
        C = Program(wpu, img, ctx=2, imports=h)
        A.dev.set("DOM", 1)
        B.dev.set("DOM", 2)
        C.dev.set("DOM", 2)
        assert (A.dev.reg("DOM"), B.dev.reg("DOM"), C.dev.reg("DOM")) == (1, 2, 2)
        wpu.gset("SLOT_LEN", L)
        wpu.gset("SLOT_PAD", P)
        wpu.gset("SCHED_N", 2)
        wpu.gset("SCHED0", 1 | 2 << 4)
        assert (wpu.g("SLOT_LEN"), wpu.g("SLOT_PAD"), wpu.g("SCHED_N"), wpu.g("SCHED0")) == \
            (L, P, 2, 0x21)

        def slot():
            s = wpu.g("SLOTS")
            return s >> 4 & 15, s >> 1 & 1

        def at():
            return wpu.g("SLOT_AT_LO")

        def slots(k):                        # wait for k more slots to start
            a = at()
            for _ in range(k):
                for _ in range(100000):
                    if at() != a:
                        a = at()
                        break
                else:
                    raise AssertionError("no slot started")

        def in_slot(d, margin=1500):         # well inside a run window of domain d
            for _ in range(200000):
                dd, go = slot()
                if dd == d and go and (at() + L - P - wpu.cycles) & M32 > margin:
                    return
            raise AssertionError(f"domain {d}'s slot never came")

        wpu.gset("SLOTS", 1)
        A.start("spin", 1 << 30)
        B.start("touch", 1 << 30)
        mon["phase"] = "beside touch"
        slots(8)
        # ---- HALT out of the core: at once, in the other domain's slot
        in_slot(1)
        B.dev.set("CMD", CMD_HALT)
        assert B.dev.state == S_HALTED and B.dev.reg("DBG") & 15 == 4
        mon["phase"] = "beside nothing"
        slots(6)
        # ---- fills: one per context, each only in its domain's slots (the monitor
        # checks every cycle); a second FILL while the context's own runs is ignored;
        # nothing waits for a fill
        in_slot(1)
        assert B.memory_read(0, 4) != b"\0\0\0\0"       # touch wrote there
        C.memory_write(0, b"\x01\x02\x03\x04")
        A.memory_write(PAGE - 8, b"\x05\x06\x07\x08\x09\x0a\x0b\x0c")
        B.dev.set("FILL_ADDR", 0)
        B.dev.set("FILL_LEN", PAGE)
        B.dev.set("CMD", CMD_FILL)                       # domain 2: not in this slot
        B.dev.set("FILL_LEN", 8)
        B.dev.set("CMD", CMD_FILL)                       # its own runs: ignored
        mon["phase"] = ""                                # (A halted: not counted)
        A.dev.set("CMD", CMD_HALT)                       # (a FILL needs it stopped:
        for _ in range(100):                             # in the core, after its
            if A.dev.state == S_HALTED:                  # instruction)
                break
        assert A.dev.state == S_HALTED
        A.dev.set("FILL_ADDR", PAGE - 4)
        A.dev.set("FILL_LEN", 4)
        A.dev.set("CMD", CMD_FILL)                       # domain 1: now, beside B's
        A.dev.rd(A.dev.STACK)                            # a pool read does not wait
        assert B.dev.reg("FILL_LEFT") == PAGE
        wpu.fill_wait()                                  # B's in domain 2's slot
        A.dev.command(CMD_RESUME)
        slots(1)
        mon["phase"] = "beside nothing"
        assert B.memory_read(0, 16) == bytes(16)
        assert C.memory_read(0, 4) == b"\x01\x02\x03\x04"
        assert A.memory_read(PAGE - 8, 8) == b"\x05\x06\x07\x08" + bytes(4)
        # ---- MCACHE with bit 1: invalidates only in the given domain's run window
        # (the switch empties the caches anyway); the monitor counts the walks
        in_slot(1)
        w0 = mon.get("walks", 0)
        wpu.gset("MCACHE", 1 | 2 | 2 << 4)               # domain 2: not now
        A.dev.rd(A.dev.STACK)
        assert mon.get("walks", 0) == w0
        wpu.gset("MCACHE", 1 | 2 | 1 << 4)               # domain 1: now
        A.dev.rd(A.dev.STACK)
        assert mon.get("walks", 0) == w0 + 1
        # ---- a host call resumed in the other domain's slot, then halted: HOSTCALL
        in_slot(1)
        B.dev.command(CMD_RESUME)                        # touch goes on
        B.dev.set("CMD", CMD_HALT)                       # (not loaded: domain 1's slot)
        assert B.dev.state == S_HALTED
        B.start("call", 5)
        assert t.wait_stop(B.dev.index, 1.0) and B.dev.state == S_HOSTCALL
        assert B.dev.reg("DBG") == 0                     # a host call proper (it was 4)
        in_slot(1)
        B.dev._hostcall()
        B.dev.command(CMD_RESUME)
        assert B.dev.state == S_RUNNING
        B.dev.set("CMD", CMD_HALT)
        assert B.dev.state == S_HOSTCALL                 # answered: DBG HALT tells the
        assert B.dev.reg("DBG") & 15 == 4                # manager not to answer it again
        B.dev.command(CMD_RESUME)                        # its results are still there
        assert B.wait().values == (11,)
        mon["phase"] = "beside spin"
        C.start("spin", 1 << 30)
        slots(6)
        late, sw_max = wpu.g("SLOT_LATE"), wpu.g("SW_MAX")
        # ---- slots off: both domains share the core again
        wpu.gset("SLOTS", 0)
        for p in (A, C):
            p.dev.set("CMD", CMD_HALT)
            assert t.wait_stop(p.dev.index, 1.0) and p.dev.state == S_HALTED
        assert B.invoke("spin", 100) == [100]
        for p in (A, B, C):
            p.close()
        _fence_clear(wpu)
        return late, sw_max
    late, sw_max = (await run_jobs([body]))[0]
    stop[0] = True
    await task
    slots, viol = mon["slots"], mon["viol"]
    assert not viol, viol[:5]
    assert late == 0, f"{late} slots started late"
    assert 0 < sw_max < P, sw_max
    done = [s for s in slots[1:] if s["switch"] is not None]
    assert len(done) >= 15, len(slots)
    # every switch emptied both caches
    assert all(s["mc"] and s["ic"] for s in done), [s for s in done if not (s["mc"] and s["ic"])][:3]
    # every slot but the first starts on its grid's first cycle (sl_t 1 once it runs)
    assert {s["t"] for s in slots[1:]} == {1}, {s["t"] for s in slots[1:]}
    # domain 1's first context loads at the same cycle of its slot whatever domain 2
    # did in the slot before (slots that started after both programs had)
    loads = {s["load"] for s in slots if s["dom"] == 1 and s["phase"]}
    assert len(loads) == 1, loads
    by = {}
    for s in done:
        by.setdefault((s["phase"], s["dom"]), []).append(s["switch"])
    dut._log.info(f"version11: {len(slots)} slots of {L} cycles (pad {P}); domain 1 loads "
                  f"{loads.pop()} cycles into its slot every time; switches (cycles, pad "
                  f"start to caches idle) by phase and domain: "
                  + "; ".join(f"{k[0] or 'fills'} d{k[1]} {min(v)}..{max(v)}" for k, v in sorted(by.items()))
                  + f"; SW_MAX {sw_max}; {mon['cycles']} cycles watched")


@cocotb.test()
async def version12(dut):
    """VERSION 12 (D-093). The save engine: a context stopped in a host call, with
    values live on its stack and call stack, in a global and in its table, is saved
    by CMD_SAVE into its image in DDR (the regions one after the other, as many slots
    as its registers say) and loaded by CMD_LOAD into another context whose regions
    lie elsewhere; the call is answered there and the run matches an unswapped one.
    The engine refuses a context that is RUNNING and an image past the code area, and
    the context is busy while it copies (formal: P10). Then PORT_DOM: with slots
    on, a host access to linear memory outside the domain's run window is dropped and
    flagged; inside it, it lands."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import (CMD_LOAD, CMD_RESUME, CMD_SAVE, MEM, S_DONE, S_HOSTCALL,
                            S_READY, VERSION, Program, Wpu)
    t, _ = await _setup(dut)
    img = convert(wasmtime.wat2wasm(SWAP_WAT))
    h = {"env.h": lambda a: [a[0] * a[1] + 1]}
    want = 5 * 1000 + (5 * 3 + 1 + 12) + 5 + 105
    kept = ("PC", "FP", "NLOC", "SP", "CSP", "RET_LO", "RET_HI", "SIG_LO", "SIG_HI",
            "CYC_LO", "CYC_HI", "TABLE_LEN", "HC_KIND", "HC_IDX", "HC_NARGS", "HC_NRES")

    def body():
        wpu = Wpu(t)
        assert wpu.g("VERSION") == VERSION
        ref = Program(wpu, img, imports=dict(h), ctx=3)
        assert ref.invoke("f", 5) == [want]
        ref_sig, ref_ret = ref.dev.reg64("SIG"), ref.dev.reg64("RET")

        p = Program(wpu, img, imports=dict(h), ctx=2)
        q = Program(wpu, img, imports=dict(h), ctx=6)
        d, e = p.dev, q.dev
        assert d.reg("STACK_BASE") != e.reg("STACK_BASE"), "the regions must differ"
        im = wpu.pools["MEM_MAX"].alloc(4096)
        d.set("IMG", im + 5)
        assert d.reg("IMG") == im, "IMG is 8-byte aligned"
        p.start("f", 5)
        assert t.wait_stop(2, 1.0) and d.state == S_HOSTCALL
        regs = {k: d.reg(k) for k in kept}
        sp, nargs, csp = regs["SP"], regs["HC_NARGS"], regs["CSP"]
        ng, nt = d.reg("N_GLOBALS"), regs["TABLE_LEN"]
        stack = d.rd64_block(d.STACK, sp + nargs)
        cstack = d.rd64_block(d.CSTACK, csp)
        glob = d.rd64_block(d.GLOBALS, ng)
        table = d.rd64_block(d.TABLE, nt)
        assert stack[sp:sp + nargs] == [5, 3]
        n = len(stack) + len(cstack) + len(glob) + len(table)
        # an image that would reach past the code area: refused
        top = wpu.caps["MEM_MAX"]
        c0 = wpu.g("ENGINE") >> 16
        d.set("IMG", top - 8 * n + 8)
        d.set("CMD", CMD_SAVE)
        assert wpu.g("ENGINE") == c0 << 16, "refused: not busy, no copy counted"
        # the save (the context's registers are not written while it copies: the
        # formal proof's p10_desc and h_ctx_busy, not this test)
        d.set("IMG", im)
        d.set("CMD", CMD_SAVE)
        for _ in range(1000):
            if wpu.g("ENGINE") & 1 == 0:
                break
        else:
            raise AssertionError("the save does not end")
        assert wpu.g("ENGINE") >> 16 == c0 + 1, "one copy counted"
        image = d.rd64_block(MEM + im, n)
        assert image == stack + cstack + glob + table, "the image is the regions, in order"
        # the old context is someone else's now
        d.set("STATE", S_READY)
        d.wr64_block(d.STACK, [0xDEAD] * (sp + nargs))
        d.wr64_block(d.CSTACK, [0] * csp)
        # registers into context 6, then its regions by the engine
        e.set("CODE_BASE", d.reg("CODE_BASE")); e.set("CODE_LEN", d.reg("CODE_LEN"))
        e.set("MEM_BASE", d.reg("MEM_BASE")); e.set("MEM", d.reg("MEM"))
        e.wr64_block(e.STACK, [0x5A5A] * (sp + nargs))
        e.wr64_block(e.GLOBALS, [0] * ng)
        for k in kept:
            e.set(k, regs[k])
        e.set("IMG", im)
        e.set("CMD", CMD_LOAD)
        for _ in range(1000):
            if wpu.g("ENGINE") & 1 == 0:
                break
        else:
            raise AssertionError("the load does not end")
        assert e.rd64_block(e.STACK, sp + nargs) == stack
        assert e.rd64_block(e.CSTACK, csp) == cstack
        assert e.rd64_block(e.GLOBALS, ng) == glob
        assert e.rd64_block(e.TABLE, nt) == table
        e.set("STATE", S_HOSTCALL)
        e.wr64(e.STACK, sp, 5 * 3 + 1)
        e.gen = e.reg("GEN")
        e.command(CMD_RESUME)
        assert t.wait_stop(6, 1.0) and e.state == S_DONE, e.state
        assert e.rd64(e.STACK, 0) == want
        assert (e.reg64("SIG"), e.reg64("RET")) == (ref_sig, ref_ret), "not the same execution"
        assert wpu.g("ICACHE") >> 16 == 0 and wpu.g("MCACHE") >> 16 == 0, "AXI errors"
        _fence_clear(wpu)

        # the host writes other contexts' pools while the engine copies (a host call's
        # result, a swap of another program's): every write lands as written, whatever
        # pool the engine is at, and the copy is right
        o = Program(wpu, img, imports=dict(h), ctx=1).dev
        rng, writes = random.Random(12), 0
        pools = ((o.STACK, 8), (o.CSTACK, 8), (o.GLOBALS, o.reg("N_GLOBALS")), (o.TABLE, o.reg("TABLE_LEN")))
        d.set("STATE", S_READY)
        for k in kept:
            d.set(k, regs[k])
        d.set("IMG", im)
        for rnd in range(24):
            load = rnd % 2 == 1
            d.set("CMD", CMD_LOAD if load else CMD_SAVE)
            busy = True
            while busy:
                base, m = pools[rng.randrange(4)]
                at, v = base + 4 * rng.randrange(2 * m), rng.getrandbits(32)
                t.write(at, v)
                busy = wpu.g("ENGINE") & 1
                got = t.read(at)
                assert got == v, f"a host write beside the engine: {got:#x}, not {v:#x} (round {rnd})"
                writes += 1
            if load:
                assert d.rd64_block(d.STACK, sp + nargs) == stack2, "the load beside the host's writes"
            else:
                stack2 = d.rd64_block(d.STACK, sp + nargs)
                assert d.rd64_block(MEM + im, len(stack2)) == stack2, "the save beside the host's writes"
        dut._log.info(f"version12: {writes} host writes beside the engine")

        # PORT_DOM: slots on, one domain (1) in a long window
        a = im + 64
        t.write(MEM + a, 0x11111111)
        wpu.gset("SLOT_LEN", 200000)
        wpu.gset("SLOT_PAD", 2000)
        wpu.gset("SCHED_N", 1)
        wpu.gset("SCHED0", 1)
        wpu.gset("SLOTS", 1)
        for _ in range(1000):
            if wpu.g("SLOTS") & 2:
                break
        else:
            raise AssertionError("domain 1 does not run")
        wpu.gset("PORT_DOM", 2)
        assert wpu.g("PORT_DOM") == 2
        t.write(MEM + a, 0x22222222)            # another domain's window: dropped
        assert t.read(MEM + a) == 0
        assert wpu.g("PORT_DOM") == 2 | 1 << 8, "the miss is flagged"
        wpu.gset("PORT_DOM", 1)
        assert wpu.g("PORT_DOM") == 1, "a write clears the flag"
        t.write(MEM + a, 0x33333333)            # its own window: lands
        assert t.read(MEM + a) == 0x33333333 and wpu.g("PORT_DOM") == 1
        wpu.gset("PORT_DOM", 0)
        wpu.gset("SLOTS", 0)
        t.write(MEM + a, 0x44444444)
        assert t.read(MEM + a) == 0x44444444
        dut._log.info(f"version12: image of {n} slots saved and loaded; PORT_DOM drops and lands")

        # the pad's tail: copies that go on over many pads (the context's domain has no
        # slot, so they run in the pads only), beside host accesses to DDR at any time and
        # alone (a host access that waits holds the engine too); still every slot starts
        # on its grid cycle
        lim = d.reg("STACK_LIM")
        big = wpu.pools["MEM_MAX"].alloc(8 * lim + 4096)
        val = [rng.getrandbits(64) for _ in range(lim)]
        d.wr64_block(d.STACK, val)
        for k, v in (("SP", lim), ("CSP", 0), ("HC_NARGS", 0), ("HC_NRES", 0), ("IMG", big), ("DOM", 3)):
            d.set(k, v)
        wpu.gset("SLOT_LEN", 4000)
        wpu.gset("SLOT_PAD", 3000)
        wpu.gset("SCHED_N", 2)
        wpu.gset("SCHED0", 1 | 2 << 4)
        wpu.gset("SLOTS", 1)
        for beside in (True, False):
            wpu.gset("SLOT_LATE", 0)
            at, seen, c0 = wpu.g("SLOT_AT_LO"), 0, wpu.g("ENGINE") >> 16
            while seen < 60:
                if not wpu.g("ENGINE") & 1:
                    d.set("CMD", CMD_SAVE)
                if beside:
                    t.read(MEM + a + 64 * rng.randrange(16))
                    t.write(MEM + a + 64 * rng.randrange(16), seen)
                now = wpu.g("SLOT_AT_LO")
                seen, at = seen + (now != at), now
            late, copies = wpu.g("SLOT_LATE"), (wpu.g("ENGINE") >> 16) - c0
            what = "host accesses and copies" if beside else "copies alone"
            dut._log.info(f"version12: {seen} slots beside {what} ({copies} of {lim} slots), {late} late")
            assert copies > 0
            assert late == 0, f"{late} slots started late beside {what}"
        wpu.gset("SLOTS", 0)
        for _ in range(100000):
            if not wpu.g("ENGINE") & 1:
                break
        assert d.rd64_block(MEM + big, lim) == val, "the copy over many pads"
    await run_jobs([body])


# three programs that call each other (gates: D-105): the first imports the second's
# functions, the second the third's
_SUM = " ".join(f"(param i{64 if k % 3 else 32})" for k in range(15))
GATE_WAT = {
    "c": """(module (memory 1) (global $n (mut i32) (i32.const 0))
        (func (export "scale") (param i32) (result i32)
          (global.set $n (i32.add (global.get $n) (i32.const 1)))
          (i32.store (i32.const 8) (i32.add (i32.load (i32.const 8)) (local.get 0)))
          (i32.xor (i32.mul (local.get 0) (i32.const 7)) (i32.load (i32.const 8)))))""",
    "b": f"""(module (import "c" "scale" (func $scale (param i32) (result i32)))
        (import "env" "h" (func $h (param i32) (result i32)))
        (memory 1 4)
        (func $l0 (param i32 i32 i32) (unreachable)) (func $l1 (param i32 i32 i32) (unreachable))   ;; LENT_COPY
        (func (export "join") (param i32 i32 i32 i32) (result i64) (local i64 i32)
          (call $l0 (i32.add (i32.const 1000) (i32.and (local.get 1) (i32.const 7))) (i32.const 0) (local.get 1))
          (call $l1 (i32.const 2048) (i32.const 0) (i32.shl (local.get 3) (i32.const 3)))
          (call $l0 (i32.const 3001) (i32.shr_u (local.get 1) (i32.const 1))
                    (i32.sub (local.get 1) (i32.shr_u (local.get 1) (i32.const 1))))
          (local.set 5 (i32.const 992))
          (loop $l
            (local.set 4 (i64.add (i64.mul (local.get 4) (i64.const 0x100000001B3)) (i64.load (local.get 5))))
            (br_if $l (i32.lt_u (local.tee 5 (i32.add (local.get 5) (i32.const 8))) (i32.const 3200))))
          (local.get 4))
        (func (export "over") (param i32 i32) (result i32)
          (call $l0 (i32.const 0) (i32.const 1) (local.get 1)) (i32.const 1))
        (func (export "add") (param i64 i64) (result i64) (local i64 i64)
          (i64.store (i32.const 32) (local.get 0))
          (local.set 2 (i64.add (i64.load (i32.const 32)) (local.get 1)))
          (i64.add (local.get 2) (local.get 3)))
        (func (export "none") (i32.store (i32.const 0) (i32.add (i32.load (i32.const 0)) (i32.const 1))))
        (func (export "count") (result i32) (i32.load (i32.const 0)))
        (func (export "sum") {_SUM} (result i64)
          (i64.add (i64.extend_i32_u (local.get 0))
            {" ".join("(i64.sub (local.get %d)" % k if k % 3 else "(i64.sub (i64.extend_i32_u (local.get %d))" % k
                      for k in range(1, 14))} (local.get 14) {")" * 13}))
        (func (export "via") (param i32) (result i32)
          (i32.add (call $scale (local.get 0)) (call $scale (i32.const 3))))
        (func (export "host") (param i32) (result i32)
          (i32.add (call $h (local.get 0)) (i32.const 1)))
        (func (export "spin") (param i32) (result i32)
          (loop $l (br_if $l (local.tee 0 (i32.sub (local.get 0) (i32.const 1))))) (i32.const 77))
        (func (export "grow") (param i32) (result i32) (memory.grow (local.get 0)))
        (func (export "trap") (param i32) (result i32)
          (if (i32.eq (local.get 0) (i32.const 13)) (then unreachable)) (local.get 0)))""",
    "a": f"""(module
        (import "b" "add" (func $add (param i64 i64) (result i64)))
        (import "b" "none" (func $none)) (import "b" "count" (func $count (result i32)))
        (import "b" "sum" (func $sum {_SUM} (result i64)))
        (import "b" "via" (func $via (param i32) (result i32)))
        (import "b" "host" (func $host (param i32) (result i32)))
        (import "b" "spin" (func $spin (param i32) (result i32)))
        (import "b" "grow" (func $grow (param i32) (result i32)))
        (import "b" "trap" (func $trap (param i32) (result i32)))
        (import "b" "join" (func $join (param i32 i32 i32 i32) (result i64)))
        (import "b" "over" (func $over (param i32 i32) (result i32)))
        (memory 1)
        (func (export "join") (param i32) (result i64) (local i32)
          (loop $l
            (i32.store offset=64 (local.get 1) (i32.mul (i32.add (local.get 0) (local.get 1)) (i32.const 0x9E3779B1)))
            (br_if $l (i32.lt_u (local.tee 1 (i32.add (local.get 1) (i32.const 4))) (i32.const 500))))
          (call $join (i32.add (i32.const 64) (i32.and (local.get 0) (i32.const 63)))
                      (i32.and (i32.shr_u (local.get 0) (i32.const 6)) (i32.const 255))
                      (i32.add (i32.const 64) (i32.and (i32.shr_u (local.get 0) (i32.const 14)) (i32.const 63)))
                      (i32.and (i32.shr_u (local.get 0) (i32.const 20)) (i32.const 31))))
        (func (export "lend") (param i32 i32 i32 i32) (result i64)
          (call $join (local.get 0) (local.get 1) (local.get 2) (local.get 3)))
        (func (export "over") (param i32 i32) (result i32) (call $over (local.get 0) (local.get 1)))
        (func (export "add") (param i64 i64) (result i64) (i64.mul (call $add (local.get 0) (local.get 1)) (i64.const 3)))
        (func (export "sum") (param i64) (result i64) (i64.add (i64.const 5) (call $sum
          {" ".join("(i64.add (local.get 0) (i64.const %d))" % (k << 33 | k) if k % 3 else
                    "(i32.wrap_i64 (i64.mul (local.get 0) (i64.const %d)))" % (k + 3) for k in range(15))})))
        (func (export "calls") (param i32) (result i64) (local i64)
          (loop $l
            (local.set 1 (call $add (local.get 1) (i64.extend_i32_u (local.get 0))))
            (call $none)
            (local.set 1 (i64.xor (local.get 1) (i64.extend_i32_u (call $via (i32.wrap_i64 (local.get 1))))))
            (i64.store (i32.const 16) (local.get 1))
            (br_if $l (local.tee 0 (i32.sub (local.get 0) (i32.const 1)))))
          (i64.add (i64.load (i32.const 16)) (i64.extend_i32_u (call $count))))
        (func (export "mix") (param i32) (result i64) (local i64)
          (loop $l
            (local.set 1 (call $add (local.get 1) (i64.extend_i32_u (call $via (local.get 0)))))
            (local.set 1 (i64.add (local.get 1) (i64.extend_i32_u (call $host (local.get 0)))))
            (local.set 1 (i64.xor (local.get 1) (i64.extend_i32_u (call $spin (i32.const 40)))))
            (local.set 1 (i64.add (local.get 1) (i64.extend_i32_u (call $grow (i32.const 0)))))
            (br_if $l (local.tee 0 (i32.sub (local.get 0) (i32.const 1)))))
          (local.get 1))
        (func (export "host") (param i32) (result i32) (call $host (local.get 0)))
        (func (export "spin") (param i32) (result i32) (call $spin (local.get 0)))
        (func (export "trap") (param i32) (result i32) (call $trap (local.get 0))))"""}


# the windows a call lends: (the argument with its address, log2 of its length's unit)
GATE_LENDS = {"join": ((0, 0), (2, 3)), "over": ((0, 0),)}


class Gated:
    """The three programs of GATE_WAT in contexts, with a gate for each import from
    another, and beside them the same on the model. The host serves a call the core
    does not make, as the manager will: it goes on with the callee if a gate had
    entered it, else it calls the export; then it opens the callee again."""

    def __init__(self, wpu, demux, ctx=(0, 1, 2), dom=None, tags=(0x1234, 0x8001, 0x7FFF)):
        import wasmtime
        from wpu.convert import Converter
        from wpu.device import Program
        from wpu.model import Context
        self.wpu, self.demux = wpu, demux
        self.p, self.m, self.lines, self.served = {}, {}, {}, {}
        self.tag = dict(zip("abc", tags))
        self.halted = 0
        for c in ctx:
            demux.take(c)
        for name, c in reversed(list(zip("abc", ctx))):
            img = Converter(wasmtime.wat2wasm(GATE_WAT[name]),
                            lents={2: 0, 3: 1} if name == "b" else None).run()
            called = {im.wasm_index: (im.module, im.name) for im in img.imports if im.module in "abc"}
            env = {im.wasm_index: lambda a: [a[0] ^ 0x55] for im in img.imports if im.module == "env"}
            dev = env | {i: self.host(name, *x) for i, x in called.items()}
            mod = env | {i: self.on_model(name, *x) for i, x in called.items()}
            self.lines[name] = []
            self.m[name] = Context(img, imports=mod, max_pages=4, sign=True, trace=self.lines[name].append)
            # (a gate for each import up to the last that has one)
            n = max(called, default=-1) + 1
            q = self.p[name] = Program(wpu, img, imports=dev, ctx=c, max_pages=4, gates=n)
            d = q.dev
            for i, (m, f) in called.items():
                self.gate(name, i, m, f)
            d.set("GATES", n)
            d.set("LINK", self.tag[name] << 16)
            if dom is not None:
                d.set("DOM", dom)
        self.open("b")
        self.open("c")

    def gate(self, name, i, to, f, **kw):
        q = self.p[to]
        entry, ft = q._func(f)
        d = self.p[name].dev
        for (at, unit), k in zip(GATE_LENDS.get(f, ()), (52, 24)):
            entry |= (unit << 4 | at + 1) << k
        g = {"valid": 1, "nargs": len(ft.params), "tag": self.tag[to], "entry": entry} | kw
        d.wr64(d.TABLE, d.reg("TABLE_LEN") + i,
               g["valid"] << 63 | g["nargs"] << 48 | g["tag"] << 32 | g["entry"])

    def open(self, name):
        from wpu.device import CMD_OPEN
        self.p[name].dev.set("CMD", CMD_OPEN)

    @staticmethod
    def lends(f, args, mem):
        """The lender of a call of f: window k as (mem, start, end)."""
        w = [(mem, args[at] & 0xFFFFFFFF, (args[at] & 0xFFFFFFFF) + ((args[at + 1] & 0xFFFFFFFF) << unit))
             for at, unit in GATE_LENDS.get(f, ())]
        return lambda k: w[k] if k < len(w) else (mem, 0, 0)

    def on_model(self, me, to, f):
        def serve(args):
            self.m[to].lender = self.lends(f, args, self.m[me].mem)
            self.m[to].lent_whole = set(self.p[to].dev.lent)
            return self.m[to].invoke(f, args)
        return serve

    def host(self, me, to, f):
        def serve(args):
            self.served[f] = self.served.get(f, 0) + 1
            q = self.p[to]
            q.dev.lender = self.lends(f, args, self.p[me].memory_read)
            if q.dev.reg("LINK") & 2:                # entered through the gate: go on
                q.dev.gen = q.dev.reg("GEN")
                q._rtypes = q._func(f)[1].results
                o = self.wait(to)
            else:
                q.start(f, *args)
                o = self.wait(to)
            if o.kind != "ok":
                raise AssertionError(o)
            self.open(to)
            return list(o.values)
        return serve

    def wait(self, name):
        from wpu.device import CMD_RESUME, S_HALTED
        while True:
            o = self.p[name].wait()
            if o.kind != "halted":
                return o
            assert self.p[name].dev.stop_state == S_HALTED
            self.halted += 1
            self.p[name].dev.command(CMD_RESUME)

    def call(self, f, *args, meanwhile=lambda: None):
        """Program a's `f` on both sides: the results, and every commit of all three."""
        self.p["a"].start(f, *args)
        meanwhile()
        o = self.wait("a")
        want = self.m["a"].invoke(f, list(args))
        assert o.kind == "ok" and list(o.values) == want, (f, args, o, want)
        self.same(f"{f}{args}")
        return o.values

    def same(self, what):
        from wpu.device import compare_traces
        for name, q in self.p.items():
            compare_traces(self.lines[name], self.demux.take(q.dev.index), f"{what}: {name}")
            self.lines[name].clear()
            assert q.dev.retired == self.m[name].retired, (what, name)


@cocotb.test()
async def gates(dut):
    """Calls the core makes itself (VERSION 13, D-105): one program enters another
    through a gate, 0 to 15 arguments, with and without a result, and a call inside a
    call; every commit of each program is the model's and the host sees none of the
    calls. Then every way a call falls back to the host: the callee shut, another tag or
    domain, no gate, another count of arguments; the callee stops in a host call, for
    memory.grow, by a trap, or halted; the caller halted. Stack limits, shared core
    time, and the cost."""
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import (CMD_HALT, CMD_INVOKE, CMD_OPEN, CMD_SAVE, S_CALLING, S_DONE, S_HOSTCALL,
                            S_READY, S_RUNNING, S_TRAPPED, Program, Trap, Wpu)
    t, demux = await _setup(dut)

    def body():
        wpu = Wpu(t)
        g = Gated(wpu, demux)
        a, b, c = (g.p[x].dev for x in "abc")
        n0 = wpu.g("CALLS")

        def break_link(g):
            """Both programs idle again, and the model's counts theirs."""
            for x in "ab":
                g.p[x].dev.set("STATE", S_READY)
                demux.take(g.p[x].dev.index)
                g.lines[x].clear()
                g.m[x].retired = g.p[x].dev.retired
            g.open("b")

        def calls():
            nonlocal n0
            n, n0 = wpu.g("CALLS") - n0, wpu.g("CALLS")
            return n
        g.call("add", 5, 1 << 40)
        assert calls() == 1 and b.reg("LINK") == 0x8001 << 16 | 1 and b.state == S_DONE
        for x in (0, 1, 0xFFFF_FFFF_FFFF_FFF0):
            g.call("sum", x)
        g.call("calls", 20)
        n = calls()
        assert n == 3 + 20 * 5 + 1 and not g.served, (n, g.served)

        # the cost: caller cycles of a loop of calls are the core's between two reads
        p, k = g.p["a"], 200
        c0 = [d.cycles for d in (a, b, c)]
        g.call("calls", k)
        cyc = sum(d.cycles - x for d, x in zip((a, b, c), c0))
        n = calls()
        dut._log.info(f"gates: {n} calls in {cyc} cycles, {cyc / n:.1f} a call with what they do")
        assert not g.served

        # lists: the callee copies them out of the caller's memory, and only them
        for x in (0, 0x0F0, 63 << 6 | 1, 0x7FF_FFFF, *(random.Random(5).getrandbits(25) for _ in range(40))):
            g.call("join", x)
        assert calls() == 44 and not g.served and not b.lent
        for args in ((65535, 1, 65528, 1), (65536, 0, 0, 0)):               # (to its end)
            g.call("lend", *args)
        # too long for the callee's memory: a trap of the callee
        g.p["a"].start("lend", 0, 65536, 0, 0)
        assert t.wait_stop(0, 1.0) and b.state == S_TRAPPED and b.reg("TRAP") == Trap.OOB_MEMORY
        break_link(g)
        calls()
        # a window that is not all in the caller's memory: the host's call
        for args in ((1, 65536, 0, 0), (0, 0, 1, 8192), (0xFFFFFFFF, 1, 0, 0), (0, 0, 0, 1 << 29), (0, 0, 8, 0xFFFFFFFF)):
            g.p["a"].start("lend", *args)
            assert t.wait_stop(0, 1.0) and a.state == S_HOSTCALL and b.reg("LINK") & 1, args
            break_link(g)
        assert calls() == 0
        # past the end of the window: a trap of the callee
        g.p["a"].start("over", 100, 10)
        assert t.wait_stop(0, 1.0) and b.state == S_TRAPPED and b.reg("TRAP") == Trap.OOB_MEMORY
        break_link(g)
        # the call is the host's, and so are its copies
        calls()
        b.set("STOP_LO", 0)
        g.served.clear(); g.call("join", 0x1234567)
        assert g.served == {"join": 1} and calls() == 0 and len(b.lent) == 3
        b.lent.clear()
        g.served.clear(); g.call("join", 0x1234567)
        assert not g.served and calls() == 1 and not b.lent

        # the caller halted at any time while its callee copies, also between the words of
        # a piece: the host does the rest of that copy, and nothing of the piece is lost
        g.call("join", 0x2A5_0000)                                          # (the caller's data)
        g.served.clear(); by_host = 0
        for i in range(160):
            def halt():
                for _ in range(100):
                    if a.state == S_CALLING:
                        break
                for _ in range(i % 80):
                    wpu.g("ID")
                a.set("CMD", CMD_HALT)
            b.lent.clear()
            g.call("lend", 64 + i % 61, 390 - i, 64 + i % 53, 40, meanwhile=halt)
            by_host += len(b.lent)
        dut._log.info(f"gates: the caller halted in 160 calls with lists: {g.served}, {by_host} copies by the host")
        assert g.served["join"] > 100 and by_host > 100
        g.served.clear(); b.lent.clear(); calls()

        # shut by any write; opened again by the host once it has served the call
        def falls(why, f, args, want, undo=lambda: None):
            g.served.clear()
            g.call(f, *args)
            assert g.served == want and calls() == 0, (why, g.served)
            undo()
            g.served.clear()
            if g.p["b"].dev.reg("LINK") & 1 == 0:
                g.open("b")
            g.call(f, *args)
            assert not g.served and calls() == 1, (why, "after", g.served)
        b.set("STOP_LO", 0)
        assert b.reg("LINK") & 1 == 0
        falls("shut", "add", (1, 2), {"add": 1})
        b.set("LINK", 0x8002 << 16); g.open("b")
        falls("another tag", "add", (3, 4), {"add": 1}, lambda: b.set("LINK", 0x8001 << 16))
        b.set("DOM", 5); g.open("b")
        falls("another domain", "add", (5, 6), {"add": 1}, lambda: b.set("DOM", 0))
        for why, kw in (("no gate", {"valid": 0}), ("another count", {"nargs": 3})):
            g.gate("a", 0, "b", "add", **kw)
            falls(why, "add", (7, 8), {"add": 1}, lambda: g.gate("a", 0, "b", "add"))
        a.set("GATES", 0)
        falls("no gates", "add", (9, 10), {"add": 1}, lambda: a.set("GATES", 11))
        # OPEN is for a context that has nothing to do; LINK's tag for one that has not either
        g.p["b"].start("host", 3)
        assert t.wait_stop(1, 1.0) and b.state == S_HOSTCALL
        b.set("CMD", CMD_OPEN)
        assert b.reg("LINK") & 1 == 0, "OPEN of a context in a host call"
        g.wait("b"); g.m["b"].invoke("host", [3]); g.same("b alone")
        g.open("b")

        # the callee stops for the host: the caller's call is the host's from there
        for f, x in (("host", 9), ("mix", 3)):
            g.served.clear()
            g.call(f, x)
            dut._log.info(f"gates: {f}: {calls()} calls by the core, the host went on with {g.served}")
        assert g.served == {"host": 3, "grow": 3}
        # its trap
        g.p["a"].start("trap", 13)
        assert t.wait_stop(0, 1.0)
        assert a.state == S_HOSTCALL and b.state == S_TRAPPED and b.reg("TRAP") == Trap.UNREACHABLE
        assert b.reg("LINK") >> 1 & 1 and b.reg("LINK") >> 8 & 15 == 0 and a.reg("DBG") == 0
        a.set("STATE", S_READY); b.set("STATE", S_READY)
        demux.take(0); demux.take(1)
        g.m["a"].retired, g.m["b"].retired = a.retired, b.retired
        g.open("b")
        assert calls() == 1

        # the caller halted while its callee runs: HOSTCALL at once; the callee runs on
        # and ends DONE, its result on its own stack; and the callee halted
        for who in (a, b):
            g.served.clear()
            g.p["a"].start("spin", 3000)
            for _ in range(1000):
                if a.state == S_CALLING:
                    break
            assert a.state == S_CALLING and b.state == S_RUNNING and t.live(0)
            a.set("CMD", CMD_INVOKE); a.set("CMD", CMD_SAVE); a.set("CMD", CMD_OPEN); a.set("DOM", 9)
            assert a.state == S_CALLING and a.reg("DOM") == 0, "a caller is the host's to halt only"
            who.set("CMD", CMD_HALT)
            assert t.wait_stop(0, 1.0) and a.state == S_HOSTCALL and a.reg("DBG") == 0
            if who is a:
                assert b.state == S_RUNNING
            o = g.wait("a")
            assert o.values == (77,) and g.served == {"spin": 1}
            assert g.m["a"].invoke("spin", [3000]) == [77]
            g.same("spin")
            assert calls() == 1
        assert g.halted == 1

        # the limits: a callee without room for the arguments, a caller without room for
        # the result (its own check, as after a host call)
        lim = b.reg("STACK_LIM")
        b.set("STACK_LIM", 14); g.open("b")
        g.p["a"].start("sum", 1)
        assert t.wait_stop(0, 1.0) and a.state == S_HOSTCALL and b.state == S_TRAPPED
        assert (b.reg("TRAP"), b.reg("TRAP_PC"), b.reg("SP")) == (Trap.STACK_OVERFLOW, 0xFFFFFFFF, 14)
        for d in (a, b):
            d.set("STATE", S_READY)
        b.set("STACK_LIM", lim); g.open("b")
        demux.take(0); demux.take(1)
        g.m["a"].retired, g.m["b"].retired = a.retired, b.retired

        # a table's gates are read only where the context has them: 0 past the pool's end
        assert a.reg("GATES") == 11
        base = a.reg("TABLE_BASE")
        a.set("TABLE_BASE", wpu.g("TABLE_MAX") - 4)
        assert a.reg("GATES") == 0
        a.set("GATES", 11)                       # (4 of them in the pool: import 4 has none)
        a.set("TABLE_BASE", base); a.set("TABLE_LEN", 0); a.set("GATES", 11)
        g.call("add", 1, 1)

        # beside others: a spinning program, a small quantum; both get their share
        spin = Program(wpu, convert(_wasm("evil_spin")), ctx=5)
        wpu.gset("QUANTUM", 32)
        r0 = [d.retired for d in (a, b, c)]
        spin.start("run")
        g.served.clear()
        g.call("calls", 200)
        s = spin.dev.retired
        spin.dev.set("CMD", CMD_HALT)
        mine = sum(d.retired - x for d, x in zip((a, b, c), r0))
        dut._log.info(f"gates: {mine} instructions of three programs beside {s} of a spinning one")
        assert not g.served and mine / 2 < s < 3 * mine, (mine, s)

        # a callee that returns another number of results than its caller takes: no
        # return, the call is the host's, the callee's result stays on its own stack
        # (last: the programs do not end these calls, as the model's would)
        calls()
        for i, f, sp, n in ((1, "count", 1, 2), (2, "none", 0, 6)):   # (import, entry; calls until then)
            g.gate("a", i, "b", f)
            g.p["a"].start("calls", 1)
            assert t.wait_stop(0, 1.0) and a.state == S_HOSTCALL and a.reg("HC_IDX") == i, (f, a.state)
            assert (b.state, b.reg("SP"), b.reg("LINK") & 2) == (S_DONE, sp, 2), f
            assert calls() == n, f
            for d in (a, b):
                d.set("STATE", S_READY)
            g.open("b")
            g.gate("a", i, "b", ("none", "count")[i - 1])
        assert wpu.g("ICACHE") >> 16 == 0 and wpu.g("MCACHE") >> 16 == 0, "AXI errors"
        _fence_clear(wpu)
    await run_jobs([body])


@cocotb.test()
async def gates_random(dut):
    """Calls through gates (D-105) while the host halts the programs and shuts the
    callees at any time, beside other programs, with slots off and on (two groups of
    programs in two domains): every commit of every program is the model's."""
    import wasmtime  # noqa: F401
    from tests.common.simcore import run_jobs
    from wpu.device import CMD_HALT, S_CALLING, Wpu
    t, demux = await _setup(dut)
    rounds = int(os.environ.get("WPU_GATE_ROUNDS", 60))
    made = {}

    def first():
        wpu = Wpu(t)
        made["wpu"] = wpu
        made["g"] = [Gated(wpu, demux, ctx=(0, 3, 6), dom=1), Gated(wpu, demux, ctx=(7, 2, 1), dom=2,
                                                                 tags=(1, 2, 3))]
        wpu.gset("QUANTUM", 50)
    await run_jobs([first])
    wpu, groups = made["wpu"], made["g"]
    for slots in (False, True):
        left = [len(groups)]
        halts = {"halt": 0, "caller": 0, "shut": 0}

        def lane(k, g):
            def f():
                rng = random.Random(100 * slots + k)
                try:
                    for _ in range(rounds):
                        f = rng.choice(["add", "sum", "calls", "calls", "mix", "mix", "host", "spin", "join", "join", "join"])
                        x = {"add": lambda: (rng.getrandbits(64), rng.getrandbits(64)),
                             "sum": lambda: (rng.getrandbits(64),), "spin": lambda: (rng.randrange(1, 300),),
                             "join": lambda: (rng.getrandbits(25),)
                             }.get(f, lambda: (rng.randrange(1, 9),))()
                        g.call(f, *x)
                finally:
                    left[0] -= 1
            return f

        def meddle():
            rng = random.Random(slots)
            while left[0]:
                g = rng.choice(groups)
                d = g.p[rng.choice("abc")].dev
                k = rng.randrange(4)
                if k == 0:                       # (what the write shuts, the lane opens)
                    d.set("STOP_LO", 0)
                    halts["shut"] += 1
                elif k == 1:
                    halts["caller"] += d.state == S_CALLING
                    d.set("CMD", CMD_HALT)
                    halts["halt"] += 1
                else:
                    for _ in range(rng.randrange(60)):
                        wpu.g("CYC_LO")

        def run_on():
            if slots:
                wpu.gset("SLOT_LEN", 9000)
                wpu.gset("SLOT_PAD", 4000)
                wpu.gset("SCHED_N", 2)
                wpu.gset("SCHED0", 1 | 2 << 4)
                wpu.gset("SLOTS", 1)
            return wpu.g("CALLS")
        n0 = (await run_jobs([run_on]))[0]
        await run_jobs([lane(k, g) for k, g in enumerate(groups)] + [meddle])

        def after():
            wpu.gset("SLOTS", 0)
            _fence_clear(wpu)
            return wpu.g("CALLS") - n0, wpu.g("SLOT_LATE")
        n, late = (await run_jobs([after]))[0]
        served = [dict(g.served) for g in groups]
        dut._log.info(f"gates_random: slots {'on' if slots else 'off'}: {n} calls by the core, {halts}, "
                      f"{sum(g.halted for g in groups)} callees or callers resumed, served {served}, "
                      f"{sum(len(g.p['b'].dev.lent) for g in groups)} copies by the host, {late} late")
        assert n > 100 and halts["caller"] > 0 and late == 0


@cocotb.test()
async def slots_corpus(dut):
    """Corpus records replayed in lockstep with slots on: the eight lanes in three
    domains, slots of 40,000 cycles. A context leaves at every pad, its fills wait for
    its domain's slots, and every outcome still equals the model's. The pad is the
    switch's bound (core.md §3): the records' stack limit (a call zeroes up to that
    many locals before it can leave), plus 4,096 for the walks, the write buffer, a
    miss and one host access; then no slot starts late."""
    from tests.common.simcore import run_jobs
    from wpu.device import replay
    t, demux = await _setup(dut)
    wpu = await _wpu(t, carve=True)
    recs = _recs()[:int(os.environ.get("WPU_SLOTS_LIMIT", "160"))]
    pad = max(r.stack_slots for r in recs) + 4096

    def on():
        for d in wpu.contexts:
            d.set("DOM", d.index % 3)
        wpu.gset("SLOT_LEN", 40000)
        wpu.gset("SLOT_PAD", pad)
        wpu.gset("SCHED_N", 3)
        wpu.gset("SCHED0", 0 | 1 << 4 | 2 << 8)
        wpu.gset("SLOTS", 1)
    await run_jobs([on])
    stats = await _lanes(dut, demux, wpu, recs,
                         lambda dev, rec, st, tr: replay(dev, rec, st, check_memory=False,
                                                         trace=tr))
    late, sw = (await run_jobs([lambda: (wpu.g("SLOT_LATE"), wpu.g("SW_MAX"))]))[0]
    dut._log.info(f"slots_corpus: {stats.jobs} contexts, {stats.calls} calls, "
                  f"{stats.retired} instructions in lockstep; skipped {stats.skipped}; "
                  f"{late} late slots; the longest switch {sw} cycles (pad {pad}), with the "
                  f"eight lanes' host accesses held in it")
    await run_jobs([lambda: wpu.gset("SLOTS", 0), lambda: _fence_clear(wpu)])
    assert late == 0
    assert stats.jobs > 0.95 * len(recs), stats.skipped


@cocotb.test()
async def perf(dut):
    """Cycles per instruction of the demo programs on one context (the board's
    benchmark with smaller inputs; the core's timing does not depend on the host).
    Writes build/sim/core/perf.json."""
    import json
    from tests.common.simcore import run_jobs
    from wpu.device import Program, Wpu
    t, _ = await _setup(dut)
    mods = {f"{n}.{o}": _c(n, o) for n in ("fib", "crc32", "sha256", "sort")
            for o in ("O0", "O2")}

    def body():
        wpu = Wpu(t)
        rows = []
        for opt in ("O0", "O2"):
            for name, calls in (("fib", [("fib_rec", 18), ("fib_iter", 93)]),
                                ("crc32", [("init",), ("fill", 1, 1024), ("crc32", 1024)]),
                                ("sha256", [("fill", 1000), ("sha256", 1000)]),
                                ("sort", [("run", 9, 512)])):
                p = Program(wpu, mods[f"{name}.{opt}"])
                for fn, *args in calls:
                    c0, r0 = p.dev.cycles, p.dev.retired
                    p.invoke(fn, *args)
                    cyc, ret = p.dev.cycles - c0, p.dev.retired - r0
                    if fn in ("fib_rec", "fib_iter", "crc32", "sha256", "run"):
                        rows.append(dict(prog=f"{name}.{opt}", call=f"{fn}{tuple(args)}",
                                         instructions=ret, cycles=cyc,
                                         cpi=round(cyc / max(ret, 1), 3)))
                p.close()
        _fence_clear(wpu)
        return rows
    rows = (await run_jobs([body]))[0]
    (BUILD / "perf.json").write_text(json.dumps(rows, indent=1))
    for r in rows:
        dut._log.info(f"perf: {r['prog']:<10} {r['call']:<16} {r['instructions']:>8} "
                      f"instructions {r['cpi']:>6} cycles each")
    tot_c = sum(r["cycles"] for r in rows)
    tot_r = sum(r["instructions"] for r in rows)
    dut._log.info(f"perf: overall {tot_c / tot_r:.3f} cycles per instruction")


# ------------------------------------------------------------------ pytest runner
def _ensure_corpus():
    """(Re-)record the corpus if it is missing or older than what produced it."""
    if "WPU_CORPUS" in os.environ:
        return
    srcs = [f for d in ("sw/wpu", "tests/sw", "tests/common", "tests/programs")
            for f in (ROOT / d).rglob("*") if f.suffix in (".py", ".c", ".wat")]
    if not CORPUS.exists() or CORPUS.stat().st_mtime < max(f.stat().st_mtime for f in srcs):
        env = dict(os.environ, WPU_RECORD=str(CORPUS))
        subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        str(ROOT / "tests" / "sw")], cwd=ROOT, env=env, check=True,
                       stdout=subprocess.DEVNULL)


def test_core_verilator():
    from cocotb_tools.runner import get_results, get_runner

    _ensure_corpus()
    BUILD.mkdir(parents=True, exist_ok=True)
    runner = get_runner("verilator")
    runner.build(
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram2.sv",
                 ROOT / "rtl/core/wpu_mcache.sv", ROOT / "rtl/core/wpu_icache.sv",
                 ROOT / "rtl/core/wpu_fpu.sv",
                 ROOT / "rtl/core/wpu_core.sv",
                 ROOT / "tests/rtl/wpu_ddr_sim.sv", ROOT / "tests/rtl/wpu_core_tb.sv"],
        hdl_toplevel="wpu_core_tb",
        parameters=PARAMS,
        build_args=["-Wall", "-Wno-DECLFILENAME", "-DWPU_TRACE", "--assert", "-O3", "--timing",
                    "--timescale", "1ns/1ps", "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD,
        always=True,
        waves=bool(os.environ.get("WAVES")),
    )
    # each test in a simulation of its own, WPU_JOBS at once (the longest first), its
    # log in build/sim/core/run-TEST/sim.log; a single test prints its log here
    found = re.findall(r"@cocotb.test\(\)\nasync def (\w+)", Path(__file__).read_text())
    assert not set(LONGEST) - set(found)
    names = [x for x in os.environ.get("WPU_TESTCASE", "").split(",") if x]
    alone = len(names) == 1
    names = names or LONGEST + [x for x in found if x not in LONGEST]
    parts = [(x, part) for x in names
             for part in (("0/2", "1/2") if x == "corpus" and not alone
                          and "WPU_CORPUS_PART" not in os.environ else (None,))]
    jobs = int(os.environ.get("WPU_JOBS", min(3, max(1, (os.cpu_count() or 2) - 1))))

    def one(item) -> str | None:
        name, part = item
        run = BUILD / ("run-" + name + (f"-{part[0]}" if part else ""))
        run.mkdir(exist_ok=True)
        (run / "trace.log").write_text("")
        (run / "results.xml").unlink(missing_ok=True)
        env = {"WPU_RUN_DIR": str(run)} | ({"WPU_CORPUS_PART": part} if part else {})
        try:
            get_runner("verilator").test(
                hdl_toplevel="wpu_core_tb", hdl_toplevel_lang="verilog", test_module="test_core",
                test_dir=Path(__file__).parent, build_dir=BUILD, test_filter=rf"\.{name}$", extra_env=env,
                plusargs=[f"+WPU_TRACE={run / 'trace.log'}"],
                results_xml=str(run / "results.xml"),
                log_file=None if alone else run / "sim.log", waves=bool(os.environ.get("WAVES")))
        except SystemExit:
            if alone:
                raise
            return f"{run.name} FAILED:\n" + "\n".join(
                (run / "sim.log").read_text(errors="replace").splitlines()[-60:])
        if get_results(run / "results.xml")[0] != 1:        # (a name that matches none runs none)
            return f"{run.name} FAILED: not one test ran"
        print(f"{run.name} passed", flush=True)
        return None

    with ThreadPoolExecutor(jobs) as ex:
        bad = [e for e in ex.map(one, parts) if e]
    if bad:
        pytest.fail("\n".join(bad), pytrace=False)


# the tests that take longest, in that order; the others follow
LONGEST = ["slots_corpus", "corpus", "random_images", "threads", "single_step", "wasi_p2", "wasi"]
