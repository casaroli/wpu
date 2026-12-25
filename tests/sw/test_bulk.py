"""memory.copy and memory.fill, one instruction each that moves a line at a time
(VERSION 15, D-106): the model against Wasmtime and against Python's own slices.

CASES (also run on the core, tests/rtl/test_core.py) cover every alignment of the
destination and the source in a word, lengths around a word, a line and two, and
copies that overlap both ways by less than a word, a line and more."""

from __future__ import annotations

import random

import pytest
import wasmtime

from wpu.convert import convert
from wpu.isa import Trap
from wpu.model import Context, Preempted, TrapError

WAT = """
  (module (memory (export "m") 1)
    (func (export "init") (local $i i32)
      (loop $l
        (i32.store (local.get $i)
          (i32.mul (i32.add (local.get $i) (i32.const 0x1234567)) (i32.const 0x9E3779B1)))
        (br_if $l (i32.lt_u (local.tee $i (i32.add (local.get $i) (i32.const 4)))
                            (i32.const 1024)))))
    (func (export "copy") (param i32 i32 i32)
      (memory.copy (local.get 0) (local.get 1) (local.get 2)))
    (func (export "fill") (param i32 i32 i32)
      (memory.fill (local.get 0) (local.get 1) (local.get 2)))
    (func (export "sum") (result i64) (local $i i32) (local $h i64)
      (loop $l
        (local.set $h (i64.add (i64.mul (local.get $h) (i64.const 0x100000001B3))
                               (i64.load (local.get $i))))
        (br_if $l (i32.lt_u (local.tee $i (i32.add (local.get $i) (i32.const 8)))
                            (i32.const 1024))))
      (local.get $h)))
"""


def cases(n_random: int, seed: int = 1) -> list[tuple[str, int, int, int]]:
    rng = random.Random(seed)
    out = []
    for d in range(4):                                     # alignments, short lengths
        for s in range(4):
            out.append(("copy", 64 + d, 256 + s, rng.choice((1, 2, 3, 4, 5, 7, 8))))
            out.append(("copy", 60 + d, 256 + s, rng.choice((9, 63, 64, 65, 67, 130))))
    for dist in (1, 2, 3, 4, 5, 31, 63, 64, 65, 100):      # overlaps, both ways
        out += [("copy", 200 + dist, 200, 150), ("copy", 200, 200 + dist, 150)]
    out += [("fill", 60 + d, 0x1A5 + d, n) for d in range(4) for n in (1, 4, 6, 70, 200)]
    out += [("copy", 65535, 0, 1), ("copy", 0, 65472, 64), ("copy", 65536, 65536, 0),
            ("copy", 65500, 0, 37), ("copy", 0, 65500, 37), ("copy", 65537, 0, 0),
            ("copy", 0, 65537, 0), ("copy", 0xFFFFFFFF, 0, 2), ("copy", 0, 0, 0xFFFFFFFF),
            ("fill", 65536, 1, 0), ("fill", 65537, 1, 0), ("fill", 65500, 1, 37),
            ("fill", 4, 1, 0xFFFFFFFC), ("fill", 65473, 7, 63)]
    for _ in range(n_random):
        a, b = rng.randrange(0, 700), rng.randrange(0, 700)
        if rng.random() < 0.5:
            b = max(0, a + rng.randrange(-70, 71))
        n = rng.choice((rng.randrange(0, 20), rng.randrange(0, 140), rng.randrange(0, 320)))
        out.append(("copy", a, b, n) if rng.random() < 0.8 else ("fill", a, b, n))
    return out


def test_against_wasmtime():
    wasm = wasmtime.wat2wasm(WAT)
    store = wasmtime.Store()
    ex = wasmtime.Instance(store, wasmtime.Module(store.engine, wasm), []).exports(store)
    ctx = Context(convert(wasm))
    ex["init"](store)
    ctx.invoke("init", [])
    for c in cases(1500):
        fn, *args = c
        try:
            ex[fn](store, *(a - (1 << 32) if a >> 31 else a for a in args))
            want = "ok"
        except (wasmtime.Trap, wasmtime.WasmtimeError):
            want = "trap"
        try:
            ctx.invoke(fn, args)
            got = "ok"
        except TrapError as e:
            assert e.code == Trap.OOB_MEMORY
            got = "trap"
        assert got == want, c
        assert bytes(ctx.mem) == bytes(ex["m"].read(store, 0, 65536)), c


@pytest.mark.parametrize("fn,d,s,n,pieces", [
    ("copy", 0, 512, 64, 1), ("copy", 0, 512, 65, 2), ("copy", 63, 512, 2, 2),
    ("copy", 512, 0, 256, 4), ("copy", 513, 0, 256, 5), ("copy", 5, 9, 0, 1),
    ("fill", 10, 1, 1000, 16)])
def test_pieces(fn, d, s, n, pieces):
    """A piece is one instruction, ends at a line of the destination, and the context
    can stop between two."""
    ctx = Context(convert(wasmtime.wat2wasm(WAT)))
    ctx.invoke("init", [])
    want = bytearray(ctx.mem)
    want[d:d + n] = want[s:s + n] if fn == "copy" else bytes([s]) * n
    r0 = ctx.retired
    ctx.fuel, ctx.fuel_yield = 1, True
    stops, done = 0, False
    try:
        ctx.invoke(fn, [d, s, n])
        done = True
    except Preempted:
        pass
    while not done:
        stops += 1
        ctx.fuel = 1
        try:
            ctx.resume()
            done = True
        except Preempted:
            pass
    assert ctx.mem == want
    assert ctx.retired - r0 == 3 + pieces + 1              # the operands, the pieces, return
    assert stops == ctx.retired - r0 - 1
