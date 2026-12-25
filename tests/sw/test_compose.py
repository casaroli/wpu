"""Compositions (R3 step B) on the reference model, against Wasmtime: compose_cases.py
over random types and the ABI's edges, resources with destructors, and what the linker
refuses."""

import random
import shutil
import subprocess
from pathlib import Path

import compose_cases as cc
import p3_cases
import pytest

from wpu import compose
from wpu.component import NotAProgram
from wpu.model import TrapError
from wpu.wasi2 import Wasi2

HERE = Path(__file__).parent
TOOLS = shutil.which("wasm-tools") and shutil.which("wasmtime")
needs_tools = pytest.mark.skipif(not TOOLS, reason="needs wasm-tools and wasmtime")


def wat(text: str) -> bytes:
    return subprocess.run(["wasm-tools", "parse", "-"], input=text.encode(), check=True,
                          capture_output=True).stdout


def wasmtime(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["wasmtime", "run", str(path)], capture_output=True, text=True)


def run(data: bytes) -> tuple[int, compose.Running]:
    r = compose.model(data, Wasi2())
    return r.run(), r


@needs_tools
@pytest.mark.parametrize("seed", range(-len(cc.EDGES), 40))
def test_same_memory(seed, tmp_path):
    """Both programs' memories after the calls, as under Wasmtime (their hash)."""
    t = cc.EDGES[seed] if seed < 0 else cc.random_type(random.Random(seed))
    try:
        rc, r = run(cc.build(t, seed, tmp_path))
    except OverflowError:
        pytest.skip("the static values do not fit")
    assert rc == 1 and r.calls == 4              # (no hash to compare with yet)
    h = int.from_bytes(r.parts[-1].mem.read(0, 4), "little")
    assert run(cc.build(t, seed, tmp_path, h))[0] == 0
    p = wasmtime(tmp_path / "both.wasm")
    assert p.returncode == 0, p.stderr


@needs_tools
@pytest.mark.parametrize("seed", range(12))
def test_values(seed, tmp_path):
    """Functions of values only (the core may call them itself, D-105): both memories
    as under Wasmtime, and every import but the hash's made direct."""
    data = cc.values(seed, tmp_path)
    assert all(im.direct for p in compose.link(data).progs for im in p.imports if im.kind == "call")
    rc, r = run(data)
    assert rc == 1
    h = int.from_bytes(r.parts[-1].mem.read(0, 4), "little")
    assert run(cc.values(seed, tmp_path, h))[0] == 0
    p = wasmtime(tmp_path / "both.wasm")
    assert p.returncode == 0, p.stderr


@needs_tools
@pytest.mark.parametrize("seed", range(24))
def test_lists(seed, tmp_path):
    """Functions that take lists and strings (D-110): the callee copies those that the core
    lends it, the others go through the host."""
    data = cc.values(seed, tmp_path, lists=True)
    ln = compose.link(data)
    ims = [im for p in ln.progs for im in p.imports if im.kind == "call" and im.name != "demo:v/lib#sum"]
    for im in ims:
        ls = [p for _, p in im.type.params if p == "string" or p[0] == "list"]
        ok = [p == "string" or compose._plain(p[1]) and p[1] != ("tuple", ("u8",) * 3) for p in ls]
        assert im.direct == (all(ok) and len(ok) <= 2) and len(im.lends) == im.direct * len(ls), im
    rc, r = run(data)
    assert rc == 1
    h = int.from_bytes(r.parts[-1].mem.read(0, 4), "little")
    assert run(cc.values(seed, tmp_path, h, lists=True))[0] == 0
    p = wasmtime(tmp_path / "both.wasm")
    assert p.returncode == 0, p.stderr


@needs_tools
@pytest.mark.parametrize("bad", cc.BAD_LISTS)
def test_lists_bad(bad, tmp_path):
    data = cc.values(1, tmp_path, bad=bad, lists=True)
    assert compose.link(data).progs[1].imports[-2].direct
    with pytest.raises(TrapError):
        run(data)
    p = wasmtime(tmp_path / "both.wasm")       # (1: its adapter's own error)
    assert p.returncode not in (0, 1) or "invalid utf8" in p.stderr


