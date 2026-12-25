"""Compositions (R3 step B): a component, whatever its nesting, to the core programs in it.

`link` runs a component's definitions once, on names instead of on instances: every
instantiation, alias, lift and lower is followed to what it stands for. What is left is
a flat list of core programs, each import of each one resolved to a WASI function, to
another program's lifted export, or to a resource operation, with the component-level
type of every call. The glue wit-component adds (shim and fixup modules, components that
only rename an instance's exports) disappears on the way.

Type definitions are read in full: a call between two programs is lifted from one's
memory and lowered into the other's by its type (canon.py). Nothing here is trusted
from a validator: an index or a sort that does not fit is refused (`NotAProgram`), and
the core signature of every lift and lower is checked against its type.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import canon, wasi3
from .bulk import Parked
from .component import (C_INSTANCE, CORE_SORTS, S_CORE, SORTS, NotAProgram, Wrapper, _fixup, _leb, _name, _opts,
                        _sortidx, _trampolines, add_functions, is_component)
from .convert import Reader, parse
from .image import I32, I64

PRIMS = {0x7F: "bool", 0x7E: "s8", 0x7D: "u8", 0x7C: "s16", 0x7B: "u16", 0x7A: "s32", 0x79: "u32",
         0x78: "s64", 0x77: "u64", 0x76: "f32", 0x75: "f64", 0x74: "char", 0x73: "string"}
MAX_DEPTH = 32                                # nested components and types


# ------------------------------------------------------------------ values
@dataclass(eq=False)
class Res:
    """A resource type: the host's (`iface`, `name`) or one a program defines."""
    iface: str
    name: str
    dtor: object = None
    owner: object = None                      # the component instance (its Env) that defines it


@dataclass(eq=False)
class HostFunc:
    iface: str
    name: str
    type: canon.Func


@dataclass(eq=False)
class Lifted:
    core: object                              # CoreExport
    opts: dict
    type: canon.Func


@dataclass(eq=False)
class CoreExport:
    inst: CoreInst
    sort: str
    name: str


@dataclass(eq=False)
class CoreCanon:
    """A core function `canon` makes: kind "lower" (of a component function),
    "resource.new", "resource.rep", "resource.drop" (of a resource type), or one of
    `BUILTINS` (of a stream's or future's type, a result's, or a context slot)."""
    kind: str
    target: object
    opts: dict = field(default_factory=dict)


@dataclass(eq=False)
class CoreInst:
    """A core module's instance, or (module None) a bundle of exports."""
    module: bytes | None
    args: dict[str, CoreInst] = field(default_factory=dict)
    exports: dict[str, tuple[str, object]] = field(default_factory=dict)
    owner: object = None


@dataclass(eq=False)
class Instance:
    exports: dict[str, tuple[str, object]]


@dataclass(eq=False)
class Comp:
    data: bytes
    env: Env


@dataclass(eq=False)
class Env:
    """The index spaces of a component (or of a component or instance type)."""
    outer: Env | None = None
    spaces: dict[str, list] = field(default_factory=dict)

    def add(self, sort: str, v) -> None:
        self.spaces.setdefault(sort, []).append(v)

    def get(self, sort: str, i: int):
        sp = self.spaces.get(sort, [])
        if i >= len(sp):
            raise NotAProgram(f"unknown {sort} {i}")
        return sp[i]

    def up(self, n: int) -> Env:
        e = self
        for _ in range(n):
            if e.outer is None:
                raise NotAProgram("an outer alias past the component")
            e = e.outer
        return e


# ------------------------------------------------------------------ types, read
# as tuples with type indexes (("idx", i)); `_resolve` replaces those by the types
def _valtype(r: Reader):
    b = r.data[r.pos] if r.pos < r.end else 0
    if b in PRIMS:
        r.pos += 1
        return PRIMS[b]
    if 0x40 <= b < 0x80:
        raise NotAProgram(f"value type {b:#x} is not supported")
    return ("idx", r.u32())


def _opt_valtype(r: Reader):
    k = r.byte()
    if k > 1:
        raise NotAProgram("bad optional type")
    return _valtype(r) if k else None


def _label(r: Reader) -> str:
    return r.name()


def _type(r: Reader, depth: int = 0):
    if depth > MAX_DEPTH:
        raise NotAProgram("types nested too deep")
    k = r.byte()
    if k in PRIMS:
        return PRIMS[k]
    if k == 0x72:
        return ("record", [(_label(r), _valtype(r)) for _ in range(r.u32())])
    if k == 0x71:
        cases = []
        for _ in range(r.u32()):
            cases.append((_label(r), _opt_valtype(r)))
            if r.byte() != 0:
                raise NotAProgram("bad variant case")
        return ("variant", cases)
    if k == 0x70:
        return ("list", _valtype(r))
    if k == 0x6F:
        return ("tuple", [_valtype(r) for _ in range(r.u32())])
    if k == 0x6E:
        return ("flags", [_label(r) for _ in range(r.u32())])
    if k == 0x6D:
        return ("enum", [_label(r) for _ in range(r.u32())])
    if k == 0x6B:
        return ("option", _valtype(r))
    if k == 0x6A:
        return ("result", _opt_valtype(r), _opt_valtype(r))
    if k in (0x69, 0x68):
        return ("own" if k == 0x69 else "borrow", ("idx", r.u32()))
    if k in (0x66, 0x65):
        return ("stream" if k == 0x66 else "future", _opt_valtype(r))
    if k in (0x40, 0x43):
        ps = [(_label(r), _valtype(r)) for _ in range(r.u32())]
        b = r.byte()
        if b == 0x00:
            return ("func", ps, _valtype(r), k == 0x43)
        if b == 0x01 and r.byte() == 0x00:
            return ("func", ps, None, k == 0x43)
        raise NotAProgram("bad function results")
    if k == 0x3F:
        if r.byte() != 0x7F:
            raise NotAProgram("a resource not represented by an i32")
        b = r.byte()
        return ("resource", r.u32() if b == 0x01 else None)
    if k in (0x41, 0x42):
        ds = []
        for _ in range(r.u32()):
            d = r.byte()
            if d == 0x01:
                ds.append(("type", _type(r, depth + 1)))
            elif d == 0x02:
                ds.append(("alias", *_alias(r)))
            elif d == 0x04 or d == 0x03 and k == 0x41:
                ds.append(("export" if d == 0x04 else "import", _name(r), _extern(r)))
            else:
                raise NotAProgram(f"declaration {d:#x} in a type is not supported")
        return ("component" if k == 0x41 else "instance", ds)
    raise NotAProgram(f"type {k:#x} is not supported")


def _extern(r: Reader):
    k = r.byte()
    if k in (0x01, 0x04, 0x05):
        return ({0x01: "func", 0x04: "component", 0x05: "instance"}[k], r.u32())
    if k == 0x03:
        return ("type", r.u32()) if r.byte() == 0x00 else ("resource", None)
    raise NotAProgram(f"an import or export of kind {k:#x} is not supported")


def _alias(r: Reader):
    """(sort, how, a, b): how "export" (instance, name), "core export", "outer" (count,
    index)."""
    b = r.byte()
    if b == S_CORE:
        cs = r.byte()
        if cs not in CORE_SORTS:
            raise NotAProgram(f"unknown core sort {cs:#x}")
        sort = "core " + CORE_SORTS[cs]
    elif b in SORTS:
        sort = SORTS[b]
    else:
        raise NotAProgram(f"unknown sort {b:#x}")
    t = r.byte()
    if t == 0x02:
        return sort, "outer", r.u32(), r.u32()
    if t > 0x02:
        raise NotAProgram(f"unknown alias target {t:#x}")
    return sort, "export" if t == 0x00 else "core export", r.u32(), r.name()


