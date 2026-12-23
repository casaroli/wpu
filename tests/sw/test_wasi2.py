"""WASI 0.2 programs (R3, D-095, D-096) on the reference model: the converter takes
the components wasm32-wasip2 makes, the model runs them with the manager's WASI 0.2
(sw/wpu/wasi2.py) and gives Wasmtime's output; nested calls into a context in a host
call keep the call's state; a bad handle traps. The core: tests/rtl/test_core.py
wasi_p2."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import p2_cases
import pytest
import wasmtime

from wpu import component
from wpu.convert import convert
from wpu.image import Image
from wpu.isa import Trap
from wpu.model import Context, TrapError
from wpu.wasi import run_model
from wpu.wasi2 import AbiTrap, Wasi2

ROOT = Path(__file__).resolve().parents[2]
P2 = ROOT / "build/board/wasi/p2"
TEXT = (ROOT / "README.md").read_bytes()[:4000]


@pytest.fixture(scope="module")
def progs():
    subprocess.run(["make", "-s", *(f"build/board/wasi/p2/{p}.wasm" for p in ("textstats", "primes"))],
                   cwd=ROOT, check=True)
    return {p: (P2 / f"{p}.wasm").read_bytes() for p in ("textstats", "primes")}


def test_unpack(progs):
    for name, n in (("textstats", 29), ("primes", 26)):
        p = component.unpack(progs[name])
        assert p.run == "wasi:cli/run@0.2.12#run" and p.realloc == "cabi_realloc"
        assert len(p.imports) == n and p.exports == ["wasi:cli/run@0.2.12"]
        assert ("wasi:cli/environment@0.2.12", "get-arguments", "lower") in p.imports
        img = Image.from_bytes(convert(progs[name]).to_bytes())
        assert img.component is not None and img.component.run == p.run
        assert [(im.module, im.name) for im in img.imports[:len(p.imports)]] == \
            [(m, nm) for m, nm, _ in p.imports]


def test_not_a_program():
    assert not component.is_component(wasmtime.wat2wasm("(module)"))
    with pytest.raises(component.NotAProgram):
        component.unpack(b"\0asm\x0d\x00\x01\x00")           # no program module
    # a component around one module that exports no wasi:cli/run
    comp = subprocess.run(["wasm-tools", "parse", "-"], input=b"""
        (component (core module $m (func (export "f"))) (core instance (instantiate $m)))""",
        capture_output=True, check=True).stdout
    with pytest.raises(component.NotAProgram, match="wasi:cli/run"):
        component.unpack(comp)


def _run(wasm: bytes, args, stdin: bytes):
    o, e = [], []
    w = Wasi2(args=args, env={"USER": "me"}, stdin=stdin, stdout=o.append, stderr=e.append)
    return run_model(wasm, w), b"".join(o), b"".join(e)


@pytest.mark.skipif(shutil.which("wasmtime") is None, reason="no wasmtime CLI")
@pytest.mark.parametrize("name,args,stdin", [
    ("primes", ["primes", "2000"], b""),
    ("primes", ["primes"], b""),
    ("textstats", ["textstats"], TEXT),
    ("textstats", ["textstats"], b""),           # no words: exit 3
])
def test_against_wasmtime(progs, tmp_path, name, args, stdin):
    f = tmp_path / f"{name}.wasm"
    f.write_bytes(progs[name])
    r = subprocess.run(["wasmtime", "run", "--env", "USER=me", str(f), *args[1:]], input=stdin,
                       capture_output=True)
    assert _run(progs[name], args, stdin) == (r.returncode, r.stdout, r.stderr)


# a host function that calls back into the program (D-095): "twice" calls the
# export "cb" in the middle of its host call, and cb itself makes a host call
NESTED = """
(module
  (import "host" "twice" (func $twice (param i32 i32) (result i32)))
  (import "host" "add" (func $add (param i32 i32) (result i32)))
  (global $g (mut i32) (i32.const 0))
  (func (export "cb") (param i32) (result i32)
    (global.set $g (i32.add (global.get $g) (i32.const 1)))
    (call $add (local.get 0) (global.get $g)))
  (func (export "bad") (param i32) (result i32) unreachable)
  (func (export "main") (param i32) (result i32)
    (local i32)
    (local.set 1 (i32.const 1000))
    (i32.add (i32.add (call $twice (local.get 0) (i32.const 7)) (local.get 1))
             (global.get $g))))
"""


def _nested(callee: str):
    img = convert(wasmtime.wat2wasm(NESTED))
    by = {im.name: im.wasm_index for im in img.imports}
    ctx: list[Context] = []

    def twice(a):
        x, y = a
        r1 = ctx[0].call_nested(callee, [x])[0]
        r2 = ctx[0].call_nested(callee, [y])[0]
        return [r1 * 100 + r2]
    c = Context(img, imports={by["twice"]: twice, by["add"]: lambda a: [a[0] + a[1]]})
    ctx.append(c)
    return c


def test_nested_call():
    c = _nested("cb")
    # cb(5) = 5 + 1, cb(7) = 7 + 2: 6 * 100 + 9 = 609; + 1000 + g (2)
    assert c.invoke("main", [5]) == [609 + 1000 + 2]
    assert c.cstack == [] and c.sp == 1


def test_nested_trap():
    c = _nested("bad")
    with pytest.raises(TrapError) as e:
        c.invoke("main", [5])
    assert e.value.code == Trap.UNREACHABLE


def test_bad_handle_traps():
    w = Wasi2()
    h = w.new("output-stream", 1)
    w.drop(h, "output-stream")
    with pytest.raises(AbiTrap):
        w.get(h, "output-stream")
    with pytest.raises(AbiTrap):
        w.get(w.new("pollable", None), "output-stream")


def test_no_import_from_realloc():
    """The canonical ABI: cabi_realloc may not leave its component. The list comes
    before its strings."""
    w = Wasi2(args=["a", "bc"])
    seen = []
    now = w.grant("wasi:clocks/monotonic-clock@0.2.0", "now")

    class Mem:
        def size(self): return 1 << 16
        def write(self, a, d): pass
        def put(self, a, fmt, *v): pass
    w.bind(Mem(), lambda name, a: seen.append(a[2:]) or [4096])
    w.grant("wasi:cli/environment@0.2.0", "get-arguments")([64])
    assert seen == [[4, 16], [1, 1], [1, 2]]
    w.bind(Mem(), lambda name, a: now([]))
    with pytest.raises(AbiTrap):
        w.grant("wasi:cli/environment@0.2.0", "get-arguments")([64])
    assert len(now([])) == 1                    # allowed again


@pytest.mark.parametrize("name", p2_cases.CASES)
def test_realloc_cases(name):
    """cabi_realloc that grows the memory, traps, calls an import, gives bad addresses."""
    want = p2_cases.CASES[name][2]
    out: list[bytes] = []
    args = [name, *p2_cases.ARGS]
    img = Image.from_bytes(p2_cases.image(name))
    w = Wasi2(args=args, stdout=out.append)
    if isinstance(want, int):
        assert run_model(img, w, max_pages=64) == want
    else:
        with pytest.raises(TrapError) as e:
            run_model(img, w, max_pages=64)
        assert e.value.code.name == want
    assert b"".join(out) == p2_cases.expected(name, args)
