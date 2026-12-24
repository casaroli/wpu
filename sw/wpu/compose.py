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
    `async_`: lowered `async`, or an async built-in."""
    kind: str
    iface: str = ""
    name: str = ""
    type: canon.Func | None = None
    prog: int = -1
    post: str | None = None
    res: Res | None = None
    elem: object = None
    async_: bool = False


@dataclass
class Prog:
    main: bytes
    realloc: str | None
    imports: list[Import]
    owner: object = None                      # its component instance
    # imports the core serves itself: index -> ("context.get" | "context.set", slot);
    # slot "tls": the shim's global
    natives: dict[int, tuple[str, int | str]] = field(default_factory=dict)

    def image(self):
        from .convert import Converter
        return Converter(self.main, natives=self.natives).run()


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


def link(data: bytes) -> Linked:
    ln = _Linker()
    top = ln.run(Comp(data, None), None)
    # the shims: name -> what the fixup put behind it
    glue: set[int] = set()
    behind: dict[tuple[int, str], object] = {}
    wraps: dict[tuple[int, str], tuple[Wrapper, CoreInst]] = {}
    for x in ln.insts:
        if not {"shim", "actual"} <= set(x.args) <= {"shim", "actual", "main"}:
            continue
        shim, actual = x.args["shim"], x.args["actual"]
        if shim.module is None or shim.args:
            raise NotAProgram("the fixup's shim is not an instance of a module without imports")
        fix = _fixup(x.module)
        wraps |= {(id(x), n): (w, x) for n, w in fix.exports.items()}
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

    def lifted(f: Lifted, what: str) -> tuple[int, str, str | None]:
        v = core(f.core)
        if not isinstance(v, CoreExport) or id(v.inst) not in index:
            raise NotAProgram(f"{what} is not a program's export")
        i = index[id(v.inst)]
        options(i, f.opts, f.type, what, False)
        if "async" in f.opts:
            raise NotAProgram(f"{what} is lifted async: calls between programs are not yet (step C4)")
        want = canon.core_sig(f.type, lowering=False)
        if sig(i, v.name) != want:
            raise NotAProgram(f"{what}: the core type of {v.name} is not its type's")
        post = None
        if "post-return" in f.opts:
            post = own(f.opts["post-return"], i, f"{what}: post-return")
            if sig(i, post) != (want[1], ()):
                raise NotAProgram(f"{what}: post-return's type")
        return i, v.name, post

    # each program's realloc: the one its functions are lifted and lowered with
    realloc: dict[int, str] = {}
    out = []
    for i, (x, m) in enumerate(zip(progs, mods)):
        imps, natives = [], {}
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
                            canon.Func((("", t[1]),)), what, v.kind.endswith(".read"))
                    if t[1] is not None and "memory" not in v.opts:
                        raise NotAProgram(f"{what}: no memory given")
                want = builtin_sig(v.kind, t)
                imps.append(Import("builtin", name=v.kind, elem=t, async_="async" in v.opts))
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
                imps.append(im)
            else:
                f = v.target
                options(i, v.opts, f.type, what, True)
                a = "async" in v.opts
                want = canon.async_sig(f.type) if a else canon.core_sig(f.type, lowering=True)
                if isinstance(f, HostFunc):
                    imps.append(Import("wasi", f.iface, f.name, f.type, async_=a))
                elif a:
                    raise NotAProgram(f"{what}: an async call between programs is not supported yet (step C4)")
                else:
                    k, name, post = lifted(f, what)
                    if k >= i:
                        raise NotAProgram(f"{what} calls a program that is not there yet")
                    imps.append(Import("call", mod, name, f.type, k, post))
            if got != want:
                raise NotAProgram(f"{what}: its core type {got} is not its type's {want}")
        out.append(Prog(x.module, None, imps, x.owner, natives))

    def finish(*a, **kw) -> Linked:
        for i, p in enumerate(out):
            p.realloc = realloc.get(i)
            if i in added:
                p.main = add_functions(p.main, added[i])
        return Linked(out, *a, ln.world, list(top.exports), **kw)

    for n, (sort, v) in top.exports.items():
        a = n.startswith("wasi:cli/run@0.3.")
        if sort == "instance" and (a or n.startswith("wasi:cli/run@0.2.")) and v.exports.get("run", ("",))[0] == "func":
            f = v.exports["run"][1]
            if not isinstance(f, Lifted) or f.type != canon.Func((), ("result", None, None), a):
                raise NotAProgram("wasi:cli/run's run is not a program's")
            if "async" not in f.opts:
                start, run, _ = lifted(f, "run")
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
MAGIC, FORMAT = b"WPUC", 2
NONE = 0xFFFF_FFFF
MAX_PROGS = 16                                # sw/wpu-mgr/src/compose.rs
PRIM_CODES = ("bool", "s8", "u8", "s16", "u16", "s32", "u32", "s64", "u64", "f32", "f64", "char", "string")


def to_bytes(ln: Linked) -> bytes:
    """The composition for the native manager (sw/wpu-mgr/src/compose.rs reads it): the
    programs' images, and what each import stands for, types and resources resolved."""
    from .image import Component
    imgs = [p.image() for p in ln.progs]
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
        # (a task, lifted async, is in the header)
        imgs[i].component = Component(ln.run if i == ln.start and ln.callback is None else "", p.realloc)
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
                out.extend((OPCODES[im.name], im.async_, im.name in TYPED))
                if im.name in TYPED:
                    ty(im.elem)
            elif im.kind == "context":
                pass
            elif im.kind == "wasi":
                text(im.iface)
                text(im.name)
            elif im.kind == "call":
                u32(im.prog, func(im.prog, im.name), func(im.prog, im.post))
                fn_type(im.type)
            else:
                r = rid(im.res)
                u32(r)
                if im.prog >= 0:
                    dtors[r] = im.prog, im.name
    body, out = out, bytearray(MAGIC)
    u32(FORMAT, len(imgs), ln.start, NONE if ln.callback is None else func(ln.start, ln.run),
        func(ln.start, ln.callback), len(res))
    for i, r in enumerate(res):
        u32(NONE if r.owner is None else owner(r.owner))
        text(r.name)
        p, name = dtors.get(i, (-1, None))
        u32(NONE if name is None else p, func(p, name))
    return bytes(out + body)