# ------------------------------------------------------------------ evaluation
def _resolve(t, env: Env, name: str = ""):
    """A type as read, to a canon.py type (or an `InstT`, a `Res`)."""
    if isinstance(t, str) or t is None:
        return t
    k = t[0]
    if k == "idx":
        v = env.get("type", t[1])
        if not isinstance(v, (str, tuple)):
            raise NotAProgram("a value's type is not a value type")
        return v
    if k in ("record", "variant"):
        return (k, tuple((n, _resolve(x, env)) for n, x in t[1]))
    if k in ("flags", "enum"):
        return (k, tuple(t[1]))
    if k == "tuple":
        return (k, tuple(_resolve(x, env) for x in t[1]))
    if k in ("list", "option"):
        return (k, _resolve(t[1], env))
    if k in canon.ENDS:
        e = _resolve(t[1], env)
        if canon._any(e, canon.HANDLES) and canon._any(e, ("borrow", *canon.ENDS)):
            raise NotAProgram(f"a {k} of handles to streams, futures or borrowed resources")
        return (k, e)
    if k == "result":
        return (k, _resolve(t[1], env), _resolve(t[2], env))
    if k in ("own", "borrow"):
        v = env.get("type", t[1][1])
        if not isinstance(v, Res):
            raise NotAProgram("a handle to something that is not a resource")
        return (k, v)
    if k == "func":
        return canon.Func(tuple((n, _resolve(x, env)) for n, x in t[1]), _resolve(t[2], env), t[3])
    if k == "resource":
        return Res("", name, env.get("core func", t[1]) if t[1] is not None else None, env)
    return TypeDecl(k, t[1], env)


@dataclass(eq=False)
class TypeDecl:
    """A component or instance type: its declarations, run when it is imported."""
    kind: str
    decls: list
    env: Env


def _host_instance(t, iface: str) -> Instance:
    """The host's instance of an instance type: each function of it the host's."""
    if not isinstance(t, TypeDecl) or t.kind != "instance":
        raise NotAProgram(f"the type of {iface} is not an instance type")
    env, out = Env(t.env), {}
    for d in t.decls:
        if d[0] == "type":
            env.add("type", _resolve(d[1], env))
        elif d[0] == "alias":
            _do_alias(env, d[1:])
        else:
            sort, v = _host(env, d[2], iface, d[1])
            env.add(sort, v)
            out[d[1]] = (sort, v)
    return Instance(out)


def _host(env: Env, ext, iface: str, name: str):
    k, i = ext
    if k == "resource":
        return "type", Res(iface, name)
    if k == "type":
        return "type", env.get("type", i)
    if k == "func":
        t = env.get("type", i)
        if not isinstance(t, canon.Func):
            raise NotAProgram(f"{iface} {name} is not of a function type")
        return "func", HostFunc(iface, name, t)
    if k == "instance":
        return "instance", _host_instance(env.get("type", i), name)
    raise NotAProgram(f"the host has no {k} to give ({name})")


def _do_alias(env: Env, a) -> None:
    sort, how, x, y = a
    if how == "outer":
        if sort not in ("type", "component", "core module"):
            raise NotAProgram(f"an outer alias of a {sort}")
        env.add(sort, env.up(x).get(sort, y))
    elif how == "export":
        i = env.get("instance", x)
        if y not in i.exports or i.exports[y][0] != sort:
            raise NotAProgram(f"an instance exports no {sort} {y}")
        env.add(sort, i.exports[y][1])
    else:
        env.add(sort, _core_export(env.get("core instance", x), sort, y))


def _core_export(ci: CoreInst, sort: str, name: str):
    if ci.module is None:
        if name not in ci.exports or ci.exports[name][0] != sort:
            raise NotAProgram(f"a core instance exports no {sort} {name}")
        return ci.exports[name][1]
    return CoreExport(ci, sort, name)


class _Linker:
    def __init__(self):
        self.insts: list[CoreInst] = []       # in the order they are instantiated

    def run(self, c: Comp, args: dict[str, tuple[str, object]] | None, depth: int = 0) -> Instance:
        """Instantiate a component. args None: the outermost, its imports the host's."""
        if depth > MAX_DEPTH:
            raise NotAProgram("components nested too deep")
        if not is_component(c.data):
            raise NotAProgram("not a component (bad preamble)")
        env, out, r = Env(c.env), {}, Reader(c.data, 8)
        self.world = getattr(self, "world", [])
        while not r.eof():
            sid, size = r.byte(), r.u32()
            start = r.pos
            if start + size > len(c.data):
                raise NotAProgram(f"section {sid} runs past the end of the component")
            s = Reader(c.data, start, start + size)
            r.pos = start + size
            if sid == 0:
                continue
            if sid == 1:
                env.add("core module", c.data[start:start + size])
                continue
            if sid == 4:
                env.add("component", Comp(c.data[start:start + size], env))
                continue
            if sid == 3:
                raise NotAProgram("core types in a component are not supported")
            if sid == 9:
                raise NotAProgram("a component start function is not supported")
            if sid not in (2, 5, 6, 7, 8, 10, 11):
                raise NotAProgram(f"unknown component section {sid}")
            for _ in range(s.u32()):
                if sid == 2:
                    self.core_instance(env, s)
                elif sid == 5:
                    self.instance(env, s, depth)
                elif sid == 6:
                    _do_alias(env, _alias(s))
                elif sid == 7:
                    env.add("type", _resolve(_type(s), env))
                elif sid == 8:
                    self.canon(env, s)
                elif sid == 10:
                    n, ext = _name(s), _extern(s)
                    if args is None:
                        sort, v = _host(env, ext, n, n)
                        self.world.append(n)
                    else:
                        sort = "type" if ext[0] == "resource" else ext[0]
                        if n not in args or args[n][0] != sort:
                            raise NotAProgram(f"the import {n} is not given")
                        v = args[n][1]
                    env.add(sort, v)
                else:
                    n = _name(s)
                    sort, i = _sortidx(s)
                    k = s.byte()
                    if k > 1:
                        raise NotAProgram("bad export type")
                    if k:
                        _extern(s)            # (the thing itself, not the type it is seen as)
                    v = env.get(sort, i)
                    env.add(sort, v)
                    out[n] = (sort, v)
            if not s.eof():
                raise NotAProgram(f"section {sid} has bytes left over")
        return Instance(out)

    def core_instance(self, env: Env, s: Reader) -> None:
        k = s.byte()
        if k == 0x00:
            m, args = env.get("core module", s.u32()), {}
            for _ in range(s.u32()):
                n = s.name()
                if s.byte() != C_INSTANCE:
                    raise NotAProgram("a core instantiation argument is not an instance")
                args[n] = env.get("core instance", s.u32())
            ci = CoreInst(m, args, owner=env)
            self.insts.append(ci)
        elif k == 0x01:
            ex = {}
            for _ in range(s.u32()):
                n, cs = s.name(), s.byte()
                if cs not in CORE_SORTS:
                    raise NotAProgram(f"unknown core sort {cs:#x}")
                ex[n] = ("core " + CORE_SORTS[cs], env.get("core " + CORE_SORTS[cs], s.u32()))
            ci = CoreInst(None, exports=ex)
        else:
            raise NotAProgram(f"unknown core instance form {k:#x}")
        env.add("core instance", ci)

    def instance(self, env: Env, s: Reader, depth: int) -> None:
        k = s.byte()
        if k == 0x00:
            c, args = env.get("component", s.u32()), {}
            for _ in range(s.u32()):
                n = s.name()
                sort, i = _sortidx(s)
                args[n] = (sort, env.get(sort, i))
            env.add("instance", self.run(c, args, depth + 1))
        elif k == 0x01:
            ex = {}
            for _ in range(s.u32()):
                n = _name(s)
                sort, i = _sortidx(s)
                ex[n] = (sort, env.get(sort, i))
            env.add("instance", Instance(ex))
        else:
            raise NotAProgram(f"unknown instance form {k:#x}")

    def canon(self, env: Env, s: Reader) -> None:
        k = s.byte()
        if k in (0x00, 0x01):
            if s.byte() != 0x00:
                raise NotAProgram("bad canon")
            f = s.u32()
            o = self.options(env, s)
            if k == 0x01:
                env.add("core func", CoreCanon("lower", env.get("func", f), o))
                return
            t = env.get("type", s.u32())
            if not isinstance(t, canon.Func):
                raise NotAProgram("a lift to something that is not a function type")
            env.add("func", Lifted(env.get("core func", f), o, t))
        elif k in (0x02, 0x03, 0x04):
            t = env.get("type", s.u32())
            if not isinstance(t, Res):
                raise NotAProgram("a resource operation on another type")
            env.add("core func", CoreCanon(("resource.new", "resource.drop", "resource.rep")[k - 2], t))
        elif k in BUILTINS:
            name = BUILTINS[k]
            t, o = None, {}
            if name in ("context.get", "context.set"):
                t = s.byte(), s.u32()
                if t[1] > 1:
                    raise NotAProgram(f"context slot {t[1]}")
            elif name == "task.return":
                b = s.byte()
                if b > 1 or b == 1 and s.data[s.pos] != 0:
                    raise NotAProgram("bad result list")
                t = _resolve(_valtype(s), env) if b == 0 else s.byte() or None
                o = self.options(env, s)
            elif name == "subtask.cancel":
                o = self.flag(s, "async")
            elif name in ("waitable-set.wait", "waitable-set.poll"):
                o = self.flag(s, "cancellable") | {"memory": env.get("core memory", s.u32())}
            elif name in ("thread.yield", "thread.suspend", "thread.suspend-then-resume", "thread.yield-then-resume"):
                o = self.flag(s, "cancellable")
            elif name.partition(".")[0] in canon.ENDS:
                t = env.get("type", s.u32())
                if not isinstance(t, tuple) or t[0] != name.partition(".")[0]:
                    raise NotAProgram(f"{name} of another type")
                if name.endswith((".read", ".write")):
                    o = self.options(env, s)
                elif ".cancel-" in name:
                    o = self.flag(s, "async")
            env.add("core func", CoreCanon(name, t, o))
        elif k == 0x27:
            raise NotAProgram("a component that makes threads (thread.new-indirect) is not supported")
        else:
            raise NotAProgram(f"canon {k:#x} is not supported")

    @staticmethod
    def flag(s: Reader, name: str) -> dict:
        b = s.byte()
        if b > 1:
            raise NotAProgram(f"bad {name} flag")
        return {name: True} if b else {}

    @staticmethod
    def options(env: Env, s: Reader) -> dict:
        o = _opts(s)
        if o.pop("encoding", "utf8") != "utf8":
            raise NotAProgram("strings are not UTF-8")
        return {n: v if n == "async" else env.get("core memory" if n == "memory" else "core func", v)
                for n, v in o.items()}


