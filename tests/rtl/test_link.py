"""Threads of one program on two cores (R4 step E, D-114, docs/r4.md §9), without the daemon.

- caches: two linked caches (`wpu_link_tb.sv`) under random accesses, with a referee for every byte.
- litmus: short programs whose outcomes show the order of memory accesses, a thread or two on each core,
  many times with random delays. Each says which outcomes may never happen.
- ring: threads on both cores hand a token around with wait and notify. A wakeup that is lost hangs it.
- notify: how many waiters a notify wakes, on which core, and when the host gets the rest.

    .venv/bin/pytest -q -s tests/rtl/test_link.py       (WPU_TESTCASE, WPU_JOBS, WPU_LITMUS=<name>,..., WPU_N=<rounds>)
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "sw"), str(ROOT / "tests"), str(Path(__file__).parent)]

import cocotb  # noqa: E402
from cocotb.triggers import ClockCycles  # noqa: E402

BUILD = Path(os.environ.get("WPU_LINK_BUILD", ROOT / "build" / "sim" / "link"))
RUN = Path(os.environ.get("WPU_RUN_DIR", BUILD))
RTL = Path(os.environ.get("WPU_RTL", ROOT / "rtl"))          # (mutants: another copy)

X, Y, YL = 0x1000, 0x1040, 0x1008                            # YL: in the line of X


def st(a, v, t="i32", at=True, w=""):
    return f"({t}.{'atomic.' if at else ''}store{w} (i32.const {a}) ({t}.const {v}))"


def ld(a, t="i32", at=True):
    return f"({t}.{'atomic.' if at else ''}load (i32.const {a}))"


def two(a, b):
    """The result of two reads in this order: the first in bits 1:0, the second in bits 3:2."""
    return f"(local.set $a {a}) (local.set $b {b}) (i32.or (local.get $a) (i32.shl (local.get $b) (i32.const 2)))"


def wrap(e):
    return f"(i32.wrap_i64 {e})"


F = "(atomic.fence)"
NONE = "(i32.const 0)"
XY = f"(i32.or {ld(X, at=False)} (i32.shl {ld(Y, at=False)} (i32.const 2)))"
B2 = f"(i32.or (i32.load8_u (i32.const {X})) (i32.shl (i32.load8_u (i32.const {X + 1})) (i32.const 2)))"


def rmw(op, a, v, w=""):
    return f"(i32.atomic.rmw{w}.{op} (i32.const {a}) (i32.const {v}))"


def cas(a, old, new):
    return f"(i32.atomic.rmw.cmpxchg (i32.const {a}) (i32.const {old}) (i32.const {new}))"


# name: (each thread's body with its result, what is read at the end, may the outcome happen?)
# r: the threads' results; e: the end's
LITMUS = {
    # store buffering: both miss the other's store
    "sb": ([f"{st(X, 1)} {ld(Y)}", f"{st(Y, 1)} {ld(X)}"], XY, lambda r, e: r != (0, 0)),
    "sb_line": ([f"{st(X, 1)} {ld(YL)}", f"{st(YL, 1)} {ld(X)}"], NONE, lambda r, e: r != (0, 0)),
    "sb_fence": ([f"{st(X, 1, at=False)} {F} {ld(Y, at=False)}", f"{st(Y, 1, at=False)} {F} {ld(X, at=False)}"],
                 XY, lambda r, e: r != (0, 0)),
    "sb_xchg": ([f"(drop {rmw('xchg', X, 1)}) {ld(Y)}", f"(drop {rmw('xchg', Y, 1)}) {ld(X)}"], XY,
                lambda r, e: r != (0, 0)),
    "sb_64": ([f"{st(X, 1, 'i64')} {wrap(ld(Y, 'i64'))}", f"{st(Y, 1, 'i64')} {wrap(ld(X, 'i64'))}"], XY,
              lambda r, e: r != (0, 0)),
    # message passing: the flag without the data
    "mp": ([f"{st(X, 1, at=False)} {st(Y, 1)} {NONE}", two(ld(Y), ld(X, at=False))], XY, lambda r, e: r[1] != 1),
    "mp_line": ([f"{st(X, 1, at=False)} {st(YL, 1)} {NONE}", two(ld(YL), ld(X, at=False))], NONE,
                lambda r, e: r[1] != 1),
    "mp_rmw": ([f"{st(X, 1, at=False)} (drop {rmw('add', Y, 1)}) {NONE}", two(ld(Y), ld(X, at=False))], XY,
               lambda r, e: r[1] != 1),
    # one location: an older value after a newer one
    "corr": ([f"{st(X, 1, at=False)} {st(X, 2, at=False)} {NONE}", two(ld(X, at=False), ld(X, at=False))], XY,
             lambda r, e: (r[1] & 3) <= r[1] >> 2 and e == 2),
    # stores in opposite orders
    "2+2w": ([f"{st(X, 1)} {st(Y, 2)} {NONE}", f"{st(Y, 1)} {st(X, 2)} {NONE}"], XY,
             lambda r, e: e != 5 and 0 not in (e & 3, e >> 2)),
    # half of an 8-byte store
    "tear": ([f"{st(X, 0x100000001, 'i64')} {NONE}",
              f"(local.set $l {ld(X, 'i64')}) (i32.or {wrap('(local.get $l)')} (i32.shl "
              f"{wrap('(i64.shr_u (local.get $l) (i64.const 32))')} (i32.const 2)))"], XY, lambda r, e: r[1] in (0, 5)),
    # bytes side by side
    "bytes": ([f"{st(X, 1, at=False, w='8')} {NONE}", f"{st(X + 1, 1, at=False, w='8')} {NONE}"], B2,
              lambda r, e: e == 5),
    "bytes_rmw": ([rmw("add", X, 1, "8") .replace("rmw8.add", "rmw8.add_u"),
                   rmw("add", X + 1, 1, "8").replace("rmw8.add", "rmw8.add_u")], B2,
                  lambda r, e: e == 5 and r == (0, 0)),
    # read-modify-writes
    "add": ([rmw("add", X, 1), rmw("add", X, 1)], XY, lambda r, e: sorted(r) == [0, 1] and e == 2),
    "cas": ([cas(X, 0, 1), cas(X, 0, 2)], XY, lambda r, e: (r, e) in (((0, 1), 1), ((2, 0), 2))),
    "add_store": ([rmw("add", X, 1), f"{st(X, 2, at=False)} {NONE}"], XY,
                  lambda r, e: (r[0], e) in ((0, 2), (2, 3))),
    # four threads, two a core: writers on both, readers that must agree on the order
    "iriw": ([f"{st(X, 1)} {NONE}", f"{st(Y, 1)} {NONE}", two(ld(X), ld(Y)), two(ld(Y), ld(X))], NONE,
             lambda r, e: not (r[2] == 1 and r[3] == 1)),
    "add4": ([rmw("add", X, 1)] * 4, NONE, lambda r, e: sorted(r) == [0, 1, 2, 3]),
}

# [0] barrier count; 0x2000 + 64 i: thread i's result; 0x4000 + 4 x: how often outcome x came
HARNESS = """
(module (memory (export "m") 1 1 shared)
  (func $barrier (param $k i32)
    (drop (i32.atomic.rmw.add (i32.const 0) (i32.const 1)))
    (loop $l (br_if $l (i32.lt_u (i32.atomic.load (i32.const 0)) (i32.mul (local.get $k) (i32.const @N@))))))
  (func $jitter (param $n i32)
    (block $d (loop $l (br_if $d (i32.eqz (local.get $n)))
      (local.set $n (i32.sub (local.get $n) (i32.const 1))) (br $l))))
  @BODIES@
  (func (export "run") (param $id i32) (param $n i32) (result i32)
    (local $k i32) (local $s i32) (local $r i32) (local $p i32)
    (local.set $s (i32.add (i32.mul (local.get $id) (i32.const 0x9E3779B9)) (i32.const 12345)))
    (loop $l
      (if (i32.eqz (local.get $id)) (then
        (i64.store (i32.const 0x1000) (i64.const 0)) (i64.store (i32.const 0x1008) (i64.const 0))
        (i64.store (i32.const 0x1040) (i64.const 0))))
      (local.set $s (i32.xor (local.get $s) (i32.shl (local.get $s) (i32.const 13))))
      (local.set $s (i32.xor (local.get $s) (i32.shr_u (local.get $s) (i32.const 17))))
      (local.set $s (i32.xor (local.get $s) (i32.shl (local.get $s) (i32.const 5))))
      ;; the lines of X and Y out of this core's cache, or in it
      (if (i32.and (local.get $s) (i32.const 0x100)) (then (drop (i32.load (i32.const 0x9000)))))
      (if (i32.and (local.get $s) (i32.const 0x200)) (then (drop (i32.load (i32.const 0x9040)))))
      (if (i32.and (local.get $s) (i32.const 0x400)) (then (drop (i32.load (i32.const 0x1000)))))
      (if (i32.and (local.get $s) (i32.const 0x800)) (then (drop (i32.load (i32.const 0x1040)))))
      (call $barrier (local.tee $k (i32.add (local.get $k) (i32.const 1))))
      (call $jitter (i32.and (local.get $s) (i32.const 7)))
      @CALLS@
      (i32.store (i32.add (i32.const 0x2000) (i32.shl (local.get $id) (i32.const 6))) (local.get $r))
      (call $barrier (local.tee $k (i32.add (local.get $k) (i32.const 1))))
      (if (i32.eqz (local.get $id)) (then
        (local.set $p (i32.add (i32.const 0x4000) (i32.shl (i32.or (i32.shl @END@ (i32.const 16)) @PACK@) (i32.const 2))))
        (i32.store (local.get $p) (i32.add (i32.load (local.get $p)) (i32.const 1)))))
      (br_if $l (i32.lt_u (local.get $k) (i32.shl (local.get $n) (i32.const 1)))))
    (i32.const 7))
)"""

RING = """
(module (memory (export "m") 1 1 shared)
  ;; thread id of k: when [64] = id modulo k, one more in [128] (a plain one), the next one's turn
  (func (export "run") (param $id i32) (param $k i32) (param $n i32) (result i32)
    (local $v i32) (local $woken i32)
    (loop $l
      (block $mine (loop $w
        (br_if $mine (i32.eq (i32.rem_u (local.tee $v (i32.atomic.load (i32.const 64))) (local.get $k)) (local.get $id)))
        (drop (memory.atomic.wait32 (i32.const 64) (local.get $v) (i64.const -1)))
        (br $w)))
      (i32.store (i32.const 128) (i32.add (i32.load (i32.const 128)) (i32.const 1)))
      (i32.atomic.store (i32.const 64) (i32.add (local.get $v) (i32.const 1)))
      (local.set $woken (i32.add (local.get $woken) (memory.atomic.notify (i32.const 64) (i32.const -1))))
      (br_if $l (local.tee $n (i32.sub (local.get $n) (i32.const 1)))))
    (local.get $woken))
  (func (export "wait") (param $id i32) (result i32)
    (memory.atomic.wait32 (i32.const 256) (i32.const 0) (i64.const -1)))
  (func (export "wait_timed") (param $id i32) (result i32)
    (memory.atomic.wait32 (i32.const 256) (i32.const 0) (i64.const 1000000000)))
  (func (export "notify") (param $n i32) (result i32)
    (memory.atomic.notify (i32.const 256) (local.get $n)))
)"""


def litmus_wat(name: str) -> str:
    bodies, end, _ = LITMUS[name]
    n, sh = len(bodies), 16 // len(bodies) if len(bodies) == 2 else 4
    fs = "\n".join(f"(func $t{i} (result i32) (local $a i32) (local $b i32) (local $l i64) {b})" for i, b in enumerate(bodies))
    calls = "\n".join(f"(if (i32.eq (local.get $id) (i32.const {i})) (then (local.set $r (call $t{i}))))" for i in range(n))
    pack = "(i32.const 0)"
    for i in range(n):
        pack = f"(i32.or {pack} (i32.shl (i32.load (i32.const {0x2000 + 64 * i})) (i32.const {PACK[n] * i})))"
    return (HARNESS.replace("@N@", str(n)).replace("@BODIES@", fs).replace("@CALLS@", calls)
            .replace("(i32.shl @END@ (i32.const 16))", f"(i32.shl {end} (i32.const {PACK[n] * n}))").replace("@PACK@", pack))


PACK = {2: 4, 4: 3}                                          # bits of a thread's result
# (four threads: 3 bits do for 0..5, the end is not read)


async def _cores(dut):
    from test_cores import Side
    from test_shell import AxiSim
    sides = [Side(dut, k) for k in range(2)]
    for d in sides:
        for s in ("awvalid", "wvalid", "bready", "arvalid", "rready", "awaddr", "araddr", "wdata", "wstrb"):
            getattr(d, "s_axil_" + s).value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 2)
    return [AxiSim(d) for d in sides]


def _spread(wpus, img, n: int, pages: int) -> list:
    """n threads of img: thread i on core i % 2, all on the same memory, the link on."""
    from wpu.device import Program
    wpus[0].gset("XLINK", 1)
    assert all(w.g("XLINK") & 2 for w in wpus)
    ps = []
    for i in range(n):
        w = wpus[i % 2]
        ps.append(Program(w, img, ctx=i // 2, max_pages=pages, **({"mem_of": ps[i % 2]} if i >= 2 else {})))
        ps[-1].dev.set("GROUP", 5)
        assert ps[-1].dev.reg("GROUP") == 5 and ps[-1].dev.reg("MEM_BASE") == ps[0].dev.reg("MEM_BASE")
    return ps


def _end(p, cycles: int):
    """The call's outcome; an error if it takes longer than `cycles` (a lost wakeup or a lost add: for ever)."""
    if not p.dev.t.wait_stop(p.dev.index, cycles / p.dev.clock_hz):
        raise AssertionError(f"context {p.dev.index} still runs after {cycles} cycles")
    return p.wait()


