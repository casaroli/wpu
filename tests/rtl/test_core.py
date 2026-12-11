"""cocotb tests for rtl/core/wpu_core.sv (M2: core v0 in simulation).

Lockstep against the reference model (D-024): every retired instruction's commit-log
line, every call outcome, the commit signature (M3), the retired count, memory size
and globals must match.

    .venv/bin/pytest tests/rtl/test_core.py          # corpus + random images + debug
Environment:
    WPU_CORPUS=<pkl>         recorded M1 contexts (default build/corpus/m1.pkl; made if missing)
    WPU_CORPUS_FILTER=<str>  only records whose test id contains <str>
    WPU_CORPUS_LIMIT=<n>     at most n records
    WPU_RAND_SEEDS=<a>:<b>   random-image seeds (default 0:1000)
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
PARAMS = {"CODE_AW": 20, "STACK_AW": 14, "CSTACK_AW": 10, "GLOBALS_AW": 10,
          "TABLE_AW": 16, "MEM_AW": 26}


async def _setup(dut):
    from tests.common.simcore import SimCore
    sim = SimCore(dut, TRACE)
    await sim.reset()
    return sim


@cocotb.test()
async def registers(dut):
    """Identity, capacity and limit clamping."""
    from tests.common.simcore import S_READY
    sim = await _setup(dut)
    assert await sim.reg("ID") == 0x57505531
    assert await sim.reg("STATE") == S_READY
    caps = await sim.caps()
    assert caps["STACK_MAX"] == 1 << PARAMS["STACK_AW"]
    assert caps["MEM_MAX"] == 1 << PARAMS["MEM_AW"]
    await sim.set("STACK_LIM", 0xFFFF_FFFF)               # clamped to the RAM size
    assert await sim.reg("STACK_LIM") == caps["STACK_MAX"]
    await sim.set("MEM", 0xFFFF_FFFF)
    assert await sim.reg("MEM") == caps["MEM_MAX"]
    await sim.set("STATE", 1)                              # cannot force RUNNING
    assert await sim.reg("STATE") == S_READY
    assert await sim.reg("VERSION") == 3
    await sim.set("STATE", 5)                              # HALTED: allowed (checkpoints)
    assert await sim.reg("STATE") == 5
    await sim.set("STATE", S_READY)


@cocotb.test()
async def corpus(dut):
    """Every context the M1 test suite created, replayed in lockstep."""
    from tests.common.record import load
    from tests.common.simcore import ReplayStats, replay
    sim = await _setup(dut)
    caps = await sim.caps()
    recs = load(CORPUS)
    flt = os.environ.get("WPU_CORPUS_FILTER")
    if flt:
        recs = [r for r in recs if flt in r.name]
    if os.environ.get("WPU_CORPUS_LIMIT"):
        recs = recs[:int(os.environ["WPU_CORPUS_LIMIT"])]
    stats = ReplayStats()
    for i, rec in enumerate(recs):
        await replay(sim, rec, caps, stats)
        if i % 100 == 0:
            dut._log.info(f"{i}/{len(recs)} records, {stats.calls} calls, "
                          f"{stats.retired} instructions")
    dut._log.info(f"corpus: {stats.jobs} contexts, {stats.calls} calls, {stats.retired} "
                  f"instructions in lockstep; skipped {stats.skipped}; host ops {sim.ops}")
    assert stats.jobs > 0.95 * len(recs), stats.skipped


@cocotb.test()
async def random_images(dut):
    """Hostile images straight into the core: lockstep with the model, no escapes."""
    from tests.common import randimg
    from tests.common.simcore import ReplayStats, replay
    sim = await _setup(dut)
    caps = await sim.caps()
    a, b = map(int, os.environ.get("WPU_RAND_SEEDS", "0:1000").split(":"))
    stats = ReplayStats()
    for seed in range(a, b):
        _, rec = randimg.generate(seed)
        await replay(sim, rec, caps, stats,
                     hosts=lambda: randimg.host_functions(seed, rec.import_keys))
    dut._log.info(f"random images: {stats.jobs} images, {stats.calls} calls, "
                  f"{stats.retired} instructions; skipped {stats.skipped}")
    assert stats.jobs == b - a


@cocotb.test()
async def single_step(dut):
    """Step mode: one instruction per RESUME, same commit log as free running."""
    from tests.common.record import load
    from tests.common.simcore import ReplayStats, replay
    sim = await _setup(dut)
    caps = await sim.caps()
    recs = [r for r in load(CORPUS) if "test_control" in r.name or "test_ops" in r.name][:12]
    stats = ReplayStats()
    for rec in recs:
        await replay(sim, rec, caps, stats, step=True)
    dut._log.info(f"single step: {stats.calls} calls, {stats.retired} instructions")
    assert stats.retired > 0


@cocotb.test()
async def halt_and_memory(dut):
    """HALT stops a running context; state can be inspected; RESUME finishes it.
    Linear memory read back word by word equals the model's."""
    from wpu.convert import convert
    from wpu.model import Context
    from tests.common.simcore import (CMD_HALT, CMD_RESUME, S_DONE, S_HALTED, STACK,
                                      compare_memory)
    import wasmtime
    sim = await _setup(dut)
    wasm = wasmtime.wat2wasm("""
      (module (memory (export "m") 1)
        (func (export "fill") (param $n i32) (local $i i32)
          (loop $l
            (i32.store (i32.mul (local.get $i) (i32.const 4))
                       (i32.mul (local.get $i) (i32.const 2654435761)))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br_if $l (i32.lt_u (local.get $i) (local.get $n))))))""")
    img = convert(wasm)
    ctx = Context(img)
    await sim.load(ctx, 0, {})
    f = img.func_by_wasm_index(img.export("fill").index)
    await sim.wr64(STACK, 0, 2000)
    for name, v in (("SP", 1), ("FP", 0), ("NLOC", 0), ("CSP", 0), ("CTRL", 0),
                    ("ENTRY", f.entry_pc), ("CMD", 1)):
        await sim.set(name, v)
    from cocotb.triggers import ClockCycles
    await ClockCycles(sim.clk, 20000)                     # let the loop run a while
    await sim.set("CMD", CMD_HALT)
    assert await sim.wait_stop(1000) == S_HALTED
    ret = await sim.reg("RET_LO")
    pc = await sim.reg("PC")
    assert 0 < ret < 2000 * 6, ret
    assert 0 < pc < len(img.code)
    nloc = await sim.reg("NLOC")
    assert nloc == 2                                       # param + local
    i = await sim.rd64(STACK, await sim.reg("FP") + 1)    # inspect local $i
    assert 0 < i < 2000
    await sim.set("CMD", CMD_RESUME)
    assert await sim.wait_stop(2_000_000) == S_DONE
    ctx.invoke("fill", [2000])
    assert await sim.reg("RET_LO") == ctx.retired
    sim.trace_lines()
    await compare_memory(sim, ctx, "fill")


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
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram.sv",
                 ROOT / "rtl/core/wpu_core.sv", ROOT / "tests/rtl/wpu_core_tb.sv"],
        hdl_toplevel="wpu_core_tb",
        parameters=PARAMS,
        build_args=["-Wall", "-Wno-DECLFILENAME", "-DWPU_TRACE", "--assert", "-O3", "--timing", "--timescale", "1ns/1ps",
                    "--x-assign", "unique", "--x-initial", "unique"],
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
