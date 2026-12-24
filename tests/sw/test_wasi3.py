"""WASI 0.3 programs (R3 step C) on the reference model, against Wasmtime: programs
Rust and C make for wasm32-wasip3, and hand-written ones for the async canonical ABI's
rules (p3_cases.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import p3_cases
import p3_compose
import pytest

from wpu import component, compose
from wpu.model import TrapError
from wpu.wasi2 import AbiTrap, Wasi2

ROOT = Path(__file__).resolve().parents[2]
P3 = ROOT / "build/board/wasi/p3"
TEXT = (ROOT / "README.md").read_bytes()[:4000]
pytestmark = pytest.mark.skipif(shutil.which("wasmtime") is None or shutil.which("wasm-tools") is None,
                                reason="no wasmtime or wasm-tools CLI")


def _model(data: bytes, args=("p",), stdin=b""):
    """(status or "trap", stdout, stderr)"""
    o, e = [], []
    try:
        r = compose.model(data, Wasi2(args=args, env={"USER": "me"}, stdin=stdin, stdout=o.append,
                                      stderr=e.append)).run()
    except (TrapError, AbiTrap):
        r = "trap"
    return r, b"".join(o), b"".join(e)


def _wasmtime(f: Path, args=("p",), stdin=b""):
    # (the flag: wasi-libc uses the thread built-ins, also with one thread)
    r = subprocess.run(["wasmtime", "run", "-Wcomponent-model-threading",
                        "-Wcomponent-model-more-async-builtins", "--env", "USER=me", str(f), *args[1:]], input=stdin,
                       capture_output=True, timeout=30)
    trap = r.returncode == 134 or b"Error: failed to run main module" in r.stderr
    return "trap" if trap else r.returncode, r.stdout, r.stderr


@pytest.fixture(scope="module")
def progs():
    names = ("textstats", "primes", "stdio", "async")
    subprocess.run(["make", "-s", *(f"build/board/wasi/p3/{p}.wasm" for p in names)], cwd=ROOT, check=True)
    return {p: P3 / f"{p}.wasm" for p in names}


@pytest.mark.parametrize("name,args,stdin", [
    ("primes", ["primes", "2000"], b""),
    ("primes", ["primes"], b""),
    ("textstats", ["textstats"], TEXT),
    ("textstats", ["textstats"], b""),           # no words: exit 3
    ("stdio", ["stdio", "a", "b c"], TEXT),
    ("stdio", ["stdio"], b""),                   # panics
    ("async", ["async"], b""),                   # a library's async functions
])
def test_against_wasmtime(progs, name, args, stdin):
    got, want = _model(progs[name].read_bytes(), args, stdin), _wasmtime(progs[name], args, stdin)
    assert got[:2] == want[:2]
    assert want[2].startswith(got[2]) if want[0] == "trap" else got[2] == want[2]


def test_native_context(progs):
    """The task's storage (the stack pointer) and the TLS base are globals of the core:
    no import of them is ever called."""
    ln = compose.link(progs["stdio"].read_bytes())
    p = ln.progs[0]
    assert sorted(p.natives.values(), key=str) == sorted(
        [(f"context.{op}", s) for op in ("get", "set") for s in ("tls", 0)], key=str)
    assert ln.async_ and p.realloc.startswith("wpu:task-") and ln.run.startswith("wpu:wrapped-")
    with pytest.raises(component.NotAProgram, match="0.3"):
        component.unpack(progs["stdio"].read_bytes())


@pytest.mark.parametrize("name", p3_cases.NAMES)
def test_rules(tmp_path, name):
    data, stdin = p3_cases.build(name), TEXT if name in ("passed-on", "stdin-dropped") else b""
    got = _model(data, stdin=stdin)
    if name in p3_cases.TRAPS_HERE:
        assert got[0] == "trap"
        return
    f = tmp_path / "c.wasm"
    f.write_bytes(data)
    want = _wasmtime(f, stdin=stdin)
    assert got[0] == want[0]
    if name in p3_cases.RUNS_ON:
        assert got[1] != b"" and want[1] == b""
    else:
        assert got[1] == want[1]


@pytest.mark.parametrize("name", p3_compose.NAMES)
def test_calls_between_programs(tmp_path, name):
    """Async calls from one program to another (step C4)."""
    data = p3_compose.build(name)
    (tmp_path / "c.wasm").write_bytes(data)
    got, want = _model(data), _wasmtime(tmp_path / "c.wasm")
    assert got[:2] == want[:2]
    assert want[0] == "trap" or len(want[1]) >= 4


@pytest.mark.parametrize("name,sig,want", [
    ("sig-cancel", 15, (143, [1, 1, 6])), ("sig-cancel", 2, (130, [1, 1, 6])), ("sig-return", 15, (0, [1, 1, 6])),
    ("sig-later", 15, (143, [1, 1, 6, 1])), ("sig-unasked", 0, ("trap", [])),
    ("sig-cancel", None, ("trap", [1])),         # no signal can come: nothing ends the wait
])
def test_signals(name, sig, want):
    """A signal cancels the program's own task, which is told and ends as it likes (D-102)."""
    out: list[bytes] = []
    w = Wasi2(stdout=out.append)
    if sig is not None:
        w.signal = lambda: sig if out else 0     # (once it has printed its first line)
    try:
        end = compose.model(p3_cases.build(name), w).run()
    except (TrapError, AbiTrap):
        end = "trap"
    b = b"".join(out)
    assert (end, [int.from_bytes(b[i:i + 4], "little") for i in range(0, len(b), 4)]) == want
