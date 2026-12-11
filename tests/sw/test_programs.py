"""Real compiled C programs (the M4 demo's well-behaved modules) against Wasmtime,
plus known answers from Python's zlib/hashlib."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from common.diff import compare  # noqa: E402

from wpu.convert import convert  # noqa: E402
from wpu.model import Context  # noqa: E402

PROGRAMS = ROOT / "tests" / "programs"


@pytest.fixture(scope="module", params=["O0", "O2"])
def build(request, tmp_path_factory):
    out = tmp_path_factory.mktemp(request.param)

    def compile_(name: str) -> bytes:
        dst = out / f"{name}.wasm"
        subprocess.run(["clang", "--target=wasm32", "-mcpu=mvp", f"-{request.param}", "-nostdlib",
                        "-Wl,--no-entry", "-Wl,--export-memory", "-o", str(dst),
                        str(PROGRAMS / f"{name}.c")], check=True)
        return dst.read_bytes()
    return compile_


def test_fib(build):
    wasm = build("fib")
    ref, got = compare(wasm, [("fib_rec", [n]) for n in (0, 1, 2, 10, 20)]
                       + [("fib_iter", [n]) for n in (0, 1, 50, 93, 100)])
    assert got.outcomes[4].values == (6765,)                       # fib(20)
    assert got.outcomes[8].values == (12200160415121876738,)       # fib(93)


def test_crc32(build):
    wasm = build("crc32")
    lens = (0, 1, 7, 64, 1000, 4096)
    calls = [("init", [])]
    for ln in lens:
        calls += [("fill", [0xC0FFEE + ln, ln]), ("crc32", [ln])]
    ref, got = compare(wasm, calls)
    # Known answer for the last buffer, computed independently by zlib.
    ctx = Context(convert(wasm))
    ctx.invoke("init", [])
    ctx.invoke("fill", [1234, 4096])
    buf_ptr = ctx.invoke("buf_ptr", [])[0]
    data = ctx.memory_read(buf_ptr, 4096)
    assert ctx.invoke("crc32", [4096]) == [zlib.crc32(data)]


def test_sort(build):
    wasm = build("sort")
    ref, got = compare(wasm, [("run", [s, n]) for s, n in ((1, 0), (1, 1), (7, 13), (42, 500), (9, 2048))])
    assert all(o.values[0] != 0 for o in got.outcomes[2:]), "array not sorted"


def test_sha256(build):
    wasm = build("sha256")
    calls = []
    for ln in (0, 3, 55, 56, 64, 1000):
        calls += [("fill", [ln]), ("sha256", [ln])]
    compare(wasm, calls)
    ctx = Context(convert(wasm))
    for ln in (0, 55, 56, 1000, 4096):
        ctx.invoke("fill", [ln])
        ctx.invoke("sha256", [ln])
        msg = bytes((i * 7 + 3) & 0xFF for i in range(ln))
        d = ctx.memory_read(ctx.invoke("digest_ptr", [])[0], 32)
        assert d == hashlib.sha256(msg).digest(), f"sha256 mismatch for length {ln}"
