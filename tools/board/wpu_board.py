#!/usr/bin/env python3
"""M4 board test: the 8-context WPU on the Ultra96-v2. Runs ON THE BOARD, as root, in
the PYNQ venv (`make board-test` copies everything and starts it):

    python3 wpu_board.py <wpu.bit> <build_id_hex> [--every N] [--lanes L] [--json out.json]

1. Load the overlay; check ID, VERSION, BUILD, NCTX and the pools; measure the PL clock.
2. Known-answer programs (fib, crc32, sha256, sort compiled from C): results equal
   Python's own zlib/hashlib/fib; instructions per second on the device.
3. Isolation (wpu.tenants): three well-behaved and five hostile tenants in all eight
   contexts at once; each hostile one is stopped by its own check, and every tenant
   equals that module alone on the model. Then eight copies of one program at once:
   aggregate throughput and scheduling overhead.
4. Debug session (tests/programs/debug_demo.wasm): step, reverse step and jumps agree
   with the model's state at every instruction count; host calls are never re-run.
5. The recorded M1 corpus on L contexts side by side (threads), replayed on the model
   and the device call by call (outcome, commit signature, retired count, globals,
   memory size, all of linear memory).

Exit status 0 means every check passed. Needs: this directory with wpu/ (sw/wpu),
tests/common/record.py, m1.pkl, programs/*.wasm and debug_demo.wasm.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import traceback
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]

from wpu.device import (CORE_ID, VERSION, Mismatch, Program, pynq_transport,  # noqa: E402
                        ReplayStats, S_DONE, Wpu, replay, run_parallel)
from wpu.model import Context  # noqa: E402

failures = 0
results: dict = {}
_overlay = None


def check(ok: bool, what: str) -> bool:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {what}", flush=True)
    return ok


def open_device(bit: str) -> Wpu:
    from pynq import Overlay
    t0 = time.monotonic()
    ol = Overlay(bit)
    ip = ol.ip_dict["wpu_0"]
    base, size = ip["phys_addr"], ip["addr_range"]
    print(f"overlay loaded in {time.monotonic() - t0:.2f} s; wpu_0 at {base:#x}, "
          f"{size >> 20} MiB window")
    # keep the overlay for the whole run: the DDR buffer (allocate) needs its device
    global _overlay
    _overlay = ol
    return Wpu(pynq_transport(base, size))


def identity(wpu: Wpu, build_id: int) -> None:
    print("1. identity and clock")
    info = wpu.info()
    results["info"] = info
    check(info["ID"] == CORE_ID, f"ID {info['ID']:#010x}")
    check(info["VERSION"] == VERSION, f"VERSION {info['VERSION']}")
    check(info["BUILD"] == build_id, f"BUILD {info['BUILD']:#010x} (want {build_id:#010x})")
    check(info["NCTX"] == 8, f"{info['NCTX']} hardware contexts")
    print(f"  info pools: code {info['CODE_MAX'] >> 10} KiB, stack {info['STACK_MAX']} slots, "
          f"{info['CSTACK_MAX']} frames, {info['GLOBALS_MAX']} globals, "
          f"{info['TABLE_MAX']} table entries, memory {info['MEM_MAX'] >> 10} KiB")
    c0, t0 = wpu.cycles, time.monotonic()
    time.sleep(1.0)
    c1, t1 = wpu.cycles, time.monotonic()
    mhz = (c1 - c0) / (t1 - t0) / 1e6
    results["clock_mhz"] = round(mhz, 2)
    check(abs(mhz - 100.0) < 1.0, f"core clock measured with CYCLES: {mhz:.2f} MHz")
    n = 20000
    t0 = time.monotonic()
    for _ in range(n):
        wpu.g("CUR")
    us = (time.monotonic() - t0) / n * 1e6
    results["mmio_read_us"] = round(us, 2)
    print(f"  info register read from Python: {us:.2f} us")


def programs(wpu: Wpu) -> None:
    print("2. known-answer programs")
    bench = []

    def timed(p: Program, name, *args):
        dev = p.dev
        c0, r0, t0 = dev.cycles, dev.retired, time.monotonic()
        out = p.invoke(name, *args)
        dt = time.monotonic() - t0
        cyc, ret = dev.cycles - c0, dev.retired - r0
        bench.append(dict(call=f"{name}{args}", instructions=ret, cycles=cyc,
                          cpi=round(cyc / max(ret, 1), 2), seconds=round(dt, 4),
                          minstr_per_s=round(ret / dt / 1e6, 2)))
        return out

    def fib(n):
        a, b = 0, 1
        for _ in range(n):
            a, b = b, a + b
        return a

    for opt in ("O0", "O2"):
        wasm = (HERE / "programs" / f"fib.{opt}.wasm").read_bytes()
        p = Program(wpu, wasm)
        check(timed(p, "fib_rec", 25) == [fib(25)], f"fib.{opt} fib_rec(25) = {fib(25)}")
        check(timed(p, "fib_iter", 93) == [fib(93)], f"fib.{opt} fib_iter(93)")
        p.close()

        p = Program(wpu, (HERE / "programs" / f"crc32.{opt}.wasm").read_bytes())
        p.invoke("init")
        p.invoke("fill", 1234, 4096)
        data = p.memory_read(p.invoke("buf_ptr")[0], 4096)
        check(timed(p, "crc32", 4096) == [zlib.crc32(data)], f"crc32.{opt} of 4 KiB = zlib.crc32")
        p.close()

        p = Program(wpu, (HERE / "programs" / f"sha256.{opt}.wasm").read_bytes())
        ok = True
        for ln in (0, 55, 56, 1000, 4096):
            p.invoke("fill", ln)
            timed(p, "sha256", ln)
            d = p.memory_read(p.invoke("digest_ptr")[0], 32)
            ok &= d == hashlib.sha256(bytes((i * 7 + 3) & 0xFF for i in range(ln))).digest()
        check(ok, f"sha256.{opt} of 0..4096 bytes = hashlib.sha256")
        p.close()

        p = Program(wpu, (HERE / "programs" / f"sort.{opt}.wasm").read_bytes())
        check(timed(p, "run", 9, 2048)[0] != 0, f"sort.{opt} run(9, 2048) sorted")
        p.close()
    results["bench"] = bench
    for b in bench:
        print(f"  info {b['call']:<22} {b['instructions']:>9} instructions "
              f"{b['cpi']:>6} cycles each, {b['minstr_per_s']:>5} M instructions/s")


def isolation(wpu: Wpu) -> None:
    print("3. isolation: eight tenants in eight contexts at once")
    from wpu import tenants
    modules = {t.name: (HERE / "programs" / (f"{t.name}.O2.wasm" if t.name in ("fib", "crc32")
                                            else f"{t.name}.wasm")).read_bytes()
               for t in tenants.TENANTS}
    printed = []
    progs = tenants.load(wpu, modules, printed)
    sw0, f0, c0, t0 = wpu.g("SWITCHES"), wpu.g("FENCE"), wpu.cycles, time.monotonic()
    out = tenants.run(wpu, progs)
    dt = time.monotonic() - t0
    try:
        rep = tenants.verify(modules, progs, out)
        ok, why = True, ""
    except Mismatch as e:
        rep, ok, why = [f"{n}: {o}" for n, o in out.items()], False, str(e)
    for line in rep:
        print(f"  info {line}")
    check(ok, "every hostile tenant stopped by its own check; every tenant equals its "
              "module alone on the model (outcome, commit signature, memory)" + why)
    check(sorted(printed) == [(2, 25)] * 3 + [(5, 21)],
          f"only granted imports reached the host: {sorted(set(printed))}")
    fence = wpu.g("FENCE") - f0
    check(fence == 0, f"address fence never had to block an access ({fence})")
    results["isolation"] = dict(outcomes={n: str(o) for n, o in out.items()},
                                switches=wpu.g("SWITCHES") - sw0, cycles=wpu.cycles - c0,
                                seconds=round(dt, 4))
    for p in progs.values():
        p.close()

    # eight copies of one program at once vs one alone: aggregate throughput
    wasm = (HERE / "programs" / "fib.O2.wasm").read_bytes()
    progs = [Program(wpu, wasm, ctx=c) for c in range(wpu.nctx)]
    want = [196418]                                     # fib(27)
    rows = {}
    for n in (1, wpu.nctx):
        r0 = [p.dev.retired for p in progs[:n]]
        c0, t0 = wpu.cycles, time.monotonic()
        for p in progs[:n]:
            p.start("fib_rec", 27)
        outs = [p.wait() for p in progs[:n]]
        dt, cyc = time.monotonic() - t0, wpu.cycles - c0
        ret = sum(p.dev.retired - r for p, r in zip(progs[:n], r0, strict=True))
        check(all(o.kind == "ok" and list(o.values) == want for o in outs),
              f"{n} x fib_rec(27) at once: every result right")
        rows[n] = dict(instructions=ret, cycles=cyc, seconds=round(dt, 4),
                       cpi=round(cyc / ret, 3), minstr_per_s=round(ret / dt / 1e6, 2))
        print(f"  info {n} at once: {ret} instructions in {cyc} cycles "
              f"({cyc / ret:.3f} cycles each), {ret / dt / 1e6:.2f} M instructions/s wall")
    over = rows[wpu.nctx]["cpi"] / rows[1]["cpi"] - 1
    print(f"  info scheduling overhead with {wpu.nctx} contexts: {100 * over:.1f} % "
          f"(quantum {wpu.g('QUANTUM')})")
    results["parallel"] = rows
    for p in progs:
        p.close()


def debug(wpu: Wpu) -> None:
    print("4. debug session: step, checkpoints, reverse step")
    from wpu.convert import convert
    img = convert((HERE / "debug_demo.wasm").read_bytes())
    n = 12
    expect = {}
    ctx = Context(img, imports={0: lambda a: [a[0] * 3 + 1]}, sign=True,
                  trace=lambda line: expect.__setitem__(ctx.retired, (ctx.sp, ctx.signature)))
    result = ctx.invoke("run", [n])
    total = ctx.retired
    calls = []

    def h(args):
        calls.append(args[0])
        return [args[0] * 3 + 1]

    p = Program(wpu, img, imports={"env.h": h})
    dev = p.dev
    t0 = time.monotonic()
    s = p.debug("run", n, checkpoint_every=16)
    bad = []

    def at(k):
        got = (s.retired, dev.reg("SP"), dev.reg64("SIG"))
        if got != (k,) + expect.get(k, (None, None)):
            bad.append((k, got, expect.get(k)))

    for k in range(1, total):
        s.step()
        at(k)
    for k in range(total - 2, 0, -1):
        s.reverse_step()
        at(k)
    for k in (57, 3, total - 1, 20, 21, 100, 99, 1):
        s.goto(k)
        at(k)
    st = s.cont()
    dt = time.monotonic() - t0
    check(not bad, f"{total} instructions: forward, backward and 8 jumps agree with the model "
                   f"({len(bad)} differences{': ' + str(bad[:3]) if bad else ''})")
    check(st == S_DONE and dev.retired == total and dev.reg64("SIG") == ctx.signature,
          "continue to the end: same retired count and commit signature")
    check(p.memory_read(0, 4) == (1).to_bytes(4, "little")
          and dev.rd64(dev.STACK, 0) & 0xFFFF_FFFF == result[0], f"result {result[0]}")
    check(calls == list(range(n)), "host function ran once per call; replays used the log")
    results["debug"] = dict(instructions=total, checkpoints=len(s.checkpoints),
                            seconds=round(dt, 2))
    print(f"  info {2 * total + 8} stops in {dt:.1f} s, {len(s.checkpoints)} checkpoints")
    p.close()


def corpus(wpu: Wpu, every: int, lanes: int) -> None:
    print(f"5. M1 corpus on {lanes} contexts side by side: model and device call by call")
    import pickle
    recs = pickle.loads((HERE / "m1.pkl").read_bytes())[::every]
    devs = wpu.carve(lanes)
    stats = [ReplayStats() for _ in devs]
    errors = []
    t0 = time.monotonic()

    def lane(k):
        def f():
            mine = recs[k::lanes]
            for i, rec in enumerate(mine):
                try:
                    replay(devs[k], rec, stats[k])
                except Mismatch as e:
                    errors.append(f"{rec.name}: {e}")
                    print(f"  FAIL {rec.name}: {e}", flush=True)
                except Exception:
                    errors.append(f"{rec.name}: {traceback.format_exc()}")
                    print(f"  FAIL {rec.name}: {traceback.format_exc()}", flush=True)
                if k == 0 and i % 50 == 0:
                    print(f"  .. lane 0: {i}/{len(mine)} records, {stats[k].calls} calls, "
                          f"{time.monotonic() - t0:.0f} s", flush=True)
        return f
    run_parallel([lane(k) for k in range(lanes)])
    for d in devs:
        d.release()
    dt = time.monotonic() - t0
    st = ReplayStats()
    for x in stats:
        st.add(x)
    results["corpus"] = dict(records=len(recs), lanes=lanes, contexts=st.jobs,
                             clamped=st.clamped, calls=st.calls, instructions=st.retired,
                             cycles=st.cycles, skipped=st.skipped, errors=len(errors),
                             seconds=round(dt))
    check(not errors and st.calls > 0,
          f"{st.jobs} contexts ({st.clamped} with board limits), {st.calls} calls, "
          f"{st.retired} instructions: outcomes, signatures, globals and memory equal "
          f"({len(errors)} failures)")
    print(f"  info {st.cycles / max(1, st.retired):.2f} cycles per instruction in the core; "
          f"skipped {st.skipped}; {dt:.0f} s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bit")
    ap.add_argument("build_id")
    ap.add_argument("--every", type=int, default=1, help="replay every n-th corpus record")
    ap.add_argument("--lanes", type=int, default=2, help="contexts the corpus runs on at once")
    ap.add_argument("--skip", default="",
                    help="comma list of parts to skip: programs,isolation,debug,corpus")
    ap.add_argument("--json", default="board-results.json")
    a = ap.parse_args()
    skip = set(filter(None, a.skip.split(",")))
    wpu = open_device(a.bit)
    identity(wpu, int(a.build_id, 16))
    for name, fn in (("programs", lambda: programs(wpu)), ("isolation", lambda: isolation(wpu)),
                     ("debug", lambda: debug(wpu)),
                     ("corpus", lambda: corpus(wpu, a.every, a.lanes))):
        if name not in skip:
            try:
                fn()
            except Exception:
                check(False, f"{name}: {traceback.format_exc()}")
    results["failures"] = failures
    Path(a.json).write_text(json.dumps(results, indent=1, default=str))
    print("PASS" if failures == 0 else f"FAIL ({failures})")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