# The canonical built-ins of WASI 0.3's async ABI, by opcode.
BUILTINS = {0x05: "task.cancel", 0x06: "subtask.cancel", 0x09: "task.return", 0x0A: "context.get",
            0x0B: "context.set", 0x0C: "thread.yield", 0x0D: "subtask.drop",
            0x0E: "stream.new", 0x0F: "stream.read", 0x10: "stream.write", 0x11: "stream.cancel-read",
            0x12: "stream.cancel-write", 0x13: "stream.drop-readable", 0x14: "stream.drop-writable",
            0x15: "future.new", 0x16: "future.read", 0x17: "future.write", 0x18: "future.cancel-read",
            0x19: "future.cancel-write", 0x1A: "future.drop-readable", 0x1B: "future.drop-writable",
            0x1F: "waitable-set.new", 0x20: "waitable-set.wait", 0x21: "waitable-set.poll",
            0x22: "waitable-set.drop", 0x23: "waitable.join", 0x24: "backpressure.inc", 0x25: "backpressure.dec",
            0x26: "thread.index", 0x28: "thread.resume-later", 0x29: "thread.suspend",
            0x2A: "thread.suspend-then-resume", 0x2B: "thread.yield-then-resume"}


OPCODES = {name: k for k, name in BUILTINS.items()}
# those of a type (`Import.elem`)
TYPED = {"task.return"} | {x for x in BUILTINS.values() if x.partition(".")[0] in canon.ENDS}


def builtin_sig(name: str, t) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """A built-in's core type."""
    if name == "task.return":
        ps = tuple(canon.flat(t))
        return (ps if len(ps) <= canon.MAX_FLAT_PARAMS else (I32,)), ()
    kind, _, op = name.partition(".")
    if kind in canon.ENDS:
        return {"new": ((), (I64,)), "read": ((I32,) * (3 if kind == "stream" else 2), (I32,)),
                "write": ((I32,) * (3 if kind == "stream" else 2), (I32,)),
                "cancel": ((I32,), (I32,)), "drop": ((I32,), ())}[op.partition("-")[0]]
    return {"task.cancel": ((), ()), "subtask.cancel": ((I32,), (I32,)), "subtask.drop": ((I32,), ()),
            "thread.yield": ((), (I32,)), "thread.index": ((), (I32,)), "thread.suspend": ((), (I32,)),
            "thread.resume-later": ((I32,), ()), "thread.suspend-then-resume": ((I32,), (I32,)),
            "thread.yield-then-resume": ((I32,), (I32,)), "waitable-set.new": ((), (I32,)),
            "waitable-set.wait": ((I32,) * 2, (I32,)), "waitable-set.poll": ((I32,) * 2, (I32,)),
            "waitable-set.drop": ((I32,), ()), "waitable.join": ((I32,) * 2, ()),
            "backpressure.inc": ((), ()), "backpressure.dec": ((), ())}[name]


# ------------------------------------------------------------------ the result
@dataclass
class Import:
    """What an import of a program's core module stands for. kind:
    "wasi": the host's function `name` of `iface`; "call": export `name` of program
    `prog`, lifted to `type`, `post` its post-return export; "resource.new",
    "resource.rep", "resource.drop": of `res` (dropping one whose type has a
    destructor calls export `name` of program `prog`); "builtin": `name` of `BUILTINS`,
    `elem` the type it is of; "context": served by a global of the core, never called.
    `async_`: lowered `async`; an async built-in, or a cancellable one. Of a "call":
    `callback`: the function is lifted async, with this callback export; `slots`: how
    many slots of the task's storage the callback takes and both give (`tasked`);
    `direct`: the export takes its arguments as they are, so the core may call it with no
    manager in between (D-105): it makes the values what lifting and lowering would, as
    the caller does the one it gets (`Prog.guards`), and copies the lists that its caller
    lends (D-110). `lends`: those: (the argument with its address, log2 of an element's
    bytes); the next argument is its length."""
    kind: str
    iface: str = ""
    name: str = ""
    type: canon.Func | None = None
    prog: int = -1
    post: str | None = None
    res: Res | None = None
    elem: object = None
    async_: bool = False
    callback: str | None = None
    slots: int = 0
    direct: bool = False
    lends: tuple[tuple[int, int], ...] = ()


