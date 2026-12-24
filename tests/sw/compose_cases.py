"""Compositions of two programs over a random component type T (R3 step B), checked
byte for byte against another implementation.

The library exports, over T: `echo` (a list of T, given back), `take` (one T: its flat
core values stored in memory), `give` (a T from a static area) and `sum` (a hash of
its memory, up to the allocator's top). The program calls them with values laid out by canon.py, then hashes its
own memory with the library's hash and compares with a constant: exit status 0 if it
is equal. The constant comes from the reference model's run, so status 0 under
Wasmtime means that both memories, every pointer and every allocation were the same.
"""

from __future__ import annotations

import random
import subprocess
from pathlib import Path

from wpu import canon
from wpu.image import F32, F64, I32, I64

PRIM = ["bool", "s8", "u8", "s16", "u16", "s32", "u32", "s64", "u64", "f32", "f64", "char", "string"]
CORE = {I32: "i32", I64: "i64", F32: "f32", F64: "f64"}
AREA, HEAP, PAGES = 0x100, 0x800, 1          # static values, the allocator's start


def _tup(n: int, *more):
    return ("tuple", ("u8",) * n + more)


# the edges random types rarely meet: 16 and 17 core parameters; a variant padded to
# its alignment; every join of two cases' core types; case numbers of 1 and 2 bytes
EDGES = [
    _tup(16), _tup(17), _tup(14, "string"), _tup(15, "string"),
    ("variant", (("a", "u64"), ("b", _tup(9)))), ("option", _tup(3, "u16")),
    ("variant", (("a", "f32"), ("b", "u32"))), ("variant", (("a", "f32"), ("b", "u64"))),
    ("variant", (("a", "f32"), ("b", "f64"))), ("variant", (("a", "f64"), ("b", "s64"))),
    ("variant", (("a", "f64"), ("b", "s8"))), ("result", "string", ("tuple", ("f64", "f32"))),
    ("option", ("enum", tuple(f"l{i}" for i in range(257)))), ("list", ("list", "string")),
]


def random_type(r: random.Random, depth: int = 3):
    k = r.choice(["prim"] * 3 + ["list", "record", "tuple", "variant", "option", "result", "flags", "enum"])
    if depth == 0 or k == "prim":
        return r.choice(PRIM)

    def sub():
        return random_type(r, depth - 1)

    def maybe():
        return sub() if r.random() < 0.7 else None
    if k in ("list", "option"):
        return (k, sub())
    if k == "record":
        return (k, tuple((f"f{i}", sub()) for i in range(r.randint(1, 5))))
    if k == "tuple":
        return (k, tuple(sub() for _ in range(r.randint(1, 5))))
    if k == "variant":
        return (k, tuple((f"c{i}", maybe()) for i in range(r.randint(1, 5))))
    if k == "result":
        return (k, maybe(), maybe())
    n = r.choice([1, 5, 8, 9, 16, 17, 32] if k == "flags" else [1, 3, 256, 257])
    return (k, tuple(f"l{i}" for i in range(n)))


def random_value(r: random.Random, t):
    if t == "bool":
        return r.randint(0, 1)
    if t == "char":
        return r.choice([0x41, 0xD7FF, 0xE000, 0x10FFFF, r.randrange(0xD800)])
    if t == "string":
        return "".join(r.choice("aZ\0é漢😀") for _ in range(r.randint(0, 6))).encode()
    if t in ("f32", "f64"):
        return canon._nan(t, r.getrandbits(32 if t == "f32" else 64))
    if isinstance(t, str):
        return r.getrandbits(8 * canon.INTS[t])
    k = t[0]
    if k == "list":
        v = [random_value(r, t[1]) for _ in range(r.randint(0, 4))]
        return bytes(v) if t[1] == "u8" else v
    if k in ("record", "tuple"):
        return [random_value(r, x) for x in canon._fields(t)]
    if k == "flags":
        return r.getrandbits(len(t[1]))
    c = canon._cases(t)
    i = r.randrange(len(c))
    return i, None if c[i] is None else random_value(r, c[i])


class _Static(canon.Side):
    """A memory being laid out: `put` a value, its lists and strings after it."""

    def __init__(self):
        self.b, self.top, self.mem = bytearray(HEAP), AREA, self

    def size(self):
        return len(self.b)

    def read(self, a, n):
        return bytes(self.b[a:a + n])

    def write(self, a, d):
        self.b[a:a + len(d)] = d

    def realloc(self, align, size):
        p = canon._up(self.top, align)
        self.top = p + size
        if self.top > HEAP:
            raise OverflowError("the static values do not fit")
        return p

    def put(self, t, v) -> int:
        p = self.realloc(canon.align(t), canon.size(t))
        canon.store(self, t, v, p)
        return p

    def segment(self) -> str:
        return "".join(f"\\{b:02x}" for b in self.b[AREA:self.top])