def test_utf8():
    """compose.UTF8 is utf8.wat's function, and says what Python's decoder says."""
    from wasmtime import wat2wasm
    from wpu.convert import convert, parse
    from wpu.model import Context
    w = bytes(wat2wasm((HERE / "utf8.wat").read_text()))
    b = parse(w).bodies[0]
    assert w[b.offset:b.end] == compose.UTF8
    r = random.Random(8)
    good = ["", "a", "é", "…", "😀", "a" * 8, "\x7f\x80\u07ff\u0800\ud7ff\ue000\uffff\U00010000\U0010ffff"]
    cases = [bytes([a, b]) for a in (0xC1, 0xC2, 0xDF) for b in (0x7F, 0x80, 0xBF, 0xC0)]
    cases += [bytes([a, b, 0x80]) for a in (0xE0, 0xE1, 0xED, 0xEE, 0xEF) for b in (0x7F, 0x80, 0x9F, 0xA0, 0xBF, 0xC0)]
    cases += [bytes([a, b, 0x80, 0xBF]) for a in (0xF0, 0xF1, 0xF3, 0xF4, 0xF5, 0xFF) for b in (0x7F, 0x80, 0x8F, 0x90, 0xBF, 0xC0)]
    for _ in range(400):
        x = bytearray("".join(r.choice(good + ["x" * r.randrange(20)]) for _ in range(r.randrange(6))).encode())
        for _ in range(r.randrange(3) if x else 0):
            x[r.randrange(len(x))] = r.choice([r.randrange(256), 0x80, 0xBF, 0xC0])
        cases.append(bytes(x[:r.randint(0, len(x))]))
    n = 0
    for x in cases:
        c, at = Context(convert(w)), r.randrange(9)
        c.mem[at:at + len(x) + 3] = x + b"\x80\x80\x80"         # (what follows is not looked at)
        try:
            x.decode()
        except UnicodeDecodeError:
            n += 1
            with pytest.raises(TrapError):
                c.invoke("check", [at, len(x)])
        else:
            c.invoke("check", [at, len(x)])
    assert 100 < n < len(cases) - 100


@needs_tools
def test_chain(tmp_path):
    """Three programs, each calling the one before it."""
    rc, r = run(cc.chain(tmp_path))
    assert rc == 1 and r.calls == 360
    h = int.from_bytes(r.parts[-1].mem.read(0, 4), "little")
    assert run(cc.chain(tmp_path, h))[0] == 0
    p = wasmtime(tmp_path / "both.wasm")
    assert p.returncode == 0, p.stderr


@needs_tools
def test_values_bad(tmp_path):
    data = cc.values(1, tmp_path, bad=True)
    with pytest.raises(TrapError):
        run(data)
    assert wasmtime(tmp_path / "both.wasm").returncode not in (0, 1)


def test_normal():
    """The code that makes a core value what the ABI makes of it (compose._normal), for
    random bits of every type: as canon.py lifts and lowers them, NaNs too."""
    from wpu import canon
    from wpu.convert import Converter
    from wpu.model import Context
    r = random.Random(3)
    types = [*cc.VALUES, *(cc._typed((k, n)) for k in ("flags", "enum") for n in (1, 5, 8, 16, 31, 32, 257)
                           if k == "enum" or n <= 32)]
    leb = compose._leb
    for t in types:
        v, = compose._values(t)
        f, = canon.flat(t)
        code = compose._normal(v, 0) or b"\x20\0"
        body = b"\0" + code + b"\x0b"
        sec = [(1, b"\x01\x60\x01" + bytes([f]) + b"\x01" + bytes([f])), (3, b"\x01\0"), (7, b"\x01\x01f\0\0"),
               (10, b"\x01" + leb(len(body)) + body)]
        img = Converter(b"\0asm\x01\0\0\0" + b"".join(bytes([i]) + leb(len(b)) + b for i, b in sec)).run()
        n = 64 if f in (compose.I64, 0x7C) else 32
        cases = [r.getrandbits(n) >> r.randrange(n) for _ in range(60)]
        cases += [0, 1, (1 << n) - 1, 0x7F80_0001, 0x7FF0_0000_0000_0001 % (1 << n), 0xD7FF, 0xD800, 0xDFFF, 0xE000,
                  0x10_FFFF, 0x11_0000, 255, 256, 257, 0xFFC0_0000]
        for x in cases:
            try:
                want = canon._lower_flat(None, t, canon._lift_flat(None, t, iter([x])))[0]
            except canon.AbiTrap:
                want = None
            try:
                got = Context(img).invoke("f", [x])[0]
            except TrapError:
                got = None
            assert got == want, (t, hex(x))


