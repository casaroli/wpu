"""Scheduling overhead against QUANTUM on the board (D-046).

Runs fib_rec(27) (fib.O2) alone and on every context at once, for each quantum, and
prints cycles per instruction and the overhead of sharing the core. Run on the board
from the directory `make board-files` fills (wpu/m4):
    sudo python3 quantum.py wpu.bit [16 64 256 1024 ...]
"""
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from pynq import Overlay  # noqa: E402
from wpu.device import Program, Wpu, pynq_transport  # noqa: E402


def main() -> int:
    bit = sys.argv[1] if len(sys.argv) > 1 else "wpu.bit"
    quanta = [int(q) for q in sys.argv[2:]] or [16, 32, 64, 128, 256, 1024, 4096]
    ol = Overlay(bit)                       # kept alive: the DDR buffer needs it
    ip = ol.ip_dict["wpu_0"]
    wpu = Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"]))
    wasm = (HERE / "programs" / "fib.O2.wasm").read_bytes()
    progs = [Program(wpu, wasm, ctx=c) for c in range(wpu.nctx)]
    print(f"{'quantum':>8} {'alone':>7} {'8 at once':>10} {'overhead':>9} {'switches':>9}")
    for q in quanta:
        wpu.gset("QUANTUM", q)
        cpi = {}
        for n in (1, wpu.nctx):
            r0 = [p.dev.retired for p in progs[:n]]
            c0, s0 = wpu.cycles, wpu.g("SWITCHES")
            for p in progs[:n]:
                p.start("fib_rec", 27)
            outs = [p.wait() for p in progs[:n]]
            assert all(o.kind == "ok" and list(o.values) == [196418] for o in outs), outs
            ret = sum(p.dev.retired - r for p, r in zip(progs[:n], r0, strict=True))
            cpi[n] = (wpu.cycles - c0) / ret
            sw = wpu.g("SWITCHES") - s0
        print(f"{q:>8} {cpi[1]:>7.3f} {cpi[wpu.nctx]:>10.3f} "
              f"{100 * (cpi[wpu.nctx] / cpi[1] - 1):>8.1f}% {sw:>9}", flush=True)
    for p in progs:
        p.close()
    del ol
    return 0


if __name__ == "__main__":
    t0 = time.monotonic()
    rc = main()
    print(f"{time.monotonic() - t0:.1f} s")
    sys.exit(rc)