@dataclass
class Prog:
    main: bytes
    realloc: str | None
    imports: list[Import]
    owner: object = None                      # its component instance
    # imports the core serves itself: index -> ("context.get" | "context.set", slot);
    # slot "tls": the shim's global
    natives: dict[int, tuple[str, int | str]] = field(default_factory=dict)
    # imports that the program calls through a function added to it, which checks what
    # comes back: index -> the function
    guards: dict[int, int] = field(default_factory=dict)
    # functions added to it that stand for LENT_COPY: function -> the window
    lents: dict[int, int] = field(default_factory=dict)

    def image(self, floats: str = "unit"):
        from .convert import Converter
        return Converter(self.main, natives=self.natives, guards=self.guards, lents=self.lents,
                         floats=floats).run()


@dataclass
class Linked:
    """The programs in the order they are instantiated, and the one whose export `run`
    is wasi:cli/run's run; `world` and `exports`: the component's own."""
    progs: list[Prog]
    start: int
    run: str
    world: list[str]
    exports: list[str]
    async_: bool = False                      # a WASI 0.3 program
    callback: str | None = None               # run is lifted async: its callback export


MAX_GATE_ARGS, MAX_LENDS = 15, 2              # the core's (docs/core.md, "Calls through gates")
UTF8 = bytes.fromhex(
    "01027f200020016a2101034002400340200120006b4108490d01200029000042808182848890a0c0807f834200520d"
    "01200041086a21000c000b0b200020014604400f0b20002d00002102200041016a21002002418001490d0020"
    "0241c2016b41324b0440000b4101200241e0014f200241f0014f6a6a2103200120006b2003490440000b2000"
    "2d000041a001419001418001200241f001461b200241e001461b490440000b20002d0000419f01418f0141bf"
    "01200241f401461b200241ed01461b4b0440000b0340200041016a2100200341016b2203044020002d000041"
    "c00171418001470440000b0c010b0b0c000b0b")


def _plain(t) -> bool:
    """Whether every bit pattern in memory is a value of type t, with no byte that is
    none of it (padding is not another program's to see): a list of them is copied as it
    is. (The canonical ABI lets a NaN keep its bits.)"""
    if isinstance(t, str):
        return t not in ("string", "bool", "char")
    if t[0] in ("record", "tuple"):
        fs = canon._fields(t)
        return all(map(_plain, fs)) and sum(map(canon.size, fs)) == canon.size(t)
    return t[0] == "flags" and len(t[1]) == 8 * canon.size(t)


def _values(t, lists: bool = False) -> list:
    """The values type t is made of, one core value each: primitives, ("flags", n) and
    ("enum", n); with `lists` also ("list", log2 of an element's bytes, its alignment, is
    it a string), two core values. ValueError: there is more to it (memory, handles, a
    case's payload, elements that need a look at each)."""
    if lists and t == "string":
        return [("list", 0, 1, True)]
    if lists and t[0] == "list" and _plain(t[1]) and (n := canon.size(t[1])) in (1, 2, 4, 8, 16, 32, 64, 128):
        return [("list", n.bit_length() - 1, canon.align(t[1]), False)]
    if isinstance(t, str):
        if t == "string":
            raise ValueError(t)
        return [t]
    if t[0] in ("record", "tuple"):
        return [v for x in canon._fields(t) for v in _values(x, lists)]
    if t[0] == "flags":
        return [("flags", len(t[1]))]
    if t[0] in ("variant", "enum", "option", "result") and not any(x is not None for x in canon._cases(t)):
        return [("enum", len(canon._cases(t)))]
    raise ValueError(t[0])


def _normal(t, x: int) -> bytes | None:
    """Code that takes local x, any bits of its core type, and gives the value of type t
    it stands for, as the canonical ABI lifts and lowers it. None: x is that already."""
    def i32(v: int) -> bytes:                 # i32.const (signed LEB128)
        out = bytearray(b"\x41")
        v = v - (1 << 32) if v >> 31 else v
        while not -64 <= v < 64:
            out.append(v & 0x7F | 0x80)
            v >>= 7
        return bytes(out) + bytes([v & 0x7F])

    get = b"\x20" + _leb(x)
    trap = b"\x04\x40\x00\x0b"                # if unreachable end
    if t in ("u32", "s32", "u64", "s64"):
        return None
    if t in ("u8", "u16"):
        return get + i32(0xFF if t == "u8" else 0xFFFF) + b"\x71"
    if t in ("s8", "s16"):
        return get + (b"\xc0" if t == "s8" else b"\xc1")
    if t == "bool":
        return get + i32(0) + b"\x47"
    if t == "char":                           # x >= 0x110000, or x - 0xD800 < 0x800
        return (get + i32(0x11_0000) + b"\x4f" + get + i32(0xD800) + b"\x6b" + i32(0x800) + b"\x49\x72" + trap + get)
    if t in ("f32", "f64"):                   # x == x ? x : the canonical NaN
        nan = b"\x43\0\0\xc0\x7f" if t == "f32" else b"\x44\0\0\0\0\0\0\xf8\x7f"
        return get + nan + get + get + (b"\x5b" if t == "f32" else b"\x61") + b"\x1b"
    k, n = t
    if k == "flags":
        return None if n == 32 else get + i32((1 << n) - 1) + b"\x71"
    return get + i32(n) + b"\x4f" + trap + get


