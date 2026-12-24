"""Components (R3, D-096): a WASI 0.2 program as wit-component makes it, to one core module.

A program built for wasm32-wasip2 is a component of three core modules (r3.md §1):

- the program, "main", whose imports are named after the WASI 0.2 functions they stand
  for and whose exports are its memory, cabi_realloc and wasi:cli/run's run;
- the shim, whose exported trampolines call through a table of its own;
- the fixup, which fills that table with the lowered functions once main exists.

compose.py follows every import of main to the `canon lower` (or `resource.drop`)
behind it, through the shim and the fixup when it goes through them. `unpack` checks
that each lowers the component's import of the same name, and returns main's bytes and
what the manager needs to run it: the run export, the realloc export and the imports'
WASI names. Any other shape is refused (`NotAProgram`). The shim's code is checked too:
each trampoline passes its parameters on to the table slot it names.
"""

from __future__ import annotations

from dataclasses import dataclass

from .convert import ConvertError, Reader, parse
from .image import I32

PREAMBLE = b"\0asm\x0d\x00\x01\x00"

# core sorts
C_FUNC, C_TABLE, C_MEMORY, C_GLOBAL, C_TYPE, C_MODULE, C_INSTANCE = 0x00, 0x01, 0x02, 0x03, 0x10, 0x11, 0x12
CORE_SORTS = {C_FUNC: "func", C_TABLE: "table", C_MEMORY: "memory", C_GLOBAL: "global",
              C_TYPE: "type", C_MODULE: "module", C_INSTANCE: "instance"}
# component sorts (after 0x00, a core sort)
S_CORE, S_FUNC, S_VALUE, S_TYPE, S_COMPONENT, S_INSTANCE = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
SORTS = {S_FUNC: "func", S_VALUE: "value", S_TYPE: "type", S_COMPONENT: "component",
         S_INSTANCE: "instance"}

# canonical options
O_UTF8, O_UTF16, O_LATIN1_UTF16, O_MEMORY, O_REALLOC, O_POST_RETURN, O_ASYNC, O_CALLBACK = range(8)


class NotAProgram(ConvertError):
    """A component, but not of the shape the converter takes (D-096)."""


def is_component(data: bytes) -> bool:
    return data[:8] == PREAMBLE


@dataclass
class Program:
    """What `unpack` found: main's bytes and how the manager runs it."""
    main: bytes
    run: str                                  # main's export behind wasi:cli/run's run
    realloc: str | None                       # main's cabi_realloc export, if it has one
    # main's imports in order: (module, name, kind), kind "lower" or "resource.drop";
    # module and name are the WASI interface and function (the component's import)
    imports: list[tuple[str, str, str]]
    world: list[str]                          # the component's imports (interfaces)
    exports: list[str]                        # the component's exports


def _sortidx(r: Reader) -> tuple[str, int]:
    s = r.byte()
    if s == S_CORE:
        cs = r.byte()
        if cs not in CORE_SORTS:
            raise NotAProgram(f"unknown core sort {cs:#x}")
        return "core " + CORE_SORTS[cs], r.u32()
    if s not in SORTS:
        raise NotAProgram(f"unknown sort {s:#x}")
    return SORTS[s], r.u32()


def _name(r: Reader) -> str:
    """importname' / exportname': 0x00 name, or 0x01 name and a version suffix."""
    k = r.byte()
    if k == 0x00:
        return r.name()
    if k == 0x01:
        n = r.name()
        r.name()
        return n
    raise NotAProgram(f"unknown import or export name form {k:#x}")


def _opts(r: Reader) -> dict:
    o: dict = {}
    for _ in range(r.u32()):
        k = r.byte()
        if k in (O_UTF8, O_UTF16, O_LATIN1_UTF16):
            o["encoding"] = ("utf8", "utf16", "latin1+utf16")[k]
        elif k == O_MEMORY:
            o["memory"] = r.u32()
        elif k == O_REALLOC:
            o["realloc"] = r.u32()
        elif k == O_POST_RETURN:
            o["post-return"] = r.u32()
        elif k == O_ASYNC:
            o["async"] = True
        elif k == O_CALLBACK:
            o["callback"] = r.u32()
        else:
            raise NotAProgram(f"unknown canonical option {k:#x}")
    return o


def _sections(data: bytes) -> list[tuple[int, Reader]]:
    """A core module's sections, unparsed (the shim's and the fixup's are never
    converted, only read)."""
    if data[:8] != b"\0asm\1\0\0\0":
        raise NotAProgram("a core module of the component is not a Wasm module")
    r = Reader(data, 8)
    out = []
    while not r.eof():
        sid = r.byte()
        size = r.u32()
        out.append((sid, Reader(data, r.pos, r.pos + size)))
        r.pos += size
    return out


