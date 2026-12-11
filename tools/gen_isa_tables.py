#!/usr/bin/env python3
"""Regenerate the opcode and trap tables in docs/isa.md from sw/wpu/isa.py.

    .venv/bin/python tools/gen_isa_tables.py          # rewrite docs/isa.md
    .venv/bin/python tools/gen_isa_tables.py --check  # exit 1 if it is out of date
"""

from __future__ import annotations

import sys
from pathlib import Path

from wpu import isa

DOC = Path(__file__).resolve().parents[1] / "docs" / "isa.md"
BEGIN, END = "<!-- BEGIN GENERATED: opcodes -->", "<!-- END GENERATED: opcodes -->"


def tables() -> str:
    out = []
    cur = None
    for o in sorted(isa.OPS.values(), key=lambda o: (o.cls, o.op)):
        if o.cls != cur:
            cur = o.cls
            out += ["", f"**{o.cls.name}** (class {int(o.cls)})", "",
                    "| op | opcode (bits 11:2) | name | from Wasm | fields | stack |",
                    "|---|---|---|---|---|---|"]
        w = f"`0x{o.wasm:02X}`" if o.wasm is not None else "WPU only"
        st = "variable" if o.pops < 0 or o.pushes < 0 else f"−{o.pops} +{o.pushes}"
        fields = {"I": "imm64 (128-bit form)"}.get(o.fields, o.fields or "–")
        out.append(f"| {o.op} | `0x{o.code:03X}` | `{o.name}` | {w} | {fields} | {st} |")
    out += ["", "**Trap codes**", "", "| code | name |", "|---|---|"]
    out += [f"| {int(t)} | `{t.name}` |" for t in isa.Trap]
    return "\n".join(out) + "\n"


def main() -> int:
    text = DOC.read_text()
    a, b = text.index(BEGIN) + len(BEGIN), text.index(END)
    new = text[:a] + "\n" + tables() + text[b:]
    if "--check" in sys.argv:
        if new != text:
            print("docs/isa.md is out of date: run tools/gen_isa_tables.py")
            return 1
        return 0
    DOC.write_text(new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