def link(data: bytes) -> Linked:
    ln = _Linker()
    top = ln.run(Comp(data, None), None)
    # the shims: name -> what the fixup put behind it
    glue: set[int] = set()
    behind: dict[tuple[int, str], object] = {}
    wraps: dict[tuple[int, str], tuple[Wrapper, CoreInst]] = {}
    begins: list[tuple[Wrapper, CoreInst]] = []
    for x in ln.insts:
        if not {"shim", "actual"} <= set(x.args) <= {"shim", "actual", "main"}:
            continue
        shim, actual = x.args["shim"], x.args["actual"]
        if shim.module is None or shim.args:
            raise NotAProgram("the fixup's shim is not an instance of a module without imports")
        fix = _fixup(x.module)
        wraps |= {(id(x), n): (w, x) for n, w in fix.exports.items()}
        if fix.start is not None:
            begins.append((fix.start, x))
        for name, slot in _trampolines(shim.module).items():
            to = fix.slots.get(slot)
            if isinstance(slot, str):         # the shim's global: one of the program's
                behind[(id(shim), name)] = CoreCanon(f"context.{slot}", (I32, "tls"))
            elif isinstance(to, Wrapper):
                behind[(id(shim), name)] = to, x
            elif to is None or to[0] != "actual":
                raise NotAProgram(f"shim slot {slot} is never filled")
            else:
                behind[(id(shim), name)] = _core_export(actual, "core func", to[1])
        glue |= {id(x), id(shim)}
    progs = [x for x in ln.insts if id(x) not in glue]
    index = {id(x): i for i, x in enumerate(progs)}
    if not progs:
        raise NotAProgram("no program module")
    mods = [parse(x.module) for x in progs]

    def core(v):
        """A core function through the shim; a program's own export stays one. A wrapper
        of the fixup's becomes a function of the program it calls, exported there."""
        if isinstance(v, CoreExport):
            at = id(v.inst), v.name
            v = behind.get(at, wraps.get(at, v))
        return moved(*v) if isinstance(v, tuple) else v

    # wrappers moved: program -> [(export, params, results, body)]
    added: dict[int, list] = {}
    names: dict[int, CoreExport] = {}

    def moved(w: Wrapper, x: CoreInst) -> CoreExport:
        if id(w) in names:
            return names[id(w)]
        body, prog = b"", None
        for c in w.code:
            if isinstance(c, bytes):
                body += c
                continue
            if c[0] not in x.args:
                raise NotAProgram(f"the fixup's import {c[0]} is not given")
            f = _core_export(x.args[c[0]], "core func", c[1])
            if not isinstance(f, CoreExport) or id(f.inst) not in index or prog not in (None, f.inst):
                raise NotAProgram("a fixup function calls something other than its program")
            prog = f.inst
            e = next((e for e in mods[index[id(prog)]].exports if e.name == f.name and e.kind == 0), None)
            if e is None:
                raise NotAProgram(f"the program exports no function {f.name}")
            body += b"\x10" + _leb(e.index)
        if prog is None:
            raise NotAProgram("a fixup function that calls nothing")
        fns = added.setdefault(index[id(prog)], [])
        fns.append((f"wpu:wrapped-{len(fns)}", w.params, w.results, body))
        names[id(w)] = CoreExport(prog, "core func", fns[-1][0])
        return names[id(w)]

    def own(v, i: int, what: str) -> str:
        """The name of program i's export v."""
        v = core(v)
        if not isinstance(v, CoreExport) or index.get(id(v.inst)) != i:
            raise NotAProgram(f"{what} is not the program's own")
        return v.name

    def sig(i: int, name: str):
        for n, ps, rs, _ in added.get(i, ()):
            if n == name:
                return ps, rs
        e = next((e for e in mods[i].exports if e.name == name and e.kind == 0), None)
        if e is None:
            raise NotAProgram(f"program {i} exports no function {name}")
        t = mods[i].func_type(e.index)
        return tuple(t.params), tuple(t.results)

    def tasked(i: int, name: str, how: str) -> str:
        """Export `name` of program i, called by another program or by the host: a task
        of its own, so its storage (context.get/set, globals of the core here) is its
        own. `how`:
        "sync": it begins as 0, and the program's is put back after; "keep": also, and
        it is given after the results, for "post", the post-return: it is taken after
        the parameters, and the program's put back; "start" (lifted async): it begins as
        0 and is given; "back" (a callback): it is taken and given."""
        slots = storage[i]
        if not slots:
            return name
        if (i, name, how) in wrapped:
            return wrapped[i, name, how]
        ps, rs = sig(i, name)
        fns = added.setdefault(i, [])
        k = next((mods[i].n_funcs + n for n, f in enumerate(fns) if f[0] == name), None)
        if k is None:
            k = next(e.index for e in mods[i].exports if e.name == name and e.kind == 0)
        zero = {I32: b"\x41\0", I64: b"\x42\0"}
        ts = tuple(t for t, *_ in slots)
        saves, takes, gives = (how in x for x in (("sync", "keep", "post"), ("post", "back"), ("keep", "start", "back")))
        at = len(ps)                          # the first local with what it takes; what it saves
        old = at + len(ts) * takes
        b = _leb(len(ts) if saves else 0) + b"".join(b"\x01" + bytes([t]) for t in ts if saves)
        for n, (t, get, put) in enumerate(slots):
            if saves:
                b += b"\x10" + _leb(get) + b"\x21" + _leb(old + n)
            b += (b"\x20" + _leb(at + n) if takes else zero[t]) + b"\x10" + _leb(put)
        b += b"".join(b"\x20" + _leb(n) for n in range(at)) + b"\x10" + _leb(k)
        for _, get, _ in slots:
            b += b"\x10" + _leb(get) if gives else b""
        for n, (*_, put) in enumerate(slots):
            b += b"\x20" + _leb(old + n) + b"\x10" + _leb(put) if saves else b""
        new = f"wpu:task-{len(fns)}"
        fns.append((new, ps + ts * takes, rs + ts * gives, b + b"\x0b"))
        wrapped[i, name, how] = new
        return new

    def findex(i: int, name: str) -> int:
        """The function that program i exports as `name`, added or its own."""
        k = next((mods[i].n_funcs + n for n, f in enumerate(added.get(i, ())) if f[0] == name), None)
        return k if k is not None else next(e.index for e in mods[i].exports if e.name == name and e.kind == 0)

    def helper(i: int, name: str, params: tuple, code: bytes) -> int:
        """A function that several wrappers of program i use: its index."""
        fns = added.setdefault(i, [])
        if not any(f[0] == name for f in fns):
            fns.append((name, params, (), code))
        return findex(i, name)

    def direct(i: int, name: str, t: canon.Func) -> tuple[str, tuple] | None:
        """Export `name` of program i as the core may call it from another program
        (D-105), and the lists its caller lends (`Import.lends`). It makes every parameter
        what lifting and lowering would (a value that has no such form traps), and copies
        each list out of the caller's memory into room from its own realloc (D-110). Its
        caller's code has no part in it; the caller checks the result (`guard`). None: the
        type has more in it, or too much."""
        ps, rs = sig(i, name)
        try:
            prims = [x for _, a in t.params for x in _values(a, lists=True)]
            res = _values(t.result) if t.result is not None else []
        except ValueError:
            return None
        lists = [x for x in prims if x[0] == "list"]
        if (len(prims) + len(lists) > MAX_GATE_ARGS or len(lists) > MAX_LENDS or len(res) > 1 or
                (len(prims) + len(lists), len(res)) != (len(ps), len(rs))):
            return None
        before, args, lends, at = b"", b"", [], 0
        for x in prims:
            if x[0] != "list":
                args += _normal(x, at) or b"\x20" + _leb(at)
                at += 1
                continue
            _, unit, al, text = x
            p, n = b"\x20" + _leb(at), b"\x20" + _leb(at + 1)
            size = n + (b"\x41" + _leb(unit) + b"\x74" if unit else b"")     # (the gate: below 2^32)
            before += (b"\x41\0\x41\0\x41" + _leb(al) + size + b"\x10" + _leb(findex(i, tasked(i, realloc[i], "sync"))) +
                       b"\x21" + _leb(at))
            if al > 1:                        # (realloc's block, aligned)
                before += p + b"\x41" + _leb(al - 1) + b"\x71\x04\x40\x00\x0b"
            copy = helper(i, f"wpu:lent-{len(lends)}", (I32,) * 3, b"\0\x00\x0b")
            lents.setdefault(i, {})[copy] = len(lends)
            before += p + b"\x41\0" + size + b"\x10" + _leb(copy)
            if text:
                before += p + n + b"\x10" + _leb(helper(i, "wpu:utf8", (I32, I32), UTF8))
            args += p + n
            lends.append((at, unit))
            at += 2
        if not lists and all(_normal(x, n) is None for n, x in enumerate(prims)):
            return name, ()
        key = i, name, repr(prims)
        if key not in wrapped:
            k = findex(i, name)
            fns = added.setdefault(i, [])
            wrapped[key] = f"wpu:direct-{len(fns)}"
            fns.append((wrapped[key], ps, rs, b"\0" + before + args + b"\x10" + _leb(k) + b"\x0b"))
        return wrapped[key], tuple(lends)

    def guard(i: int, j: int, t: canon.Func) -> int | None:
        """The function program i calls for its import j, which the core may call directly:
        it makes the result what lifting and lowering would, whatever the other program
        gave (each program's code guards that program: D-008), and traps on a list that
        is not aligned, as lifting it would. None: no need."""
        ct = mods[i].func_type(j)
        ps, rs = tuple(ct.params), tuple(ct.results)
        after = _normal(_values(t.result)[0], len(ps)) if rs else None
        at, before = 0, b""
        for x in (x for _, a in t.params for x in _values(a, lists=True)):
            if x[0] == "list" and x[2] > 1:
                before += b"\x20" + _leb(at) + b"\x41" + _leb(x[2] - 1) + b"\x71\x04\x40\x00\x0b"
            at += 1 + (x[0] == "list")
        if after is None and not before:
            return None
        fns = added.setdefault(i, [])
        code = (b"\x01\x01" + bytes(rs) if after else b"\0") + before + b"".join(b"\x20" + _leb(n) for n in range(len(ps)))
        code += b"\x10" + _leb(j) + (b"\x21" + _leb(len(ps)) + after if after else b"")
        fns.append((f"wpu:guard-{len(fns)}", ps, rs, code + b"\x0b"))
        return mods[i].n_funcs + len(fns) - 1

    def options(i: int, o: dict, t: canon.Func, what: str, lowering: bool) -> None:
        if canon.needs_memory(t) and "memory" not in o:
            raise NotAProgram(f"{what}: no memory given")
        if "memory" in o and own(o["memory"], i, f"{what}: the memory") != "memory":
            raise NotAProgram(f"{what}: another memory than \"memory\"")
        need = canon.has_list(t.result) if lowering else any(canon.has_list(x) for _, x in t.params)
        if need or not lowering and canon.spills_params(t):
            if "realloc" not in o:
                raise NotAProgram(f"{what}: no realloc given")
        if "realloc" in o:
            n = own(o["realloc"], i, f"{what}: realloc")
            if realloc.setdefault(i, n) != n:
                raise NotAProgram(f"{what}: another realloc than {realloc[i]}")
            if sig(i, n) != ((I32,) * 4, (I32,)):
                raise NotAProgram(f"{what}: realloc's type")

    def lifted(f: Lifted, what: str) -> tuple[int, str, str | None, str | None]:
        """The program, its export, and that's post-return and callback."""
        v = core(f.core)
        if not isinstance(v, CoreExport) or id(v.inst) not in index:
            raise NotAProgram(f"{what} is not a program's export")
        i = index[id(v.inst)]
        options(i, f.opts, f.type, what, False)
        want = canon.core_sig(f.type, lowering=False)
        if "async" in f.opts:
            if "callback" not in f.opts:
                raise NotAProgram(f"{what} is lifted async without a callback: not supported")
            if not f.type.async_:
                raise NotAProgram(f"{what} is lifted async and its type is not")
            back = own(f.opts["callback"], i, f"{what}: the callback")
            if sig(i, v.name) != (want[0], (I32,)) or sig(i, back) != ((I32,) * 3, (I32,)):
                raise NotAProgram(f"{what}: the core type of an async lift")
            return i, v.name, None, back
        if sig(i, v.name) != want:
            raise NotAProgram(f"{what}: the core type of {v.name} is not its type's")
        post = None
        if "post-return" in f.opts:
            post = own(f.opts["post-return"], i, f"{what}: post-return")
            if sig(i, post) != (want[1], ()):
                raise NotAProgram(f"{what}: post-return's type")
        return i, v.name, post, None

    # each program's slots of a task's storage that it reads and writes: (type, the
    # import that reads it, the one that writes it)
    storage: dict[int, list] = {}
    wrapped: dict[tuple[int, str, str], str] = {}        # (`tasked`, `direct`)
    # each program's realloc: the one its functions are lifted and lowered with
    realloc: dict[int, str] = {}
    lents: dict[int, dict[int, int]] = {}                # `Prog.lents` of each
    out = []
    for x, m in zip(progs, mods):
        by = {}
        for j, (mod, nm, _) in enumerate(m.imports):
            v = core(_core_export(x.args[mod], "core func", nm)) if mod in x.args else None
            if isinstance(v, CoreCanon) and v.kind in ("context.get", "context.set"):
                by[v.kind, v.target[1]] = j
        storage[index[id(x)]] = [(m.func_type(j).results[0], j, by["context.set", s])
                                 for (op, s), j in sorted(by.items(), key=str)
                                 if op == "context.get" and s != "tls" and ("context.set", s) in by]
    for i, (x, m) in enumerate(zip(progs, mods)):
        imps, natives, guards = [], {}, {}
        for j, (mod, nm, _) in enumerate(m.imports):
            what = f"import {mod}.{nm}"
            if mod not in x.args:
                raise NotAProgram(f"main's {what} is not given")
            v = core(_core_export(x.args[mod], "core func", nm))
            if not isinstance(v, CoreCanon):
                raise NotAProgram(f"{what} is not a canonical function")
            ct = m.func_type(j)
            got = tuple(ct.params), tuple(ct.results)
            if v.kind in ("context.get", "context.set"):
                t, slot = v.target
                want = ((), (t,)) if v.kind == "context.get" else ((t,), ())
                natives[j] = v.kind, slot
                imps.append(Import("context", name=v.kind))
            elif v.kind in BUILTINS.values():
                if "memory" in v.opts and own(v.opts["memory"], i, f"{what}: the memory") != "memory":
                    raise NotAProgram(f"{what}: another memory than \"memory\"")
                t = v.target
                if t is not None and v.kind.endswith((".read", ".write")):
                    options(i, v.opts, canon.Func((), t[1]) if v.kind.endswith(".read") else
                            canon.Func((("", t[1]),)), what, True)     # (a write's elements are only read)
                    if t[1] is not None and "memory" not in v.opts:
                        raise NotAProgram(f"{what}: no memory given")
                want = builtin_sig(v.kind, t)
                imps.append(Import("builtin", name=v.kind, elem=t,
                                   async_="async" in v.opts or "cancellable" in v.opts))
            elif v.kind != "lower":
                want = ((I32,), () if v.kind == "resource.drop" else (I32,))
                r = v.target
                if v.kind != "resource.drop" and r.owner is not x.owner:
                    raise NotAProgram(f"{what}: another component's resource")
                im = Import(v.kind, r.iface, r.name, res=r)
                if v.kind == "resource.drop" and r.dtor is not None:
                    d = core(r.dtor)
                    if not isinstance(d, CoreExport) or id(d.inst) not in index:
                        raise NotAProgram(f"{what}: the destructor is not a program's export")
                    im.prog, im.name = index[id(d.inst)], d.name
                    if sig(im.prog, d.name) != ((I32,), ()):
                        raise NotAProgram(f"{what}: the destructor's type")
                    im.name = tasked(im.prog, d.name, "sync")
                imps.append(im)
            else:
                f = v.target
                options(i, v.opts, f.type, what, True)
                a = "async" in v.opts
                want = canon.async_sig(f.type) if a else canon.core_sig(f.type, lowering=True)
                if isinstance(f, HostFunc):
                    imps.append(Import("wasi", f.iface, f.name, f.type, async_=a))
                else:
                    if a and not f.type.async_:
                        raise NotAProgram(f"{what} is lowered async and its type is not")
                    k, name, post, back = lifted(f, what)
                    if k >= i:
                        raise NotAProgram(f"{what} calls a program that is not there yet")
                    name = tasked(k, name, "start" if back else "keep" if post else "sync")
                    back = back and tasked(k, back, "back")
                    post = post and tasked(k, post, "post")
                    to = None if a or back or post or f.type.async_ else direct(k, name, f.type)
                    if to is not None and (g := guard(i, j, f.type)) is not None:
                        guards[j] = g
                    imps.append(Import("call", mod, to[0] if to else name, f.type, k, post, async_=a, callback=back,
                                       slots=len(storage[k]) if back or post else 0,
                                       direct=to is not None, lends=to[1] if to else ()))
            if got != want:
                raise NotAProgram(f"{what}: its core type {got} is not its type's {want}")
        out.append(Prog(x.module, None, imps, x.owner, natives, guards))

    def starts() -> dict[int, str]:
        """What the fixups do last is the end of their program's own start."""
        first: dict[int, bytes] = {}
        for w, x in begins:
            v = moved(w, x)
            i = index[id(v.inst)]
            tasked(i, v.name, "sync")         # (what it leaves in its storage is not run's)
            k = mods[i].n_funcs + len(added[i]) - 1
            own = b"" if mods[i].start is None else b"\x10" + _leb(mods[i].start)
            first[i] = first.get(i, own) + b"\x10" + _leb(k)
        for i, b in first.items():
            added[i].append(("wpu:start", (), (), b"\0" + b + b"\x0b"))
        return {i: "wpu:start" for i in first}

    def finish(*a, **kw) -> Linked:
        begin = starts()
        for i, p in enumerate(out):
            p.realloc = tasked(i, realloc[i], "sync") if i in realloc else None
            p.lents = lents.get(i, {})
            if i in added:
                p.main = add_functions(p.main, added[i], begin.get(i))
        return Linked(out, *a, ln.world, list(top.exports), **kw)

    for n, (sort, v) in top.exports.items():
        a = n.startswith("wasi:cli/run@0.3.")
        if sort == "instance" and (a or n.startswith("wasi:cli/run@0.2.")) and v.exports.get("run", ("",))[0] == "func":
            f = v.exports["run"][1]
            if not isinstance(f, Lifted) or f.type != canon.Func((), ("result", None, None), a):
                raise NotAProgram("wasi:cli/run's run is not a program's")
            if "async" not in f.opts:
                start, run, *_ = lifted(f, "run")
                return finish(start, run, async_=a)
            r = core(f.core)
            if not isinstance(r, CoreExport) or id(r.inst) not in index or "callback" not in f.opts:
                raise NotAProgram("run is lifted async without a callback")
            start = index[id(r.inst)]
            back = own(f.opts["callback"], start, "run: the callback")
            if sig(start, r.name) != ((), (I32,)) or sig(start, back) != ((I32,) * 3, (I32,)):
                raise NotAProgram("run: the core type of an async lift")
            return finish(start, r.name, async_=a, callback=back)
    raise NotAProgram("the component does not export wasi:cli/run")