def _trampolines(shim: bytes) -> dict[str, int | str]:
    """The shim's exported functions: name -> table slot, or "get" or "set" for one that
    reads or writes the shim's one i32 global (WASI 0.3: the program's TLS base). A
    trampoline must be local.get 0..n-1, i32.const slot, call_indirect of its own type
    on table 0."""
    m = parse(shim)
    out = {}
    for e in m.exports:
        if e.kind != 0:
            continue
        fi = e.index - len(m.imports)
        if fi < 0:
            raise NotAProgram("a shim export is an import")
        ft = m.func_type(e.index)
        b = m.bodies[fi]
        code = Reader(shim, b.locals_offset, b.end)
        if b.locals:
            raise NotAProgram("a shim trampoline has locals")
        cell = {b"\x23\x00\x0b": ("get", ((), (I32,))), b"\x20\x00\x24\x00\x0b": ("set", ((I32,), ()))}.get(
            shim[b.locals_offset:b.end])
        if cell is not None:
            g = m.globals
            if (tuple(ft.params), tuple(ft.results)) != cell[1] or len(g) != 1 or not g[0].mutable or g[0].init != 0:
                raise NotAProgram("a shim function on something other than its i32 global")
            out[e.name] = cell[0]
            continue
        for i in range(len(ft.params)):
            if code.byte() != 0x20 or code.u32() != i:
                raise NotAProgram("a shim trampoline does not pass its parameters on")
        if code.byte() != 0x41:
            raise NotAProgram("a shim trampoline does not name a table slot")
        slot = code.s32()
        if code.byte() != 0x11:
            raise NotAProgram("a shim trampoline does not call through its table")
        ti = code.u32()
        if m.types[ti] != ft or code.u32() != 0 or code.byte() != 0x0B or not code.eof():
            raise NotAProgram("a shim trampoline is not a plain indirect call")
        out[e.name] = slot
    return out


@dataclass
class Wrapper:
    """A function of the fixup's own (WASI 0.3): it calls the program's task hook
    before and after `run` or `cabi_realloc`. params and results are core types; code:
    the body in pieces, a call as the import (module, name) it calls."""
    params: tuple[int, ...]
    results: tuple[int, ...]
    code: list[bytes | tuple[str, str]]


@dataclass
class Fixup:
    slots: dict[int, tuple[str, str] | Wrapper]   # what it puts in the shim's table
    exports: dict[str, Wrapper]
    start: Wrapper | None                         # what it does last: a library's _initialize


def _wrapper(data: bytes, r: Reader, t, imports: list[tuple[str, str]]) -> Wrapper:
    """A wrapper's body: only local.get/set/tee, i32.const, drop, select and calls of
    imports."""
    code: list = []
    at = r.pos
    for _ in range(r.u32()):                  # the locals, as they are
        r.u32()
        r.byte()
    while True:
        here, op = r.pos, r.byte()
        if op == 0x10:
            f = r.u32()
            if f >= len(imports):
                raise NotAProgram("a fixup function calls another")
            code += [data[at:here], imports[f]]
            at = r.pos
        elif op in (0x20, 0x21, 0x22):
            r.u32()
        elif op == 0x41:
            r.s32()
        elif op == 0x0B:
            if not r.eof():
                raise NotAProgram("a fixup function goes on after its end")
            code.append(data[at:r.pos])
            return Wrapper(*t, code)
        elif op not in (0x1A, 0x1B):
            raise NotAProgram(f"a fixup function does more than call (opcode {op:#x})")