def wit(t) -> str:
    """The WIT package: T and what it is made of as named types."""
    decls: list[str] = []

    def name(t) -> str:
        if isinstance(t, str):
            return t
        k = t[0]
        if k == "list" or k == "option":
            return f"{k}<{name(t[1])}>"
        if k == "tuple":
            return f"tuple<{', '.join(name(x) for x in t[1])}>"
        if k == "result":
            a, b = t[1], t[2]
            if a is None and b is None:
                return "result"
            return f"result<{'_' if a is None else name(a)}{'' if b is None else ', ' + name(b)}>"
        if k == "record":
            body = ", ".join(f"{n}: {name(x)}" for n, x in t[1])
        elif k == "variant":
            body = ", ".join(n if x is None else f"{n}({name(x)})" for n, x in t[1])
        else:
            body = ", ".join(t[1])
        n = f"t{len(decls)}"
        decls.append(f"  {k} {n} {{ {body} }}")
        return n
    top = name(t)
    return ("package demo:t;\ninterface lib {\n" + "\n".join(decls) + f"\n  type t = {top};\n"
            "  echo: func(x: list<t>) -> list<t>;\n  take: func(x: t);\n  give: func() -> t;\n"
            "  sum: func() -> u32;\n}\nworld lib-w { export lib; }\n"
            "world prog-w { import lib; export wasi:cli/run@0.2.0; }\n")


HASH = """
  (func $hash (param $h i32) (result i32) (local $p i32)
    (loop $l
      (local.set $h (i32.mul (i32.xor (local.get $h) (i32.load (local.get $p))) (i32.const 16777619)))
      (local.set $p (i32.add (local.get $p) (i32.const 4)))
      (br_if $l (i32.lt_u (local.get $p) (global.get $top))))
    (local.get $h))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (local $p i32)
    (local.set $p (i32.and (i32.add (global.get $top) (i32.sub (local.get 2) (i32.const 1)))
                           (i32.sub (i32.const 0) (local.get 2))))
    (global.set $top (i32.add (local.get $p) (local.get 3)))
    (local.get $p))
"""
HEAD = f'(memory (export "memory") {PAGES} {PAGES}) (global $top (mut i32) (i32.const {HEAP}))'


def _params(t) -> str:
    return " ".join(CORE[f] for f in t)


def lib_wat(t, r: random.Random) -> str:
    s = _Static()
    take = canon.Func((("x", t),))
    give = canon.Func((), t)
    fl = canon.core_sig(take, False)[0]
    sig = canon.core_sig(give, False)[1]
    if canon.spills_result(give):
        p = s.put(t, random_value(r, t))
        body = f"(i32.const {p})"
    else:
        # one core value, any bits: what the lift makes of them is checked too
        ok = canon._lower_flat(s, t, random_value(r, t))
        junk = r.getrandbits(32) & ~0xFF if t in ("u8", "s8", "bool") else 0
        body = "".join({I32: f"(i32.const {ok[0] | junk})", I64: f"(i64.const {ok[0]})",
                        F32: f"(f32.reinterpret_i32 (i32.const {ok[0]}))",
                        F64: f"(f64.reinterpret_i64 (i64.const {ok[0]}))"}[f] for f in sig)
    stores = "\n    ".join(f"({CORE[f]}.store (i32.const {64 + 8 * i}) (local.get {i}))" for i, f in enumerate(fl))
    return f"""(module {HEAD}
  (data (i32.const {AREA}) "{s.segment()}") {HASH}
  (func (export "demo:t/lib#echo") (param i32 i32) (result i32)
    (i32.store (i32.const 16) (local.get 0)) (i32.store (i32.const 20) (local.get 1)) (i32.const 16))
  (func (export "cabi_post_demo:t/lib#echo") (param i32)
    (i32.store (i32.const 24) (i32.add (i32.load (i32.const 24)) (local.get 0))))
  (func (export "demo:t/lib#take") (param {_params(fl)})
    {stores})
  (func (export "demo:t/lib#give") (result {_params(sig)}) {body})
  (func (export "demo:t/lib#sum") (result i32) (call $hash (i32.const -2128831035))))"""