def _free(ps) -> None:
    for p in reversed(ps):
        p.dev.release()


def _host(w, addr: int) -> int:
    from wpu.device import MEM
    return w.t.read(MEM + addr)


@cocotb.test()
async def litmus(dut):
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Wpu
    ts = await _cores(dut)
    wpus = await run_jobs([lambda t=t: Wpu(t) for t in ts])
    rounds = int(os.environ.get("WPU_N", "200"))
    names = [x for x in os.environ.get("WPU_LITMUS", "").split(",") if x] or list(LITMUS)
    bad = []
    for name in names:
        bodies, _, ok = LITMUS[name]
        n, img = len(bodies), convert(wasmtime.wat2wasm(litmus_wat(name)))
        ps = (await run_jobs([lambda: _spread(wpus, img, n, 1)]))[0]
        c0 = (await run_jobs([lambda: wpus[0].cycles]))[0]

        def go(p, i):
            p.start("run", i, rounds)
            return _end(p, 100_000 + 5000 * rounds)
        ends = await run_jobs([lambda p=p, i=i: go(p, i) for i, p in enumerate(ps)])
        assert all(e.kind == "ok" and e.values == (7,) for e in ends), (name, ends)

        def outcomes():
            seen, w = {}, PACK[n]
            for x in range(1 << (w * n + (4 if n == 2 else 0))):
                c = _host(wpus[x % 2], 0x4000 + 4 * x)
                if c:
                    r = tuple(x >> w * i & (1 << w) - 1 for i in range(n))
                    seen[(r, x >> w * n)] = c
                    if sum(seen.values()) >= rounds:         # (all of them: the rest is 0)
                        break
            return seen, wpus[0].cycles - c0
        seen, cyc = (await run_jobs([outcomes]))[0]
        wrong = {k: c for k, c in seen.items() if not ok(*k)}
        dut._log.info(f"litmus {name}: {sum(seen.values())} rounds, {cyc // rounds} cycles each: "
                      + ", ".join(f"{''.join(map(str, r))}/{e}: {c}" for (r, e), c in sorted(seen.items())[:12]))
        if wrong or sum(seen.values()) != rounds:
            bad.append((name, wrong, sum(seen.values())))
        await run_jobs([lambda: _free(ps)])
    assert not bad, bad


