"""R1 demo, ON THE BOARD: unmodified WASI programs, isolated, many at once.

Seven tenants share the WPU, one hardware context each, all running at the same time:
an ordinary C program (wasi-sdk) twice with different input, an ordinary Rust program
twice, a hand-written one, and two hostile ones (one walks out of its memory, one
never stops). Every well-behaved tenant must print exactly what it prints when it
runs alone; the hostile ones must end in a trap without touching anyone else; the
fence and the cache's window check must never fire.

    sudo python3 wasi_demo.py [--bit wpu.bit] [--dir wasi]
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "sw"))
sys.path.insert(0, str(HERE.parents[1] / "sw"))
from wpu.device import Wpu, pynq_transport  # noqa: E402
from wpu.model import TrapError  # noqa: E402
from wpu.wasi import Wasi, load_device, start_device  # noqa: E402

TEXT_A = (b"It was the best of times, it was the worst of times, it was the age of "
          b"wisdom, it was the age of foolishness, it was the epoch of belief\n")
TEXT_B = b"to be or not to be that is the question whether tis nobler in the mind\n"

# name, program, argv, stdin, fuel (None: unlimited), expect ("ok" or a trap name)
TENANTS = [
    ("C text A", "textstats", ["textstats"], TEXT_A, None, "ok"),
    ("C text B", "textstats", ["textstats"], TEXT_B, None, "ok"),
    ("Rust 20000", "primes", ["primes", "20000"], b"", None, "ok"),
    ("Rust 3000", "primes", ["primes", "3000"], b"", None, "ok"),
    ("WAT hello", "hello", ["hello", "a1"], b"stdin line\n", None, "ok"),
    ("snoop", "snoop", ["snoop"], b"", None, "OOB_MEMORY"),
    ("spin", "spin", ["spin"], b"", 200_000_000, "FUEL"),
]


class Run:
    def __init__(self, spec):
        self.name, self.prog, self.argv, self.stdin, self.fuel, self.expect = spec
        self.out: list[bytes] = []
        self.wasi = Wasi(args=self.argv, env={"USER": "wpu"}, stdin=self.stdin,
                         stdout=self.out.append, stderr=self.out.append,
                         clock=lambda: 1_800_000_000 * 10**9,
                         random=lambda n: bytes((37 * i + 11) & 255 for i in range(n)))
        self.result = None
        self.seconds = 0.0
        self.p = None

    def go(self):
        t0 = time.perf_counter()
        try:
            if self.fuel is None:
                self.result = ("ok", start_device(self.p, self.wasi))
            else:
                self.p.invoke("_start", fuel=self.fuel)
                self.result = ("ok", 0)
        except TrapError as e:
            self.result = (e.code.name, None)
        self.seconds = time.perf_counter() - t0

    @property
    def text(self) -> bytes:
        return b"".join(self.out)


def load(wpu, runs, mods, ctx0=0):
    for i, r in enumerate(runs):
        r.p = load_device(wpu, mods[r.prog], r.wasi, max_pages=64, ctx=ctx0 + i)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bit", default=str(HERE / "wpu.bit"))
    ap.add_argument("--dir", default=str(HERE / "wasi"))
    o = ap.parse_args()
    from pynq import Overlay
    ov = Overlay(o.bit)
    ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
    wpu = Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"]))
    info = wpu.info()
    print(f"WPU build {info['BUILD']:#x}, {info['NCTX']} contexts, code pool "
          f"{info['CODE_MAX'] >> 10} KiB, memory window {info['MEM_MAX'] >> 20} MiB in DDR")
    mods = {p: (Path(o.dir) / f"{p}.wasm").read_bytes() for p in {t[1] for t in TENANTS}}

    # 1. each well-behaved tenant alone, for reference
    alone = {}
    for spec in TENANTS:
        if spec[5] != "ok":
            continue
        r = Run(spec)
        load(wpu, [r], mods)
        r.go()
        r.p.close()
        alone[r.name] = (r.result, r.text)
        print(f"  alone: {r.name:<11} {r.result} {r.seconds:6.2f} s")

    # 2. all of them at once
    runs = [Run(s) for s in TENANTS]
    load(wpu, runs, mods)
    fence0, sw0 = wpu.g("FENCE"), wpu.g("SWITCHES")
    t0 = time.perf_counter()
    ts = [threading.Thread(target=r.go) for r in runs]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    wall = time.perf_counter() - t0
    ok = True
    print(f"\nall {len(runs)} at once: {wall:.2f} s, {wpu.g('SWITCHES') - sw0} context switches\n")
    for r in runs:
        d = r.p.dev
        line = (f"[{d.index}] {r.name:<11} {str(r.result):<20} {d.retired:>10} insns "
                f"{r.seconds:6.2f} s  host calls {sum(r.wasi.calls.values())}")
        if r.expect == "ok":
            good = (r.result, r.text) == alone[r.name]
        else:
            good = r.result[0] == r.expect
        ok &= good
        print(("PASS " if good else "FAIL ") + line)
        for ln in r.text.decode(errors="replace").splitlines()[:4]:
            print(f"        | {ln}")
    fence = wpu.g("FENCE") - fence0
    err = wpu.g("MCACHE") >> 16
    print(f"\nfence blocks {fence}, DDR window errors {err}")
    ok &= fence == 0 and err == 0
    for r in runs:
        r.p.close()
    print("R1 DEMO", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