def prog_wat(t, r: random.Random, want: int) -> str:
    """`want` 0: the run stores nothing else and fails; the hash is at address 0 then."""
    s = _Static()
    lt = ("list", t)
    n = r.randint(2, 5)
    at = s.put(lt, b"".join(random_value(r, t).to_bytes(1, "little") for _ in range(n)) if t == "u8"
               else [random_value(r, t) for _ in range(n)])
    one = random_value(r, t)
    take, give = canon.Func((("x", t),)), canon.Func((), t)
    ps, _ = canon.core_sig(take, True)
    gp, gr = canon.core_sig(give, True)
    if canon.spills_params(take):
        args = f"(i32.const {s.put(('tuple', (t,)), [one])})"
    else:
        args = "".join({I32: f"(i32.const {v})", I64: f"(i64.const {v})", F32: f"(f32.reinterpret_i32 (i32.const {v}))",
                        F64: f"(f64.reinterpret_i64 (i64.const {v}))"}[f]
                       for f, v in zip(ps, canon._lower_flat(s, t, one)))
    ret = s.realloc(8, canon.size(t))
    give_call = (f"(call $give (i32.const {ret}))" if gp else
                 f"({CORE[gr[0]]}.store (i32.const {canon._up(ret, 8)}) (call $give))" if gr else "(call $give)")
    return f"""(module
  (import "demo:t/lib" "echo" (func $echo (param i32 i32 i32)))
  (import "demo:t/lib" "take" (func $take (param {_params(ps)})))
  (import "demo:t/lib" "give" (func $give (param {_params(gp)}) (result {_params(gr)})))
  (import "demo:t/lib" "sum" (func $sum (result i32)))
  {HEAD}
  (data (i32.const {AREA}) "{s.segment()}") {HASH}
  (func (export "wasi:cli/run@0.2.0#run") (result i32) (local $h i32)
    (call $echo (i32.load (i32.const {at})) (i32.load (i32.const {at + 4})) (i32.const 32))
    (call $take {args})
    {give_call}
    (local.set $h (call $hash (call $sum)))
    (i32.store (i32.const 0) (local.get $h))
    (i32.ne (local.get $h) (i32.const {want}))))"""


RUN_WIT = "package wasi:cli@0.2.0;\ninterface run { run: func() -> result; }\n"


def _compose(d: Path, wits: dict[str, str], progs: dict[str, str]) -> bytes:
    """`progs`: prog and those it needs (their WAT), each NAME for the world NAME-w,
    composed in directory d. wits: files under wit/."""
    for f, text in wits.items():
        (d / "wit" / f).parent.mkdir(parents=True, exist_ok=True)
        (d / "wit" / f).write_text(text)

    def tool(*a, by="wasm-tools"):
        subprocess.run([by, *map(str, a)], check=True, cwd=d, capture_output=True, text=True)
    for name, wat in progs.items():
        (d / f"{name}.wat").write_text(wat)
        tool("component", "embed", "wit", "-w", f"{name}-w", f"{name}.wat", "-o", f"{name}.core.wasm")
        tool("component", "new", f"{name}.core.wasm", "-o", f"{name}.wasm")
    if len(progs) > 2:                        # each may use those before it: wac
        (d / "all.wac").write_text("package demo:all;\n" + "".join(
            f"let {n} = new demo:{n} {{ {''.join(f'...{m}, ' for m in list(progs)[:i])}... }};\n"
            for i, n in enumerate(progs)) + "export prog...;\n")
        tool("compose", "all.wac", *(a for n in progs for a in ("--dep", f"demo:{n}={n}.wasm")), "-o", "both.wasm", by="wac")
    else:
        tool("compose", "prog.wasm", "-d", "lib.wasm", "-o", "both.wasm")
    return (d / "both.wasm").read_bytes()


def build(t, seed: int, d: Path, want: int = 0) -> bytes:
    """The composed component."""
    r = random.Random(seed)
    return _compose(d, {"t.wit": wit(t), "deps/cli.wit": RUN_WIT},
                    {"lib": lib_wat(t, r), "prog": prog_wat(t, r, want)})