@cocotb.test()
async def ring(dut):
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import Wpu
    ts = await _cores(dut)
    wpus = await run_jobs([lambda t=t: Wpu(t) for t in ts])
    img = convert(wasmtime.wat2wasm(RING))
    rounds = int(os.environ.get("WPU_N", "200"))
    for n in (2, 3, 4):
        ps = (await run_jobs([lambda: _spread(wpus, img, n, 1)]))[0]
        c0 = (await run_jobs([lambda: wpus[0].cycles]))[0]

        def go(p, i):
            p.start("run", i, n, rounds)
            return _end(p, 100_000 + 2000 * n * rounds)
        ends = await run_jobs([lambda p=p, i=i: go(p, i) for i, p in enumerate(ps)])
        cyc = (await run_jobs([lambda: wpus[0].cycles]))[0] - c0
        assert all(e.kind == "ok" for e in ends), ends
        got = await run_jobs([lambda: _host(wpus[0], 128), lambda: _host(wpus[1], 128)])
        dut._log.info(f"ring of {n}: {cyc // (n * rounds)} cycles a step, woken {[e.values[0] for e in ends]}")
        assert got == [n * rounds] * 2, got
        await run_jobs([lambda: _free(ps)])


@cocotb.test()
async def notify(dut):
    """Waiters on both cores: the counts, both cores' waiters in turn, and the host's part."""
    import wasmtime
    from tests.common.simcore import run_jobs
    from wpu.convert import convert
    from wpu.device import HC_NOTIFY, CMD_RESUME, S_DONE, S_HOSTCALL, S_WAITING, Wpu
    ts = await _cores(dut)
    wpus = await run_jobs([lambda t=t: Wpu(t) for t in ts])
    img = convert(wasmtime.wat2wasm(RING))

    def until(f, what):
        for _ in range(3000):
            if f():
                return
        raise AssertionError(f"waited in vain: {what}")

    def body():
        ps = _spread(wpus, img, 4, 1)
        n, ws = ps[0], ps[1:]                                # the notifier; waiters on cores 1, 0, 1
        first = []

        def call(k) -> int:
            n.start("notify", k)
            return _end(n, 100_000).values[0]
        for rnd in range(12):                                # (four notifies each: a pattern strict turns lock on to)
            for i, w in enumerate(ws):                       # (in this order: 1, 2, 3)
                w.start("wait", i)
                until(lambda: w.dev.state == S_WAITING, "a wait")
            assert call(1) == 1
            up = [i for i, w in enumerate(ws) if w.dev.state != S_WAITING]
            assert up in ([0], [1]), up                      # the oldest of its core
            first.append(up[0])
            assert call(1) == 1
            assert call(-1) == 1
            assert call(-1) == 0
            assert all(_end(w, 100_000).values == (0,) for w in ws)
        assert set(first) == {0, 1}, first                   # neither core's waiters are passed over
        # a timed wait on the other core: the host's (the wait itself stops to it)
        ws[0].start("wait", 0)
        ws[1].start("wait", 1)
        until(lambda: ws[0].dev.state == ws[1].dev.state == S_WAITING, "two waits")
        ws[2].start("wait_timed", 2)
        until(lambda: ws[2].dev.state == S_WAITING, "a timed wait")
        d = n.dev
        n.start("notify", 5)
        until(lambda: d.state == S_HOSTCALL, "the host's part")
        assert d.reg("HC_KIND") == HC_NOTIFY and d.reg("WAIT_INFO") >> 8 & 31 == 2
        ws[2].dev.command(5)                                 # WAKE
        d.wr64(d.STACK, d.reg("SP"), 3)
        d.command(CMD_RESUME)
        assert _end(n, 100_000).values == (3,)
        assert all(_end(w, 100_000).kind == "ok" for w in ws)
        # an address the other core's filter keeps
        wpus[1].gset("KW", (d.reg("MEM_BASE") + 256) | 1)
        n.start("notify", 1)
        until(lambda: d.state == S_HOSTCALL, "the filter")
        d.wr64(d.STACK, d.reg("SP"), 1)
        d.command(CMD_RESUME)
        assert _end(n, 100_000).values == (1,)
        wpus[1].gset("KW", 0)
        assert call(1) == 0 and d.state == S_DONE
        _free(ps)
    await run_jobs([body])


