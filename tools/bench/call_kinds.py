#!/usr/bin/env python3
"""What would a call in hardware have to carry? (docs/r4.md §7)

Sorts the functions which components import by what their types need of the canonical
ABI. The sample is the WASI interfaces the programs given import: real interfaces, but an
operating system's, so rich in handles; a library's would have more lists and strings.

    .venv/bin/python tools/bench/call_kinds.py build/board/wasi/p[23]/*.wasm
"""

import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sw"))
from wpu import compose

ORDER = ["values only", "and flat lists or strings", "and borrowed handles", "an owned handle moves",
         "a list with lists or strings in it", "streams, futures or async"]


KINDS = {"own", "borrow", "stream", "future", "list", "enum", "flags", "record", "variant", "tuple", "option", "result"}


def needs(t, in_list: bool = False) -> set[str]:
    """What a type holds: list, nested, borrow, own, stream (plain values: nothing)."""
    if t == "string":
        return {"nested" if in_list else "list"}
    if t is None or isinstance(t, (str, int)):
        return set()
    if isinstance(t, compose.Res):
        return set()
    if isinstance(t, tuple) and t and isinstance(t[0], str) and t[0] in KINDS:
        k = t[0]
        if k in ("own", "borrow"):
            return {k}
        if k in ("stream", "future"):
            return {"stream"}
        if k == "list":
            return {"nested" if in_list else "list"} | needs(t[1], True)
        if k in ("enum", "flags"):
            return set()
        if k in ("record", "variant"):                    # (name, type) pairs
            return set().union(*[needs(x, in_list) for _, x in t[1]])
        if k in ("tuple", "option", "result"):
            return set().union(*[needs(x, in_list) for x in t[1:]])
    if isinstance(t, (tuple, list)):
        return set().union(*[needs(x, in_list) for x in t])
    raise ValueError(f"type {t!r}")


def main() -> int:
    seen = {}
    for f in map(Path, sys.argv[1:]):
        for p in compose.link(f.read_bytes()).progs:
            for im in p.imports:
                if im.type is not None and im.iface.startswith("wasi:"):
                    iface, _, ver = im.iface.partition("@")
                    seen[(iface, "0.3" if ver.startswith("0.3") else ver[:3], im.name)] = im.type
    count, names = collections.Counter(), collections.defaultdict(list)
    for (iface, ver, name), t in seen.items():
        n = needs(t.result).union(*[needs(x) for _, x in t.params])
        k = ORDER[5 if "stream" in n or t.async_ else 4 if "nested" in n else 3 if "own" in n else
                  2 if "borrow" in n else 1 if "list" in n else 0]
        count[k, ver] += 1
        names[k, ver].append(f"{iface.split(':')[1]}#{name}")
    for ver in sorted({v for _, v in count}):
        print(f"WASI {ver}: {sum(c for (_, v), c in count.items() if v == ver)} functions")
        for k in ORDER:
            print(f"  {count[k, ver]:3}  {k:36} {', '.join(names[k, ver][:4])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