# ------------------------------------------------------------------ the file
MAGIC, FORMAT = b"WPUC", 5
NONE = 0xFFFF_FFFF
MAX_PROGS = 16                                # sw/wpu-mgr/src/compose.rs
PRIM_CODES = ("bool", "s8", "u8", "s16", "u16", "s32", "u32", "s64", "u64", "f32", "f64", "char", "string")


def to_bytes(ln: Linked, floats: str = "unit") -> bytes:
    """The composition for the native manager (sw/wpu-mgr/src/compose.rs reads it): the
    programs' images, and what each import stands for, types and resources resolved."""
    from .image import Component
    imgs = [p.image(floats) for p in ln.progs]
    if len(imgs) > MAX_PROGS:
        raise NotAProgram(f"a composition of {len(imgs)} programs (at most {MAX_PROGS})")
    owners: list = []
    res: list[Res] = []
    out = bytearray()

    def u32(*v) -> None:
        for x in v:
            out.extend(x.to_bytes(4, "little"))

    def text(s: str) -> None:
        b = s.encode()
        u32(len(b))
        out.extend(b)

    def owner(o) -> int:
        for i, x in enumerate(owners):
            if x is o:
                return i
        owners.append(o)
        return len(owners) - 1

    def rid(r: Res) -> int:
        for i, x in enumerate(res):
            # (a WASI resource is its interface's, whoever names it)
            if x is r or r.owner is None and x.owner is None and (x.iface, x.name) == (r.iface, r.name):
                return i
        res.append(r)
        return len(res) - 1

    def ty(t) -> None:
        if isinstance(t, str):
            out.append(PRIM_CODES.index(t))
            return
        k = t[0]
        if k == "list":
            out.append(13)
            ty(t[1])
        elif k in ("record", "tuple"):
            out.append(14)
            fs = canon._fields(t)
            u32(len(fs))
            for x in fs:
                ty(x)
        elif k == "flags":
            out.append(16)
            u32(len(t[1]))
        elif k in ("own", "borrow"):
            out.append(17 if k == "own" else 18)
            u32(rid(t[1]))
        elif k in canon.ENDS:
            out.extend((19 if k == "stream" else 20, t[1] is not None))
            if t[1] is not None:
                ty(t[1])
        else:
            out.append(15)
            cs = canon._cases(t)
            u32(len(cs))
            for x in cs:
                out.append(x is not None)
                if x is not None:
                    ty(x)

    def fn_type(t: canon.Func) -> None:
        u32(len(t.params))
        for _, x in t.params:
            ty(x)
        out.append(t.result is not None)
        if t.result is not None:
            ty(t.result)

    def func(i: int, name: str | None) -> int:
        return NONE if name is None else imgs[i].export(name).index

    dtors: dict[int, tuple[int, str]] = {}
    for i, p in enumerate(ln.progs):
        # (a WASI 0.3 program's run, a task, is in the header)
        imgs[i].component = Component(ln.run if i == ln.start and not ln.async_ else "", p.realloc)
        b = imgs[i].to_bytes()
        u32(owner(p.owner), len(b))
        out.extend(b)
        u32(len(p.imports))
        for im in p.imports:
            host = im.kind == "wasi" and "@0.3." in im.iface
            out.append(7 if host else ("wasi", "call", "resource.new", "resource.rep", "resource.drop",
                                       "builtin", "context").index(im.kind))
            if host:
                text(im.iface)
                text(im.name)
                out.append(im.async_)
                fn_type(im.type)
            elif im.kind == "builtin":
                out.extend((OPCODES[im.name], im.async_, im.elem is not None))
                if im.elem is not None:
                    ty(im.elem)
            elif im.kind == "context":
                pass
            elif im.kind == "wasi":
                text(im.iface)
                text(im.name)
            elif im.kind == "call":
                u32(im.prog, func(im.prog, im.name), func(im.prog, im.post), func(im.prog, im.callback))
                out.extend((im.slots, im.async_, im.type.async_, im.direct, len(im.lends)))
                for lent in im.lends:
                    out.extend(lent)
                fn_type(im.type)
            else:
                r = rid(im.res)
                u32(r)
                if im.prog >= 0:
                    dtors[r] = im.prog, im.name
    body, out = out, bytearray(MAGIC)
    u32(FORMAT, len(imgs), ln.start, func(ln.start, ln.run if ln.async_ else None),
        func(ln.start, ln.callback), len(res))
    for i, r in enumerate(res):
        u32(NONE if r.owner is None else owner(r.owner))
        text(r.name)
        p, name = dtors.get(i, (-1, None))
        u32(NONE if name is None else p, func(p, name))
    return bytes(out + body)