TESTS = ["litmus", "ring", "notify"]


def caches(jobs: int) -> None:
    """The two caches: six settings, three seeds each."""
    d = BUILD / "caches"
    d.mkdir(parents=True, exist_ok=True)
    subprocess.run(["verilator", "--binary", "--timing", "-O3", "-Wno-fatal", "-Wno-DECLFILENAME", "--assert", "--x-initial",
                    "unique", "--top-module", "wpu_link_tb", str(RTL / "core/wpu_ram2.sv"), str(RTL / "core/wpu_mcache.sv"),
                    str(ROOT / "tests/rtl/wpu_link_tb.sv"), "-Mdir", str(d), "-j", str(jobs)], check=True, capture_output=True)

    def one(a) -> str:
        s, slow, slowb, hot = a
        o = subprocess.run([str(d / "Vwpu_link_tb"), f"+seed={s}", f"+slow={slow}", f"+slowb={slowb}", f"+hot={hot}", "+ops=30000"],
                           capture_output=True, text=True, timeout=300).stdout
        return next((ln for ln in o.splitlines() if ln.startswith("link:")), o[-500:])
    runs = [(s, *x) for s in (1, 2, 3) for x in ((20, 0, 0), (60, 0, 0), (8, 0, 0), (60, 0, 1), (20, 200, 1), (8, 200, 0))]
    with ThreadPoolExecutor(jobs) as ex:
        out = list(ex.map(one, runs))
    bad = [(r, o) for r, o in zip(runs, out) if not o.endswith(", 0 bad")]
    assert not bad, bad


