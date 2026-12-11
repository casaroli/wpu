"""Command line: python -m wpu {convert,disasm,run} ..."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import isa
from .convert import ConvertError, convert
from .image import Image
from .model import Context, TrapError


def _load_image(path: str) -> Image:
    data = Path(path).read_bytes()
    if data[:4] == b"\0asm":
        return convert(data)
    return Image.from_bytes(data)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wpu")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("convert", help="convert a .wasm module into a WPU image")
    c.add_argument("wasm")
    c.add_argument("-o", "--output")
    c.add_argument("--debug", action="store_true", help="mark as a debug image")
    d = sub.add_parser("disasm", help="disassemble a WPU image (or a .wasm, converted first)")
    d.add_argument("image")
    r = sub.add_parser("run", help="run an exported function on the reference model")
    r.add_argument("image")
    r.add_argument("func")
    r.add_argument("args", nargs="*", type=lambda s: int(s, 0))
    r.add_argument("--trace", action="store_true", help="print the commit log")
    r.add_argument("--fuel", type=int)
    a = ap.parse_args(argv)

    try:
        if a.cmd == "convert":
            img = convert(Path(a.wasm).read_bytes(), debug=a.debug)
            out = a.output or str(Path(a.wasm).with_suffix(".wpu"))
            Path(out).write_bytes(img.to_bytes())
            print(f"{out}: {len(img.code)} bytes of code, {len(img.funcs)} functions, "
                  f"{len(img.imports)} imports")
        elif a.cmd == "disasm":
            img = _load_image(a.image)
            entries = {f.entry_pc: f for f in img.funcs}
            names = {e.index: e.name for e in img.exports if e.kind == 0}
            lines = isa.disasm(img.code, img.pcmap).splitlines()
            for line in lines:
                pc = int(line.split()[0], 16)
                if pc in entries:
                    f = entries[pc]
                    nm = names.get(f.wasm_index, "")
                    print(f"\nfunc {f.wasm_index} {nm} {img.types[f.type_id]}:")
                print(line)
        elif a.cmd == "run":
            img = _load_image(a.image)
            ctx = Context(img, fuel=a.fuel, trace=print if a.trace else None)
            print(ctx.invoke(a.func, a.args))
    except ConvertError as e:
        print(f"conversion failed: {e}", file=sys.stderr)
        return 2
    except TrapError as e:
        print(e, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
