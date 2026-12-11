#!/usr/bin/env python3
"""M3 board test: core v0 on the Ultra96-v2. Runs ON THE BOARD, as root, in the PYNQ venv
(`make board-test` copies everything and starts it):

    python3 wpu_board.py <wpu.bit> <build_id_hex> [--every N] [--json out.json]

1. Load the overlay; check ID, VERSION, BUILD and the capacities; measure the PL clock.
2. Known-answer programs (fib, crc32, sha256, sort compiled from C): results equal
   Python's own zlib/hashlib/fib; instructions per second on the device.
3. Debug session (tests/programs/debug_demo.wasm): step, reverse step and jumps agree
   with the model's state at every instruction count; host calls are never re-run.
4. The recorded M1 corpus, replayed on the model and the device call by call (outcome,
   commit signature, retired count, globals, memory size, all of linear memory).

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

from wpu.device import (CORE_ID, MMIOTransport, Device, Program, ReplayStats,  # noqa: E402
                        S_DONE, Mismatch, replay)
from wpu.model import Context  # noqa: E402

failures = 0
results: dict = {}


def check(ok: bool, what: str) -> bool:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {what}", flush=True)
    return ok


def open_device(bit: str) -> Device:
    from pynq import MMIO, Overlay
    t0 = time.monotonic()
    ol = Overlay(bit)
    ip = ol.ip_dict["wpu_0"]
    base, size = ip["phys_addr"], ip["addr_range"]
    print(f"overlay loaded in {time.monotonic() - t0:.2f} s; wpu_0 at {base:#x}, "
          f"{size >> 20} MiB window")
    return Device(MMIOTransport(MMIO(base, size)))


def identity(dev: Device, build_id: int) -> None:
    print("1. identity and clock")
    info = dev.info()
    results["info"] = info
    check(info["ID"] == CORE_ID, f"ID {info['ID']:#010x}")
    check(info["VERSION"] == 3, f"VERSION {info['VERSION']}")
    check(info["BUILD"] == build_id, f"BUILD {info['BUILD']:#010x} (want {build_id:#010x})")
    print(f"  info capacities: code {info['CODE_MAX'] >> 10} KiB, stack {info['STACK_MAX']} slots, "
          f"{info['CSTACK_MAX']} frames, {info['GLOBALS_MAX']} globals, "
          f"{info['TABLE_MAX']} table entries, memory {info['MEM_MAX'] >> 10} KiB")
    c0, t0 = dev.cycles, time.monotonic()
    time.sleep(1.0)
    c1, t1 = dev.cycles, time.monotonic()
    mhz = (c1 - c0) / (t1 - t0) / 1e6
    results["clock_mhz"] = round(mhz, 2)
    check(abs(mhz - 100.0) < 1.0, f"core clock measured with CYCLES: {mhz:.2f} MHz")
    n = 20000
    t0 = time.monotonic()
    for _ in range(n):
        dev.reg("PC")
    us = (time.monotonic() - t0) / n * 1e6
    results["mmio_read_us"] = round(us, 2)
    print(f"  info register read from Python: {us:.2f} us")


def programs(dev: Device) -> None:
    print("2. known-answer programs")
    bench = []

    def timed(p: Program, name, *args):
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
        p = Program(dev, wasm)
        check(timed(p, "fib_rec", 25) == [fib(25)], f"fib.{opt} fib_rec(25) = {fib(25)}")
        check(timed(p, "fib_iter", 93) == [fib(93)], f"fib.{opt} fib_iter(93)")

        p = Program(dev, (HERE / "programs" / f"crc32.{opt}.wasm").read_bytes())
        p.invoke("init")
        p.invoke("fill", 1234, 4096)
        data = p.memory_read(p.invoke("buf_ptr")[0], 4096)
        check(timed(p, "crc32", 4096) == [zlib.crc32(data)], f"crc32.{opt} of 4 KiB = zlib.crc32")

        p = Program(dev, (HERE / "programs" / f"sha256.{opt}.wasm").read_bytes())
        ok = True
        for ln in (0, 55, 56, 1000, 4096):
            p.invoke("fill", ln)
            timed(p, "sha256", ln)
            d = p.memory_read(p.invoke("digest_ptr")[0], 32)
            ok &= d == hashlib.sha256(bytes((i * 7 + 3) & 0xFF for i in range(ln))).digest()
        check(ok, f"sha256.{opt} of 0..4096 bytes = hashlib.sha256")

        p = Program(dev, (HERE / "programs" / f"sort.{opt}.wasm").read_bytes())
        check(timed(p, "run", 9, 2048)[0] != 0, f"sort.{opt} run(9, 2048) sorted")
    results["bench"] = bench
    for b in bench:
        print(f"  info {b['call']:<22} {b['instructions']:>9} instructions "
              f"{b['cpi']:>6} cycles each, {b['minstr_per_s']:>5} M instructions/s")


def debug(dev: Device) -> None:
    print("3. debug session: step, checkpoints, reverse step")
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

    p = Program(dev, img, imports={"env.h": h})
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
          and dev.rd64(0x0200_0000, 0) & 0xFFFF_FFFF == result[0], f"result {result[0]}")
    check(calls == list(range(n)), "host function ran once per call; replays used the log")
    results["debug"] = dict(instructions=total, checkpoints=len(s.checkpoints),
                            seconds=round(dt, 2))
    print(f"  info {2 * total + 8} stops in {dt:.1f} s, {len(s.checkpoints)} checkpoints")


def corpus(dev: Device, every: int) -> None:
    print("4. M1 corpus: model and device call by call")
    import pickle
    recs = pickle.loads((HERE / "m1.pkl").read_bytes())[::every]
    stats = ReplayStats()
    errors = []
    t0 = time.monotonic()
    for i, rec in enumerate(recs):
        try:
            replay(dev, rec, stats)
        except Mismatch as e:
            errors.append(f"{rec.name}: {e}")
            print(f"  FAIL {rec.name}: {e}", flush=True)
        except Exception:
            errors.append(f"{rec.name}: {traceback.format_exc()}")
            print(f"  FAIL {rec.name}: {traceback.format_exc()}", flush=True)
        if i % 100 == 0:
            print(f"  .. {i}/{len(recs)} records, {stats.calls} calls, {stats.retired} "
                  f"instructions, {time.monotonic() - t0:.0f} s", flush=True)
    dt = time.monotonic() - t0
    results["corpus"] = dict(records=len(recs), contexts=stats.jobs, clamped=stats.clamped,
                             calls=stats.calls, instructions=stats.retired, cycles=stats.cycles,
                             skipped=stats.skipped, errors=len(errors), seconds=round(dt))
    check(not errors and stats.calls > 0,
          f"{stats.jobs} contexts ({stats.clamped} with board limits), {stats.calls} calls, "
          f"{stats.retired} instructions: outcomes, signatures, globals and memory equal "
          f"({len(errors)} failures)")
    print(f"  info {stats.cycles / max(1, stats.retired):.2f} cycles per instruction; "
          f"skipped {stats.skipped}; {dt:.0f} s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("bit")
    ap.add_argument("build_id")
    ap.add_argument("--every", type=int, default=1, help="replay every n-th corpus record")
    ap.add_argument("--skip", default="", help="comma list of parts to skip: programs,debug,corpus")
    ap.add_argument("--json", default="board-results.json")
    a = ap.parse_args()
    skip = set(filter(None, a.skip.split(",")))
    dev = open_device(a.bit)
    identity(dev, int(a.build_id, 16))
    for name, fn in (("programs", lambda: programs(dev)), ("debug", lambda: debug(dev)),
                     ("corpus", lambda: corpus(dev, a.every))):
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