def build(top: str = "wpu_cores_tb") -> None:
    from cocotb_tools.runner import get_runner
    from test_cores import PARAMS
    get_runner("verilator").build(
        sources=[RTL / f"core/{f}.sv" for f in ("wpu_isa_pkg", "wpu_ram2", "wpu_mcache", "wpu_icache", "wpu_fpu", "wpu_core")]
        + [RTL / "shell/axi/axil_wpu.sv", ROOT / "tests/rtl/wpu_ddr_ports_sim.sv", ROOT / "tests/rtl/wpu_cores_tb.sv"],
        hdl_toplevel=top, parameters=dict(PARAMS, CORES=2),
        build_args=["-Wall", "-Wno-DECLFILENAME", "--assert", "-O3", "--timing", "--timescale", "1ns/1ps",
                    "--x-assign", "unique", "--x-initial", "unique"], build_dir=BUILD, always=True)


def test_link_verilator():
    from cocotb_tools.runner import get_results, get_runner
    BUILD.mkdir(parents=True, exist_ok=True)
    assert sorted(TESTS) == sorted(re.findall(r"@cocotb.test\(\)\nasync def (\w+)", Path(__file__).read_text()))
    names = [x for x in os.environ.get("WPU_TESTCASE", "").split(",") if x] or ["caches", *TESTS]
    jobs = int(os.environ.get("WPU_JOBS", min(3, max(1, (os.cpu_count() or 2) - 1))))
    if "caches" in names:
        caches(jobs)
    names = [n for n in names if n != "caches"]
    if not names:
        return
    build()
    # the litmus programs in as many parts as there are simulations
    lit = [x for x in os.environ.get("WPU_LITMUS", "").split(",") if x] or list(LITMUS)
    runs = [(n, {}) for n in names if n != "litmus"]
    if "litmus" in names:
        runs = [("litmus", {"WPU_LITMUS": ",".join(lit[i::jobs])}) for i in range(min(jobs, len(lit)))] + runs

    def one(a) -> str | None:
        i, (name, env) = a
        run = BUILD / f"run-{name}-{i}"
        run.mkdir(exist_ok=True)
        (run / "results.xml").unlink(missing_ok=True)
        try:
            get_runner("verilator").test(
                hdl_toplevel="wpu_cores_tb", hdl_toplevel_lang="verilog", test_module="test_link",
                test_dir=Path(__file__).parent, build_dir=BUILD, test_filter=rf"\.{name}$",
                extra_env={"WPU_RUN_DIR": str(run), **env}, results_xml=str(run / "results.xml"), log_file=run / "sim.log")
        except SystemExit:
            log = (run / "sim.log").read_text(errors="replace").splitlines()
            return f"{name}:\n" + "\n".join([ln[:1000] for ln in log if "Error" in ln or "ERROR" in ln][:20] or log[-20:])
        if get_results(run / "results.xml")[0] != 1:
            return f"{name}: not one test ran"
        return None

    with ThreadPoolExecutor(jobs) as ex:
        bad = [e for e in ex.map(one, enumerate(runs)) if e]
    assert not bad, "\n".join(bad)