# ----------------------------------------------------------------- a WASI resource
STREAM_WITS = {
    "s.wit": """package demo:s;
interface lib {
  use wasi:io/streams@0.2.0.{output-stream};
  lend: func(s: borrow<output-stream>);
  give: func(s: output-stream);
}
world lib-w { import wasi:io/streams@0.2.0; export lib; }
world prog-w { import wasi:cli/stdout@0.2.0; import lib; export wasi:cli/run@0.2.0; }
""",
    "deps/cli/cli.wit": RUN_WIT + """interface stdout {
  use wasi:io/streams@0.2.0.{output-stream};
  get-stdout: func() -> output-stream;
}
""",
    "deps/io/io.wit": """package wasi:io@0.2.0;
interface error { resource error; }
interface streams {
  use error.{error};
  variant stream-error { last-operation-failed(error), closed }
  resource output-stream {
    blocking-write-and-flush: func(contents: list<u8>) -> result<_, stream-error>;
  }
}
"""}
_IO = """(import "wasi:io/streams@0.2.0" "[method]output-stream.blocking-write-and-flush"
    (func $w (param i32 i32 i32 i32)))
  (import "wasi:io/streams@0.2.0" "[resource-drop]output-stream" (func $drop (param i32)))"""
STREAM_LIB = f"""(module {_IO}
  (memory (export "memory") 1) (data (i32.const 16) "lent\\0agiven\\0a")
  (func (export "demo:s/lib#lend") (param $h i32)
    (call $w (local.get $h) (i32.const 16) (i32.const 5) (i32.const 0)) (call $drop (local.get $h)))
  (func (export "demo:s/lib#give") (param $h i32)
    (call $w (local.get $h) (i32.const 21) (i32.const 6) (i32.const 0)) (call $drop (local.get $h))))"""
STREAM_PROG = """(module
  (import "wasi:io/streams@0.2.0" "[method]output-stream.blocking-write-and-flush"
    (func $w (param i32 i32 i32 i32)))
  (import "wasi:cli/stdout@0.2.0" "get-stdout" (func $get (result i32)))
  (import "demo:s/lib" "lend" (func $lend (param i32)))
  (import "demo:s/lib" "give" (func $give (param i32)))
  (memory (export "memory") 1) (data (i32.const 16) "own\\0a")
  (func (export "wasi:cli/run@0.2.0#run") (result i32) (local $h i32)
    (local.set $h (call $get))
    (call $lend (local.get $h))
    (call $w (local.get $h) (i32.const 16) (i32.const 4) (i32.const 0))
    (call $lend (local.get $h))
    (call $give (local.get $h))
    (i32.const 0)))"""


def stream(d: Path) -> bytes:
    """The program gets stdout and lends it to the library, which writes a line and
    drops the borrowed handle; writes a line itself; lends it again, then gives it away:
    the library writes the last line and drops it."""
    return _compose(d, STREAM_WITS, {"lib": STREAM_LIB, "prog": STREAM_PROG})


# ----------------------------------------------------------------- all of them
def all_cases(seeds) -> dict[str, tuple[bytes, int | str, bytes, int]]:
    """Every composition, by name: the component, how it ends on the model (a status or
    a trap's name), what it prints and the calls between its programs. `seeds`: the
    random types (below 0: EDGES)."""
    import tempfile
    from wpu import compose
    from wpu.model import TrapError
    from wpu.wasi2 import Wasi2
    src = (Path(__file__).parent / "compose_resource.wat").read_text()
    out: dict = {}

    def add(name: str, data: bytes):
        said: list = []
        r = compose.model(data, Wasi2(stdout=said.append), max_pages=2)
        try:
            end = r.run()
        except TrapError as e:
            end = e.code.name
        out[name] = data, end, b"".join(said), r.calls
        return r
    for name, old, new in (("resource", "", ""),
                           ("away", "(call $drop (local.get $b))", "(call $drop (local.get $a))"),
                           ("lentgiven", "(call $two (local.get $a) (call $make (i32.const 44)))",
                            "(call $two (local.get $a) (local.get $a))"),
                           ("trap", "(call $drop (local.get $h)) (local.get $r)", "unreachable")):
        assert not old or src.count(old) == 1
        add(name, subprocess.run(["wasm-tools", "parse", "-"], input=(src.replace(old, new) if old else src).encode(),
                                 check=True, capture_output=True).stdout)
    with tempfile.TemporaryDirectory() as x:
        add("stream", stream(Path(x)))
    for seed in seeds:
        t = EDGES[seed] if seed < 0 else random_type(random.Random(seed))
        with tempfile.TemporaryDirectory() as x:
            try:
                m = add(f"type{seed}", build(t, seed, Path(x)))
            except OverflowError:
                continue
            h = int.from_bytes(m.parts[-1].mem.read(0, 4), "little")
            add(f"type{seed}", build(t, seed, Path(x), h))
    assert [out[k][1] for k in ("resource", "away", "lentgiven", "trap", "stream")] \
        == [0, "UNREACHABLE", "UNREACHABLE", "UNREACHABLE", 0]
    assert all(v[1] == 0 for k, v in out.items() if k.startswith("type"))
    return out
