#!/usr/bin/env python3
"""Convert Wasm modules and components to WPU images (.wpu) for the native manager (sw/wpu-mgr),
which only loads; the converter runs here, offline.

    .venv/bin/python tools/wpu_convert.py IN.wasm [IN2.wasm ...] -o OUTDIR
    .venv/bin/python tools/wpu_convert.py IN.wasm -o OUT.wpu
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sw"))
from wpu.compose import file_bytes  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--floats", choices=("unit", "soft"), default="unit",
                    help="on the core's float unit, or in software for a core without it (D-108)")
    o = ap.parse_args()
    out = Path(o.out)
    for i in o.inputs:
        src = Path(i)
        dst = out if out.suffix == ".wpu" else out / (src.stem + ".wpu")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(file_bytes(src.read_bytes(), o.floats))
        print(f"{src} -> {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