def file_bytes(data: bytes) -> bytes:
    """What the managers load for a Wasm module, a WASI 0.2 program or a composition."""
    from . import component
    from .convert import convert
    if component.is_component(data):
        ln = link(data)
        if len(ln.progs) > 1 or ln.async_:
            return to_bytes(ln)
    return convert(data).to_bytes()


# ------------------------------------------------------------------ running one
class Part(canon.Side):
    """One program of a running composition: its context (`ctx`: invoke, call_nested),
    its memory and its WASI state, which holds its handles."""

    def __init__(self, prog: Prog, w):
        self.prog, self.w = prog, w
        w.realloc_name = prog.realloc or "cabi_realloc"
        self.ctx = None
        self.busy = False                     # its context is in a call
        self.lending: list[int] = []          # its own handles lent in the call it makes
        self.tasks = wasi3.Async(self)             # WASI 0.3: streams, futures, waitable sets

    def bind(self, ctx, mem) -> None:
        self.ctx, self.mem = ctx, mem
        self.w.bind(mem, self.call)

    def call(self, name: str, args: list[int]) -> list[int]:
        if self.busy:                         # in a host call: above it (D-095)
            return self.ctx.call_nested(name, args)
        self.busy = True
        try:
            return self.ctx.invoke(name, args)
        finally:
            self.busy = False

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
        return v

    def lift_own(self, h: int, r: Res):
        v = self.w.get(h, self.kind(r))
        if h in self.lending or h in self.w.lent:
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
        self.w.lent.append(h)
        return h


class Running:
    """A composition in contexts: `make(i, imports)` makes program i's context, with
    its host functions by import index, and returns (context, memory). The programs
    call each other through canon.call; a program runs one call at a time, and calls
    only programs instantiated before it, so none is entered twice."""

    def __init__(self, ln: Linked, wasi, make):
        from .wasi2 import Wasi2Part
        self.ln = ln
        self.parts = [Part(p, Wasi2Part(wasi)) for p in ln.progs]
        self.calls = 0                        # calls between programs
        for i, (part, p) in enumerate(zip(self.parts, ln.progs)):
            fns = {j: f for j, im in enumerate(p.imports) if (f := self.host(part, im)) is not None}
            part.bind(*make(i, fns))

    def host(self, part: Part, im: Import):
        """The host function behind an import; None: not served (the call is denied)."""
        w = part.w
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
            return f and (lambda args: (f(part.tasks, args[0] & canon.M32), [])[1])
        if im.kind == "wasi":
            return w.grant(im.iface, im.name)
        if im.kind == "resource.drop" and im.res.owner is None:
            return w.grant(im.iface, f"[resource-drop]{im.name}")

        def leave() -> None:
            if w.in_realloc:
                raise canon.AbiTrap("an import called from cabi_realloc")

        def call(args):
            leave()
            self.calls += 1
            callee = self.parts[im.prog]
            if callee.busy:
                raise canon.AbiTrap("a component entered while it is in a call")
            res, got = canon.call(im.type, part, callee, lambda a: callee.call(im.name, a), args)
            if callee.w.lent:
                raise canon.AbiTrap("a borrowed handle kept past its call")
            part.lending = []
            if im.post is not None:
                callee.call(im.post, got)
            return res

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
            p = self.parts[self.ln.start]
            if self.ln.callback is not None:
                return p.tasks.run(p.call, self.ln.run, self.ln.callback)
            r = p.call(self.ln.run, [])
            return int(r[0] & 0xFF != 0)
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
            self.p, self.call_nested = p, p.call_nested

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
