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


def _trampolines(shim: bytes) -> dict[str, tuple[int, int]]:
    """The shim's exported functions: name -> (table slot, parameter count). Each must
    be local.get 0..n-1, i32.const slot, call_indirect of its own type on table 0."""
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
        out[e.name] = (slot, len(ft.params))
    return out


def _fixup_slots(fixup: bytes) -> dict[int, tuple[str, str]]:
    """The fixup's table fill: slot -> the import (module, name) put there. It may only
    import functions and one table, and fill that table with imported functions at
    constant offsets: no code, memory, globals, data or start."""
    imports: list[tuple[str, str]] = []       # function imports, in order
    tables = 0
    out = {}
    for sid, s in _sections(fixup):
        if sid == 0 or sid == 1:              # custom, types
            continue
        if sid == 2:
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
        elif sid == 9:
            for _ in range(s.u32()):
                if s.u32() != 0:
                    raise NotAProgram("the fixup's table fill is not a plain active segment")
                if s.byte() != 0x41:
                    raise NotAProgram("the fixup's table offset is not a constant")
                off = s.s32()
                if s.byte() != 0x0B:
                    raise NotAProgram("the fixup's table offset is not a constant")
                for j in range(s.u32()):
                    fi = s.u32()
                    if fi >= len(imports):
                        raise NotAProgram("the fixup puts its own function in the table")
                    out[off + j] = imports[fi]
        else:
            raise NotAProgram(f"the fixup module has section {sid}: it does more than fill a table")
    if tables != 1:
        raise NotAProgram("the fixup does not fill exactly one table")
    return out


def unpack(data: bytes) -> Program:
    """A component of one program, as the managers run it."""
    from . import compose
    ln = compose.link(data)
    if len(ln.progs) != 1:
        raise NotAProgram(f"{len(ln.progs)} program modules: a composition (compose.py runs it)")
    p = ln.progs[0]
    imports = []
    for mod, nm, im in ((m, n, i) for (m, n, _), i in zip(parse(p.main).imports, p.imports)):
        # the managers grant an import by its own name: it must be what it stands for
        name = im.name if im.kind == "wasi" else f"[resource-drop]{im.name}"
        if im.kind not in ("wasi", "resource.drop") or (im.iface, name) != (mod, nm):
            raise NotAProgram(f"main's import {mod}.{nm} stands for another function")
        imports.append((mod, nm, "lower" if im.kind == "wasi" else im.kind))
    return Program(main=p.main, run=ln.run, realloc=p.realloc, imports=imports, world=ln.world, exports=ln.exports)