def file_bytes(data: bytes, floats: str = "unit") -> bytes:
    """What the managers load for a Wasm module, a WASI 0.2 program or a composition;
    `floats`: as `convert`'s."""
    from . import component
    from .convert import convert
    if component.is_component(data):
        ln = link(data)
        if len(ln.progs) > 1 or ln.async_:
            return to_bytes(ln, floats)
    return convert(data, floats=floats).to_bytes()


# ------------------------------------------------------------------ running one
class Part(canon.Side):
    """One program of a running composition: its context (`ctx`: invoke, call_nested),
    its memory and its WASI state, which holds its handles."""

    def __init__(self, prog: Prog, w):
        self.prog, self.w = prog, w
        w.realloc_name = prog.realloc or "cabi_realloc"
        self.ctx = None
        self.busy = False                     # its context is in a call
        # its own handles, lent: in the call it makes now, and how often in all
        self.lending: list[int] = []
        self.lends: dict[int, int] = {}
        self.borrower = None                  # the task the arguments lowered now are for
        self.tasks = wasi3.Async(self)        # its tasks, streams, futures and waitable sets

    def bind(self, ctx, mem) -> None:
        self.ctx, self.mem = ctx, mem
        # its memory as LENT_COPY of a program it calls reads it (Context.lender)
        self.bytes = ctx.p.memory_read if hasattr(ctx, "p") else None
        self.w.bind(mem, self.call)

    def call(self, name: str, args: list[int]) -> list[int]:
        if self.busy:                         # in a host call: above it (D-095)
            return self.ctx.call_nested(name, args)
        self.at = name
        return self._run(lambda: self.ctx.invoke(name, args))

    def answer(self, results: list[int]) -> list[int]:
        """Go on with the call the program was left in (Parked)."""
        return self._run(lambda: self.ctx.answer(self.at, results))

    def lend(self, to: "Part", lends, args: list[int]) -> None:
        """What a call of `to` with `args` lends it (`Import.lends`)."""
        w = [(args[at] & canon.M32, (args[at] & canon.M32) + ((args[at + 1] & canon.M32) << unit)) for at, unit in lends]
        mem = self.bytes or self.ctx.mem
        if any(end > self.mem.size() for _, end in w):
            raise canon.AbiTrap("a list outside memory")
        to.ctx.lender = lambda k: (mem, *(w[k] if k < len(w) else (0, 0)))

    def _run(self, f) -> list[int]:
        self.busy, left = True, False
        try:
            return f()
        except Parked:
            left = True
            raise
        finally:
            self.busy = left

    def realloc(self, align: int, size: int) -> int:
        return self.w.alloc(align, size)

    # handles: (kind, value) in the program's table; a borrowed one is lent for a call:
    # (("borrow", kind), value)
    @staticmethod
    def kind(r: Res):
        return r.name if r.owner is None else r

    def lift_borrow(self, h: int, r: Res):
        v = self.w.get(h, self.kind(r))
        self.lending.append(h)
        self.lends[h] = self.lends.get(h, 0) + 1
        return v

    def lent_over(self, hs: list[int]) -> None:
        for h in hs:
            self.lends[h] -= 1
            if not self.lends[h]:
                del self.lends[h]

    def lift_own(self, h: int, r: Res):
        v = self.w.get(h, self.kind(r))
        if h in self.lends or h in self.w.lent:
            raise canon.AbiTrap(f"handle {h} is lent, not to be given away")
        self.w.drop(h, self.kind(r))
        return v

    def lower_own(self, v, r: Res) -> int:
        return self.w.new(self.kind(r), v)

    def lift_end(self, h: int, t):
        return self.tasks.lift_end(h, t)

    def lower_end(self, v, t) -> int:
        if v.t != t:
            raise canon.AbiTrap(f"a {v.t[0]} of another type")
        return self.tasks.add(v)

    def lower_borrow(self, v, r: Res) -> int:
        if r.owner is not None and r.owner is self.prog.owner:
            return v                          # its own resource: what it stands for
        h = self.w.new(("borrow", self.kind(r)), v)
        self.w.lent[h] = self.borrower
        return h


