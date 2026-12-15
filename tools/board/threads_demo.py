"""R2 on the board: threads on the WPU under the Python manager (wpu.threads).

wasi-threads programs run on several hardware contexts that share their code and
linear memory: wait and notify in the core, spawns, timeouts, the rest of a notify
and memory.grow in the manager's loop. The small programs check memory as the
simulation's lockstep test does; the C (pthreads) and Rust (std::thread) programs
run with more threads and items than in simulation and must print the right sum.
A byte-enable check writes partial words of linear memory through the AXI port
(D-079). The fence and the cache's window check must never fire.

    sudo python3 threads_demo.py [--bit wpu.bit] [--dir wasi] [--threads 6] [--items 20000]

On the host, `python3 tools/board/threads_demo.py --build DIR` writes the small
programs (WAT in tests/sw/test_threads.py) to DIR as .wasm.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SMALL = ("WAKE", "TIMED", "TIMED_NOTIFY", "SPAWN3", "GROW")


def build(out: Path) -> None:
    root = HERE.parents[1]
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "sw"))
    import wasmtime
    from tests.sw import test_threads as tt
    out.mkdir(parents=True, exist_ok=True)
    for name in SMALL:
        (out / f"r2_{name.lower()}.wasm").write_bytes(wasmtime.wat2wasm(getattr(tt, name)))
    (out / "r2_plain.wasm").write_bytes(wasmtime.wat2wasm(
        '(module (memory 1) (func (export "_start")))'))
    (out / "r2_deadlock.wasm").write_bytes(wasmtime.wat2wasm(
        '(module (memory 1 1 shared) (func (export "_start") (drop (memory.atomic.wait32 '
        '(i32.const 0) (i32.const 0) (i64.const -1)))))'))


def u32s(mem: bytes, addr: int, n: int) -> list[int]:
    return [int.from_bytes(mem[addr + 4 * i:addr + 4 * i + 4], "little") for i in range(n)]


def work(i: int) -> int:
    x = i
    for _ in range(16):
        x = (x * 6364136223846793005 + 1442695040888963407) & (1 << 64) - 1
    return x >> 40


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", metavar="DIR")
    ap.add_argument("--bit", default=str(HERE / "wpu.bit"))
    ap.add_argument("--dir", default=str(HERE / "wasi"))
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--items", type=int, default=20000)
    o = ap.parse_args()
    if o.build:
        build(Path(o.build))
        return 0

    sys.path.insert(0, str(HERE))
    from pynq import Overlay
    from wpu.device import Program, Wpu, pynq_transport
    from wpu.threads import Deadlock, DeviceThreads
    from wpu.wasi import DeviceMemory, Wasi
    ov = Overlay(o.bit)
    ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
    wpu = Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"]))
    info = wpu.info()
    print(f"WPU build {info['BUILD']:#x}, version {info['VERSION']}, {info['NCTX']} contexts")
    d = Path(o.dir)
    fence0, err0 = wpu.g("FENCE"), wpu.g("MCACHE") >> 16
    ok = True

    def make(buf, args):
        return Wasi(args=args, env={"USER": "wpu"}, stdout=buf.append, stderr=buf.append,
                    clock=time.time_ns, random=lambda n: bytes(n))

    def report(name, good, run, t0, extra=""):
        nonlocal ok
        ok &= good
        print(f"{'PASS' if good else 'FAIL'} {name:<26} {time.perf_counter() - t0:7.3f} s  "
              f"{len(run.spawns)} spawns, {len(run.wakes)} host wakes, "
              f"{run.host_notifies} host notifies, {run.grows} grows{extra}")

    # 1. byte enables (D-079): partial words of linear memory, neighbours untouched
    t0 = time.perf_counter()
    p = Program(wpu, (d / "r2_plain.wasm").read_bytes())
    m = DeviceMemory(p.dev)
    base = bytes(range(256)) * 2
    m.write(0, base)
    good = True
    for addr, n in ((1, 1), (6, 2), (13, 7), (31, 1), (64, 33), (127, 3)):
        m.write(addr, bytes([0xA5]) * n)
        want = bytearray(base)
        want[addr:addr + n] = bytes([0xA5]) * n
        good &= p.memory_read(0, 512) == bytes(want)
        m.write(addr, base[addr:addr + n])
    good &= p.memory_read(0, 512) == base
    p.close()
    ok &= good
    print(f"{'PASS' if good else 'FAIL'} {'byte enables':<26} {time.perf_counter() - t0:7.3f} s")

    # 2. the small programs, with the simulation's checks
    # WAKE: each waiter woken once, by notify ("ok"). The order is the order they
    # waited in, which the board cannot see (a quantum may end between a thread's
    # arrival and its wait); simulation checks oldest first against the commit log.
    checks = {
        "WAKE": (1, lambda m: u32s(m, 16, 3) == [0, 0, 0]
                 and sorted(u32s(m, 32, 3)) == [0, 1, 2]),
        "TIMED": (1, lambda m: u32s(m, 16, 3) == [2, 1, 2]),
        "TIMED_NOTIFY": (1, lambda m: u32s(m, 8, 1) == [2] and u32s(m, 16, 2) == [0, 0]),
        "SPAWN3": (1, lambda m: u32s(m, 0, 3) == [1, 2, 0xFFFF_FFFF]),
        "GROW": (4, lambda m: len(m) == 2 * 65536 and u32s(m, 4, 1) == [2]
                 and u32s(m, 65536, 2) == [100, 101]),
    }
    for name in SMALL:
        pages, check = checks[name]
        kw = {"max_threads": 3} if name == "SPAWN3" else {}
        t0 = time.perf_counter()
        run = DeviceThreads(wpu, (d / f"r2_{name.lower()}.wasm").read_bytes(), make([], ["t"]),
                            max_pages=pages, **kw)
        code = run.run()
        mem = run.main.memory_read(0, run.main.dev.reg("MEM"))
        good = code == 0 and check(mem)
        report(name.lower(), good, run, t0,
               f", wake order {u32s(mem, 32, 3)}" if name == "WAKE" else "")
        if not good:
            print(f"        exit {code}, memory words 0..11: {u32s(mem, 0, 12)}")
        run.close()

    # 3. a wait nobody can end is reported, not hung
    t0 = time.perf_counter()
    dl = DeviceThreads(wpu, (d / "r2_deadlock.wasm").read_bytes(), make([], ["t"]), max_pages=1)
    try:
        dl.run(budget_s=10)
        good = False
    except Deadlock:
        good = True
    report("deadlock", good, dl, t0)
    dl.close()

    # 4. unmodified threaded programs, bigger than in simulation
    nt, ni = o.threads, o.items
    total = sum(work(i) for i in range(ni))
    for prog, want, pages in (
            ("pthreads", f"{nt} threads, {ni} items ({ni} by the workers): sum {total}, "
                         "correct\n", 64),
            ("threads", f"{nt} threads, {ni} items: sum {total}, correct\n", 512)):
        out: list = []
        t0 = time.perf_counter()
        sw0 = wpu.g("SWITCHES")
        run = DeviceThreads(wpu, (d / f"{prog}.wasm").read_bytes(),
                            make(out, [prog, str(nt), str(ni)]), max_pages=pages)
        code = run.run(budget_s=600)
        text = b"".join(out).decode(errors="replace")
        report(f"{prog} {nt}x{ni}", (code, text) == (0, want), run, t0,
               f", {wpu.g('SWITCHES') - sw0} switches, "
               f"{run.main.dev.reg('MEM') >> 16} pages")
        if (code, text) != (0, want):
            print(f"        exit {code}: {text!r}")
        run.close()

    fence, err = wpu.g("FENCE") - fence0, (wpu.g("MCACHE") >> 16) - err0
    print(f"\nfence blocks {fence}, DDR window errors {err}")
    ok &= fence == 0 and err == 0
    print("R2 THREADS", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
