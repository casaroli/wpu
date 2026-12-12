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
    WPU_LANES=<n>            contexts replaying records side by side (default 8)
    WPU_RAND_SEEDS=<a>:<b>   random-image seeds (default 0:1000)
    WPU_TESTCASE=<name>      run one cocotb test
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import cocotb  # noqa: E402

BUILD = ROOT / "build" / "sim" / "core"
TRACE = BUILD / "trace.log"
CORPUS = Path(os.environ.get("WPU_CORPUS", ROOT / "build" / "corpus" / "m1.pkl"))
PROGRAMS = ROOT / "tests" / "programs"
# Pools large enough that 8 contexts each get the recorded default configuration
# (16 K stack slots, 1 K frames), 512 KiB of code and 8 MiB of linear memory.
PARAMS = {"NCTX": 8, "CODE_AW": 22, "STACK_AW": 17, "CSTACK_AW": 13, "GLOBALS_AW": 12,
          "TABLE_AW": 16, "MEM_AW": 26}


async def _setup(dut):
    from tests.common.simcore import PortSim, TraceDemux, reset
    await reset(dut)
    return PortSim(dut), TraceDemux(TRACE)


def _fence_clear(wpu):
    assert wpu.g("FENCE") == 0, f"the fence blocked {wpu.g('FENCE')} accesses"


def _wasm(name: str) -> bytes:
    import wasmtime
    return wasmtime.wat2wasm((PROGRAMS / f"{name}.wat").read_text())


def _c(name: str, opt: str = "O2") -> bytes:
    """A demo program: one 64 KiB page of memory with an 8 KiB stack."""
    out = BUILD / f"{name}.{opt}.wasm"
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
    await run_jobs([lane(k) for k in range(n)])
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
        assert wpu.caps["MEM_MAX"] == 1 << PARAMS["MEM_AW"]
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


ISOLATION = [  # name, module, export, args, granted imports, expected trap
    ("fib", lambda: _c("fib"), "fib_iter", [90], (), None),
    ("crc32", lambda: _c("crc32"), "crc32", [2000], (), None),
    ("hello", lambda: _wasm("hello"), "run", [3], ("env.print",), None),
    ("evil_oob", lambda: _wasm("evil_oob"), "run", [60000], (), "OOB_MEMORY"),
    ("evil_spin", lambda: _wasm("evil_spin"), "run", [], (), None),
    ("evil_import", lambda: _wasm("evil_import"), "run", [], ("env.print",), "IMPORT_DENIED"),
    ("evil_indirect", lambda: _wasm("evil_indirect"), "run", [], (), "INDIRECT_TYPE"),
    ("evil_stack", lambda: _wasm("evil_stack"), "run", [0], (), "CALL_DEPTH"),
]


@cocotb.test()
async def isolation(dut):
    """The demo: well-behaved and hostile tenants at once. Each evil module is
    stopped by its own check; every tenant's outcome, commit signature and memory
    equal a run of that module alone on the model."""
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import CMD_RESUME, CTRL_YIELD, Program, Wpu, compare_memory, model_outcome
    from wpu.isa import Trap
    from wpu.model import Context
    t, _ = await _setup(dut)
    printed = []
    images = {name: convert(mk()) for name, mk, *_ in ISOLATION}

    def body():
        wpu = Wpu(t)
        wpu.gset("QUANTUM", 16)
        progs = {}
        for i, (name, _, fn, args, grant, _) in enumerate(ISOLATION):
            def pr(a, i=i):
                printed.append((i, a[1]))
                return []
            p = Program(wpu, images[name], {k: pr for k in grant}, ctx=i, name=name)
            if name == "crc32":
                p.invoke("init")
                p.invoke("fill", 7, 2000)
            progs[name] = p
        for name, _, fn, args, _, _ in ISOLATION:
            fuel = 5000 if name == "evil_spin" else None
            progs[name].start(fn, *args, fuel=fuel, ctrl=CTRL_YIELD if fuel else 0)
        out = {name: progs[name].wait() for name, *_ in ISOLATION}
        spin = progs["evil_spin"]                 # yielded: top up twice, then kill it
        for _ in range(2):
            assert out["evil_spin"].kind == "preempted", out["evil_spin"]
            spin.dev.set64("FUEL", 3000)
            spin.dev.command(CMD_RESUME)
            out["evil_spin"] = spin.wait()
        assert out["evil_spin"].kind == "preempted"
        assert spin.dev.retired == 11000, spin.dev.retired
        spin.dev.set("STATE", 0)
        _fence_clear(wpu)
        # every tenant against that module alone on the model
        for i, (name, _, fn, args, grant, expect) in enumerate(ISOLATION):
            if name == "evil_spin":
                continue
            img = images[name]
            by = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
            ctx = Context(img, imports={by[k]: (lambda a: []) for k in grant},
                          stack_slots=2048, call_depth=128, max_pages=1, sign=True)
            if name == "crc32":
                ctx.invoke("init", [])
                ctx.invoke("fill", [7, 2000])
            ctx.signature = 0
            mo = model_outcome(ctx, lambda: ctx.invoke(fn, args))
            o = out[name]
            assert str(mo) == str(o), (name, mo, o)
            if expect:
                assert o.kind == "trap" and Trap(o.trap).name == expect, (name, o)
            assert progs[name].dev.reg64("SIG") == ctx.signature, name
            if ctx.mem:
                compare_memory(progs[name].dev, ctx, name)
        return out, wpu.g("SWITCHES")
    out, sw = (await run_jobs([body]))[0]
    assert sorted(printed) == [(2, 25)] * 3 + [(5, 21)], printed
    dut._log.info("isolation: " + "; ".join(f"{n}: {o}" for n, o in out.items())
                  + f"; {sw} context switches")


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
        # no debug capability: breakpoints and step are ignored
        wpu.set_breakpoint(2, 4, pc_bp)
        nodbg.start("run", 6, ctrl=CTRL_STEP)
        o = nodbg.wait()
        assert o.kind == "ok", o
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
    from cocotb_tools.runner import get_runner

    _ensure_corpus()
    BUILD.mkdir(parents=True, exist_ok=True)
    runner = get_runner("verilator")
    runner.build(
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram2.sv",
                 ROOT / "rtl/core/wpu_core.sv", ROOT / "tests/rtl/wpu_core_tb.sv"],
        hdl_toplevel="wpu_core_tb",
        parameters=PARAMS,
        build_args=["-Wall", "-Wno-DECLFILENAME", "-DWPU_TRACE", "--assert", "-O3", "--timing",
                    "--timescale", "1ns/1ps", "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD,
        always=True,
        waves=bool(os.environ.get("WAVES")),
    )
    TRACE.write_text("")
    runner.test(
        hdl_toplevel="wpu_core_tb",
        test_module="test_core",
        test_dir=Path(__file__).parent,
        build_dir=BUILD,
        plusargs=[f"+WPU_TRACE={TRACE}"],
        testcase=os.environ.get("WPU_TESTCASE") or None,
        waves=bool(os.environ.get("WAVES")),
    )