class Running:
    """A composition in contexts: `make(i, imports)` makes program i's context, with
    its host functions by import index, and returns (context, memory). The programs
    call only programs instantiated before them. Calls that wait are left where they are
    and gone on with by `sched` (wasi3.py)."""

    def __init__(self, ln: Linked, wasi, make):
        from .wasi2 import Wasi2Part
        self.ln = ln
        self.parts = [Part(p, Wasi2Part(wasi)) for p in ln.progs]
        self.calls = 0                        # calls between programs
        self.sched = wasi3.Sched([p.tasks for p in self.parts])
        for i, (part, p) in enumerate(zip(self.parts, ln.progs)):
            fns = {j: f for j, im in enumerate(p.imports) if (f := self.host(part, im)) is not None}
            part.bind(*make(i, fns))

    def host(self, part: Part, im: Import):
        """The host function behind an import; None: not served (the call is denied)."""
        w = part.w

        def unlent(f):
            def drop(args):
                if args[0] & canon.M32 in part.lends:
                    raise canon.AbiTrap("a handle dropped while it is lent")
                return f(args)
            return drop
        if im.kind == "context":
            return None                       # (a global of the core)
        if im.kind == "builtin" or im.kind == "wasi" and "@0.3." in im.iface:
            if im.kind == "builtin":
                f = part.tasks.builtin(im.name, im.elem, im.async_)
            else:
                f = wasi3.grant(im.iface, im.name)
                f = f and part.tasks.host(f, im.type, im.async_)

            def host(args):
                if w.in_realloc:
                    raise canon.AbiTrap("an import called from cabi_realloc")
                w.calls[im.name] = w.calls.get(im.name, 0) + 1
                return f(args)
            return f and host
        if im.kind == "resource.drop" and "@0.3." in im.iface:
            f = wasi3.grant(im.iface, f"[resource-drop]{im.name}")
            return f and unlent(lambda args: (f(part.tasks, args[0] & canon.M32), [])[1])
        if im.kind == "wasi":
            return w.grant(im.iface, im.name)
        if im.kind == "resource.drop" and im.res.owner is None:
            f = w.grant(im.iface, f"[resource-drop]{im.name}")
            return f and unlent(f)

        def leave() -> None:
            if w.in_realloc:
                raise canon.AbiTrap("an import called from cabi_realloc")

        def call(args):
            leave()
            self.calls += 1
            return part.tasks.call(im, self.parts[im.prog].tasks, args)

        def new(args):
            leave()
            return [w.new(im.res, args[0] & canon.M32)]

        def rep(args):
            leave()
            return [w.get(args[0] & canon.M32, im.res)]

        def drop(args):
            leave()
            h = args[0] & canon.M32
            if h in w.lent:
                w.drop(h, im.res)
                return []
            v = part.lift_own(h, im.res)
            if im.prog >= 0:
                self.parts[im.prog].call(im.name, [v])
            return []
        return {"call": call, "resource.new": new, "resource.rep": rep, "resource.drop": drop}[im.kind]

    def run(self) -> int:
        """wasi:cli/run's run; the exit status."""
        from .wasi import ProcExit
        try:
            return self.parts[self.ln.start].tasks.main(self.ln.run, self.ln.callback, self.ln.async_)
        except ProcExit as e:
            return e.code


def model(data: bytes, wasi, max_pages: int = 256, **kw) -> Running:
    """A composition on the reference model, each program in a context of its own."""
    from .model import Context
    from .wasi import ModelMemory
    ln = link(data)

    def make(i, fns):
        ctx = Context(ln.progs[i].image(), imports=fns, max_pages=max_pages, **kw)
        return ctx, ModelMemory(ctx)
    return Running(ln, wasi, make)


def device(wpu, data: bytes, wasi, max_pages: int = 256, **kw) -> Running:
    """A composition in hardware contexts, one to a program. `close` frees them."""
    from .device import Program
    from .wasi import DeviceMemory
    ln = link(data)
    made: list[Program] = []

    class Ctx:
        def __init__(self, p: Program):
            self.p, self.call_nested, self.answer = p, p.call_nested, p.answer

        lender = property(lambda self: self.p.dev.lender, lambda self, f: setattr(self.p.dev, "lender", f))

        def invoke(self, name: str, args: list[int]) -> list[int]:
            return self.p.invoke(name, *args)

    def close() -> None:
        while made:
            made.pop().close()

    def make(i, fns):
        p = Program(wpu, ln.progs[i].image(), imports=fns, max_pages=max_pages, **kw)
        made.append(p)
        return Ctx(p), DeviceMemory(p.dev)
    try:
        r = Running(ln, wasi, make)
    except BaseException:
        close()
        raise
    r.close = close
    return r
