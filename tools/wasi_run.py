"""Run a wasip1 command on the reference model (default) or on the board's WPU.

    python tools/wasi_run.py [--board] [--env K=V ...] [--stdin FILE|-] prog.wasm [args...]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw"))
from wpu.wasi import Wasi, run_device, run_model  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="store_true", help="run in a hardware context (PYNQ)")
    ap.add_argument("--bit", default="wpu.bit")
    ap.add_argument("--env", action="append", default=[])
    ap.add_argument("--pages", type=int, default=256)
    ap.add_argument("--stdin", help="file for the program's stdin ('-': this stdin)")
    ap.add_argument("prog")
    ap.add_argument("args", nargs="*")
    o = ap.parse_args()
    env = dict(e.split("=", 1) for e in o.env)
    stdin = (b"" if o.stdin is None else sys.stdin.buffer.read() if o.stdin == "-"
             else Path(o.stdin).read_bytes())
    mod = Path(o.prog).read_bytes()
    w = Wasi(args=[Path(o.prog).stem, *o.args], env=env, stdin=stdin)
    t0 = time.perf_counter()
    if o.board:
        from pynq import Overlay
        from wpu.device import Wpu, pynq_transport
        ov = Overlay(o.bit)
        ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
        code, p = run_device(Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"])), mod, w,
                             max_pages=o.pages, keep=True)
        extra = f", {p.dev.retired} instructions, {p.dev.cycles} cycles"
        p.close()
    else:
        code, extra = run_model(mod, w, max_pages=o.pages), ""
    print(f"[exit {code}; {time.perf_counter() - t0:.2f} s{extra}; host calls {w.calls}]",
          file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