@needs_tools
def test_resource(tmp_path):
    data = wat((HERE / "compose_resource.wat").read_text())
    (tmp_path / "r.wasm").write_bytes(data)
    assert wasmtime(tmp_path / "r.wasm").returncode == 0
    rc, r = run(data)
    assert rc == 0 and len(r.parts) == 3
    assert [h[1] for p in r.parts for h in p.w.handles if h] == [44], "every other handle dropped"


@needs_tools
def test_stream(tmp_path):
    """A WASI resource (stdout) lent to another program, and given to it."""
    data = cc.stream(tmp_path)
    want = wasmtime(tmp_path / "both.wasm")
    assert (want.returncode, want.stdout) == (0, "lent\nown\nlent\ngiven\n")
    out: list = []
    r = compose.model(data, Wasi2(stdout=out.append))
    assert r.run() == 0 and b"".join(out).decode() == want.stdout
    assert not any(h for p in r.parts for h in p.w.handles)


@needs_tools
@pytest.mark.parametrize("old, new", [
    ("(call $drop (local.get $b))", "(call $drop (local.get $a))"),       # given away
    ("(call $drop (local.get $b))", "(call $drop (i32.const 77))"),       # never one
    ("(call $get (local.get $b)) (i32.const 22)", "(call $get (i32.const 0)) (i32.const 22)"),
    ("(call $two (local.get $a) (call $make (i32.const 44)))",            # lent and given at once
     "(call $two (local.get $a) (local.get $a))"),
])
def test_bad_handles_trap(old, new, tmp_path):
    text = (HERE / "compose_resource.wat").read_text()
    assert text.count(old) == 1
    data = wat(text.replace(old, new))
    (tmp_path / "r.wasm").write_bytes(data)
    p = wasmtime(tmp_path / "r.wasm")
    assert p.returncode == 1 and ("handle" in p.stderr or "resource" in p.stderr), p.stderr
    with pytest.raises(TrapError):
        run(data)


@needs_tools
@pytest.mark.parametrize("text, why", [
    ("(component)", "no program module"),
    ("(component (core module $m) (core instance (instantiate $m)))", "wasi:cli/run"),
    ("""(component (core module $a (func (export "f"))) (core instance $a (instantiate $a))
        (core module $b (import "a" "f" (func))) (core instance (instantiate $b (with "a" (instance $a)))))""",
     "not a canonical function"),
])
def test_refused(text, why):
    with pytest.raises(NotAProgram, match=why):
        compose.link(wat(text))


@needs_tools
def test_manager_files(tmp_path):
    """The native manager's test files (compose.rs) are what the converter makes now."""
    made = {"resource": wat((HERE / "compose_resource.wat").read_text()), "variant": cc.build(cc.EDGES[11], 1, tmp_path),
            "task": p3_cases.build("task-exit"), "lists": cc.values(1, tmp_path / "lists", lists=True, rounds=1)}
    for name, data in made.items():
        f = HERE.parents[1] / "sw" / "wpu-mgr" / "testdata" / f"{name}.wpu"
        assert compose.file_bytes(data) == f.read_bytes(), f"write {f} again"


@needs_tools
def test_damaged(tmp_path):
    """Any byte changed: refused, or linked; never another exception."""
    from wpu.convert import ConvertError
    data = wat((HERE / "compose_resource.wat").read_text())
    r = random.Random(1)
    refused = 0
    for _ in range(3000):
        b = bytearray(data)
        for _ in range(r.randint(1, 3)):
            b[r.randrange(8, len(b))] = r.getrandbits(8)
        try:
            compose.link(bytes(b[:r.randrange(8, len(b))] if r.random() < 0.1 else b))
        except ConvertError:
            refused += 1
    assert refused > 1000
