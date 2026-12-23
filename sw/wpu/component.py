"""Components (R3, D-096): a WASI 0.2 program as wit-component makes it, to one core module.

A program built for wasm32-wasip2 is a component of three core modules (r3.md §1):

- the program, "main", whose imports are named after the WASI 0.2 functions they stand
  for and whose exports are its memory, cabi_realloc and wasi:cli/run's run;
- the shim, whose exported trampolines call through a table of its own;
- the fixup, which fills that table with the lowered functions once main exists.

`unpack` reads the component's index spaces, follows every import of main to the
`canon lower` (or `resource.drop`) behind it, through the shim and the fixup when it
goes through them, and checks that each lowers the component's import of the same
name, with main's memory, main's cabi_realloc and UTF-8. It checks the shim's code too:
each trampoline passes its parameters on to the table slot it names. What it returns
is main's bytes and what the manager needs to run it: the run export, the realloc
export and the imports' WASI names. Any other shape is refused (`NotAProgram`).

Only the index spaces are needed, so type definitions are counted and skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field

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
class Canon:
    """A core function made by `canon`: ("lower", component func, opts),
    ("resource.drop", type index, {}), ...; lift makes a component function."""
    kind: str
    target: int
    opts: dict = field(default_factory=dict)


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


def _externdesc(r: Reader) -> str:
    """The sort an import (or a typed export) adds to."""
    k = r.byte()
    if k == 0x00:                             # core module
        if r.byte() != 0x11:
            raise NotAProgram("bad core module type in an import")
        r.u32()
        return "core module"
    if k == 0x01:
        r.u32()
        return "func"
    if k == 0x02:                             # value bound
        b = r.byte()
        if b == 0x00:
            r.u32()
        else:
            raise NotAProgram("value imports are not supported")
        return "value"
    if k == 0x03:                             # type bound: eq i, or sub resource
        if r.byte() == 0x00:
            r.u32()
        return "type"
    if k == 0x04:
        r.u32()
        return "component"
    if k == 0x05:
        r.u32()
        return "instance"
    raise NotAProgram(f"unknown extern kind {k:#x}")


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


@dataclass
class Parsed:
    """The component's index spaces. Each entry says where the index came from:
    ("import", name), ("alias export", instance, name), ("alias core export",
    core instance, name), ("canon", Canon), ("instantiate", module or component,
    args), ("exports", {name: (sort, index)}), ("module", bytes), ("export", sort,
    index), ("type",) and ("outer",)."""
    spaces: dict[str, list] = field(default_factory=dict)
    imports: list[str] = field(default_factory=list)
    exports: list[tuple[str, str, int]] = field(default_factory=list)

    def add(self, sort: str, what) -> int:
        sp = self.spaces.setdefault(sort, [])
        sp.append(what)
        return len(sp) - 1

    def get(self, sort: str, i: int):
        sp = self.spaces.get(sort, [])
        if i >= len(sp):
            raise NotAProgram(f"unknown {sort} {i}")
        return sp[i]


def read(data: bytes) -> Parsed:
    if not is_component(data):
        raise NotAProgram("not a component (bad preamble)")
    r = Reader(data, 8)
    p = Parsed()
    while not r.eof():
        sid = r.byte()
        size = r.u32()
        start = r.pos
        if start + size > len(data):
            raise NotAProgram(f"section {sid} runs past the end of the component")
        s = Reader(data, start, start + size)
        r.pos = start + size
        if sid == 0:                                       # custom
            continue
        if sid == 1:                                       # core module
            p.add("core module", ("module", data[start:start + size]))
        elif sid == 2:                                     # core instances
            for _ in range(s.u32()):
                k = s.byte()
                if k == 0x00:
                    m = s.u32()
                    args = {}
                    for _ in range(s.u32()):
                        n = s.name()
                        if s.byte() != C_INSTANCE:
                            raise NotAProgram("a core instantiation argument is not an instance")
                        args[n] = s.u32()
                    p.add("core instance", ("instantiate", m, args))
                elif k == 0x01:
                    ex = {}
                    for _ in range(s.u32()):
                        n = s.name()
                        cs = s.byte()
                        if cs not in CORE_SORTS:
                            raise NotAProgram(f"unknown core sort {cs:#x}")
                        ex[n] = ("core " + CORE_SORTS[cs], s.u32())
                    p.add("core instance", ("exports", ex))
                else:
                    raise NotAProgram(f"unknown core instance form {k:#x}")
        elif sid == 3:                                     # core types: counted
            for _ in range(s.u32()):
                p.add("core type", ("type",))
        elif sid == 4:                                     # a nested component
            p.add("component", ("component", data[start:start + size]))
        elif sid == 5:                                     # instances
            for _ in range(s.u32()):
                k = s.byte()
                if k == 0x00:
                    c = s.u32()
                    args = {}
                    for _ in range(s.u32()):
                        n = s.name()
                        args[n] = _sortidx(s)
                    p.add("instance", ("instantiate", c, args))
                elif k == 0x01:
                    ex = {}
                    for _ in range(s.u32()):
                        n = _name(s)
                        ex[n] = _sortidx(s)
                    p.add("instance", ("exports", ex))
                else:
                    raise NotAProgram(f"unknown instance form {k:#x}")
        elif sid == 6:                                     # aliases
            for _ in range(s.u32()):
                b = s.byte()
                if b == S_CORE:
                    cs = s.byte()
                    if cs not in CORE_SORTS:
                        raise NotAProgram(f"unknown core sort {cs:#x}")
                    sort = "core " + CORE_SORTS[cs]
                elif b in SORTS:
                    sort = SORTS[b]
                else:
                    raise NotAProgram(f"unknown sort {b:#x}")
                t = s.byte()
                if t == 0x00:
                    i = s.u32()
                    p.add(sort, ("alias export", i, s.name()))
                elif t == 0x01:
                    i = s.u32()
                    p.add(sort, ("alias core export", i, s.name()))
                elif t == 0x02:
                    s.u32()
                    s.u32()
                    p.add(sort, ("outer",))
                else:
                    raise NotAProgram(f"unknown alias target {t:#x}")
        elif sid == 7:                                     # types: counted
            for _ in range(s.u32()):
                p.add("type", ("type",))
            # the section's entries are skipped whole (r.pos is past it)
        elif sid == 8:                                     # canon
            for _ in range(s.u32()):
                k = s.byte()
                if k == 0x00:                              # lift
                    if s.byte() != 0x00:
                        raise NotAProgram("bad canon lift")
                    f = s.u32()
                    o = _opts(s)
                    s.u32()
                    p.add("func", ("canon", Canon("lift", f, o)))
                elif k == 0x01:                            # lower
                    if s.byte() != 0x00:
                        raise NotAProgram("bad canon lower")
                    f = s.u32()
                    p.add("core func", ("canon", Canon("lower", f, _opts(s))))
                elif k == 0x03:
                    p.add("core func", ("canon", Canon("resource.drop", s.u32())))
                elif k == 0x02:
                    p.add("core func", ("canon", Canon("resource.new", s.u32())))
                elif k == 0x04:
                    p.add("core func", ("canon", Canon("resource.rep", s.u32())))
                else:
                    raise NotAProgram(f"canon {k:#x} is not supported yet (WASI 0.3, step C)")
        elif sid == 9:
            raise NotAProgram("a component start function is not supported")
        elif sid == 10:                                    # imports
            for _ in range(s.u32()):
                n = _name(s)
                sort = _externdesc(s)
                p.add(sort, ("import", n))
                p.imports.append(n)
        elif sid == 11:                                    # exports
            for _ in range(s.u32()):
                n = _name(s)
                sort, i = _sortidx(s)
                if s.byte() == 0x01:
                    _externdesc(s)
                p.add(sort, ("export", sort, i))
                p.exports.append((n, sort, i))
        else:
            raise NotAProgram(f"unknown component section {sid}")
    return p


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
    p = read(data)
    mods = p.spaces.get("core module", [])
    insts = p.spaces.get("core instance", [])
    # the fixup: instantiated with the shim's instance and the actual functions; the
    # shim: the module behind that instance. The program: the one module left.
    role: dict[int, str] = {}
    for x in insts:
        if x[0] == "instantiate" and set(x[2]) == {"shim", "actual"}:
            sx = p.get("core instance", x[2]["shim"])
            if sx[0] != "instantiate" or sx[2]:
                raise NotAProgram("the fixup's shim is not an instance of a module without imports")
            role[x[1]] = "fixup"
            role[sx[1]] = "shim"
    progs = [i for i in range(len(mods)) if i not in role]
    if len(progs) != 1:
        raise NotAProgram(f"{len(progs)} program modules (step B runs compositions)")
    main_mod = progs[0]
    main_i = [i for i, x in enumerate(insts) if x[0] == "instantiate" and x[1] == main_mod]
    if len(main_i) != 1:
        raise NotAProgram("main is not instantiated exactly once")
    main_i = main_i[0]
    main_args = insts[main_i][2]
    mm = parse(mods[main_mod][1])

    def core_export_of(ci: int, name: str):
        x = p.get("core instance", ci)
        if x[0] != "exports":
            return None
        return x[1].get(name)

    def is_main_export(sort: str, idx: int, name: str) -> bool:
        x = p.get(sort, idx)
        return x == ("alias core export", main_i, name)

    # the shim and the fixup, if there are any: slot -> lowered core func
    tramp: dict[tuple[int, str], int] = {}       # (shim instance, export) -> core func
    for fi, x in enumerate(insts):
        if x[0] != "instantiate" or role.get(x[1]) != "fixup":
            continue
        slots = _fixup_slots(mods[x[1]][1])
        shim_ci = x[2].get("shim")
        actual = x[2].get("actual")
        if shim_ci is None or actual is None:
            raise NotAProgram("the fixup is not instantiated with the shim and the actual functions")
        sx = p.get("core instance", shim_ci)
        for ename, (slot, _) in _trampolines(mods[sx[1]][1]).items():
            if slot not in slots:
                raise NotAProgram(f"shim slot {slot} is never filled")
            mod, nm = slots[slot]
            if mod != "actual":
                raise NotAProgram("the fixup fills a slot from something else")
            target = core_export_of(actual, nm)
            if target is None or target[0] != "core func":
                raise NotAProgram(f"the actual function {nm} is missing")
            tramp[(shim_ci, ename)] = target[1]

    realloc_name = "cabi_realloc" if any(e.name == "cabi_realloc" and e.kind == 0 for e in mm.exports) else None

    def check_opts(o: dict, what: str) -> None:
        if o.get("encoding", "utf8") != "utf8":
            raise NotAProgram(f"{what}: strings are not UTF-8")
        if "memory" in o and not is_main_export("core memory", o["memory"], "memory"):
            raise NotAProgram(f"{what}: the memory is not main's")
        if "realloc" in o and (realloc_name is None or
                               not is_main_export("core func", o["realloc"], realloc_name)):
            raise NotAProgram(f"{what}: realloc is not main's cabi_realloc")
        if "post-return" in o or "async" in o or "callback" in o:
            raise NotAProgram(f"{what}: options of WASI 0.3 are not supported yet")

    def import_instance(i: int) -> str:
        x = p.get("instance", i)
        if x[0] != "import":
            raise NotAProgram(f"instance {i} is not an import")
        return x[1]

    imports = []
    for mod, nm, _ in mm.imports:
        ci = main_args.get(mod)
        if ci is None:
            raise NotAProgram(f"main's import {mod} is not given")
        t = core_export_of(ci, nm)
        if t is None or t[0] != "core func":
            raise NotAProgram(f"main's import {mod}.{nm} is not a function there")
        f = p.get("core func", t[1])
        if f[0] == "alias core export" and (f[1], f[2]) in tramp:
            f = p.get("core func", tramp[(f[1], f[2])])
        if f[0] != "canon":
            raise NotAProgram(f"main's import {mod}.{nm} is not a canonical function")
        c: Canon = f[1]
        if c.kind == "lower":
            cf = p.get("func", c.target)
            if cf[0] != "alias export" or import_instance(cf[1]) != mod or cf[2] != nm:
                raise NotAProgram(f"main's import {mod}.{nm} lowers another function")
            check_opts(c.opts, f"{mod}.{nm}")
        elif c.kind == "resource.drop":
            rt = p.get("type", c.target)
            if (rt[0] != "alias export" or import_instance(rt[1]) != mod or
                    nm != f"[resource-drop]{rt[2]}"):
                raise NotAProgram(f"main's import {mod}.{nm} drops another resource")
        else:
            raise NotAProgram(f"main's import {mod}.{nm}: canon {c.kind} is not supported")
        imports.append((mod, nm, c.kind))

    # the run export: wasi:cli/run's run, lifted from an export of main
    run = None
    for i, x in enumerate(p.spaces.get("func", [])):
        if x[0] == "canon" and x[1].kind == "lift":
            cf = p.get("core func", x[1].target)
            if cf[0] == "alias core export" and cf[1] == main_i and cf[2].startswith("wasi:cli/run@0.2.") \
                    and cf[2].endswith("#run"):
                check_opts(x[1].opts, cf[2])
                run = cf[2]
    if run is None or not any(n.startswith("wasi:cli/run@0.2.") for n, _, _ in p.exports):
        raise NotAProgram("the component does not export wasi:cli/run")
    return Program(main=mods[main_mod][1], run=run, realloc=realloc_name, imports=imports,
                   world=list(p.imports), exports=[n for n, _, _ in p.exports])
