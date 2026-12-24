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
            "task": p3_cases.build("task-exit")}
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