def _fixup(fixup: bytes) -> Fixup:
    """What the fixup does: it fills one table, which it imports, at constant offsets
    with functions it imports or wrappers around them (`Wrapper`), and exports
    wrappers; its start may be a wrapper. It may have no memory, globals or data."""
    imports: list[tuple[str, str]] = []       # function imports, in order
    types: list[tuple[tuple[int, ...], tuple[int, ...]]] = []
    tables, own, fns, puts, exps, start = 0, [], [], [], [], None
    for sid, s in _sections(fixup):
        if sid == 0:                          # custom
            continue
        if sid == 1:
            for _ in range(s.u32()):
                if s.byte() != 0x60:
                    raise NotAProgram("the fixup has a type that is not a function's")
                types.append(tuple(tuple(s.byte() for _ in range(s.u32())) for _ in range(2)))
        elif sid == 2:
            for _ in range(s.u32()):
                mod, nm, k = s.name(), s.name(), s.byte()
                if k == 0x00:
                    s.u32()
                    imports.append((mod, nm))
                elif k == 0x01:
                    s.byte()
                    flag = s.byte()
                    s.u32()
                    if flag & 1:
                        s.u32()
                    tables += 1
                else:
                    raise NotAProgram("the fixup imports something other than functions and a table")
        elif sid == 3:
            own = [s.u32() for _ in range(s.u32())]
        elif sid == 7:
            for _ in range(s.u32()):
                n, k, i = s.name(), s.byte(), s.u32()
                if k != 0x00:
                    raise NotAProgram("the fixup exports something other than functions")
                exps.append((n, i))
        elif sid == 8:
            start = s.u32()
        elif sid == 9:
            for _ in range(s.u32()):
                if s.u32() != 0:
                    raise NotAProgram("the fixup's table fill is not a plain active segment")
                if s.byte() != 0x41:
                    raise NotAProgram("the fixup's table offset is not a constant")
                off = s.s32()
                if s.byte() != 0x0B:
                    raise NotAProgram("the fixup's table offset is not a constant")
                puts += [(off + j, s.u32()) for j in range(s.u32())]
        elif sid == 10:
            n = s.u32()
            if n != len(own) or any(t >= len(types) for t in own):
                raise NotAProgram("the fixup's functions and their types do not match")
            for t in own:
                z = s.u32()
                fns.append(_wrapper(fixup, Reader(fixup, s.pos, s.pos + z), types[t], imports))
                s.pos += z
        else:
            raise NotAProgram(f"the fixup module has section {sid}: it does more than fill a table")
    if tables != 1:
        raise NotAProgram("the fixup does not fill exactly one table")

    def func(i: int):
        if i < len(imports):
            return imports[i]
        if i - len(imports) >= len(fns):
            raise NotAProgram("the fixup names a function it does not have")
        return fns[i - len(imports)]
    exports = {n: func(i) for n, i in exps}
    if any(not isinstance(f, Wrapper) for f in exports.values()):
        raise NotAProgram("the fixup exports an import")
    first = None if start is None else func(start)
    if isinstance(first, tuple):              # the program's _initialize itself ([] -> [])
        first = Wrapper((), (), [b"\0", first, b"\x0b"])
    if first is not None and (first.params or first.results):
        raise NotAProgram("the fixup's start is not of type [] -> []")
    return Fixup({slot: func(i) for slot, i in puts}, exports, first)


def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        n, b = n >> 7, n & 0x7F
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def add_functions(main: bytes, fns: list[tuple[str, tuple, tuple, bytes]], start: str | None = None) -> bytes:
    """A core module with functions added at the end (no index changes), each exported:
    (name, params, results, body: its locals and code). start: the one that is its
    start function now."""
    ntypes, first = len(parse(main).types), parse(main).n_funcs
    begin = b"" if start is None else _leb(first + [n for n, *_ in fns].index(start))
    new = {1: [b"\x60" + _leb(len(p)) + bytes(p) + _leb(len(r)) + bytes(r) for _, p, r, _ in fns],
           3: [_leb(ntypes + i) for i in range(len(fns))],
           7: [_leb(len(n.encode())) + n.encode() + b"\0" + _leb(first + i) for i, (n, *_) in enumerate(fns)],
           10: [_leb(len(b)) + b for *_, b in fns]}
    out = bytearray(main[:8])
    for sid, s in _sections(main):
        body = main[s.pos:s.end]
        if begin and sid in (8, 9, 12, 10):   # (its place: after the exports)
            out += b"\x08" + _leb(len(begin)) + begin
            begin = b""
            if sid == 8:
                continue
        if sid in new:
            n, add = s.u32(), new.pop(sid)
            body = _leb(n + len(add)) + main[s.pos:s.end] + b"".join(add)
        out += bytes([sid]) + _leb(len(body)) + body
    if new:
        raise NotAProgram("a program without functions or exports")
    return bytes(out)


def unpack(data: bytes) -> Program:
    """A component of one program, as the managers run it."""
    from . import compose
    ln = compose.link(data)
    if len(ln.progs) != 1:
        raise NotAProgram(f"{len(ln.progs)} program modules: a composition (compose.py runs it)")
    p = ln.progs[0]
    if ln.async_:
        raise NotAProgram("a WASI 0.3 program (compose.py runs it)")
    imports = []
    for mod, nm, im in ((m, n, i) for (m, n, _), i in zip(parse(p.main).imports, p.imports)):
        # the managers grant an import by its own name: it must be what it stands for
        name = im.name if im.kind == "wasi" else f"[resource-drop]{im.name}"
        if im.kind not in ("wasi", "resource.drop") or (im.iface, name) != (mod, nm):
            raise NotAProgram(f"main's import {mod}.{nm} stands for another function")
        imports.append((mod, nm, "lower" if im.kind == "wasi" else im.kind))
    return Program(main=p.main, run=ln.run, realloc=p.realloc, imports=imports, world=ln.world, exports=ln.exports)
