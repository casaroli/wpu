"""Tail calls (D-068): return_call and return_call_indirect reuse the frame
(RETURN_CALL / RETURN_CALL_INDIRECT), so recursion deeper than the call-depth limit
works; more than 15 arguments and imports fall back to a call and a return. The
model must give Wasmtime's results and traps."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import wasmtime

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sw"))

from wpu import isa  # noqa: E402
from wpu.convert import InvalidModule, convert  # noqa: E402
from wpu.model import Context, TrapError  # noqa: E402

P16 = " ".join(["i32"] * 16)
WAT = r'''(module
  (type $t (func (param i64 i64) (result i64)))
  (type $v (func (result i32)))
  (table 4 funcref)
  (elem (i32.const 0) $even $odd $zero)
  (func $count (param $n i64) (param $acc i64) (result i64)
    (if (result i64) (i64.eqz (local.get $n)) (then (local.get $acc))
      (else (return_call $count (i64.sub (local.get $n) (i64.const 1))
                                (i64.add (local.get $acc) (i64.const 3))))))
  (func $even (type $t)
    (if (result i64) (i64.eqz (local.get 0)) (then (i64.add (local.get 1) (i64.const 1000)))
      (else (return_call_indirect (type $t) (i64.sub (local.get 0) (i64.const 1))
                                  (i64.add (local.get 1) (i64.const 1)) (i32.const 1)))))
  (func $odd (type $t)
    (if (result i64) (i64.eqz (local.get 0)) (then (local.get 1))
      (else (return_call_indirect (type $t) (i64.sub (local.get 0) (i64.const 1))
                                  (local.get 1) (i32.const 0)))))
  (func $zero (type $v) (local i64 i64 i64) (i32.const 77))
  ;; operands under the arguments, inside blocks: all dropped by the tail call
  (func $deep (param $n i32) (result i32)
    (i32.const 11) (i32.const 12)
    (block (result i32)
      (block (result i32)
        (if (result i32) (i32.eqz (local.get $n))
          (then (return (i32.const 5)))
          (else (return_call $deep (i32.sub (local.get $n) (i32.const 1)))))))
    (drop) (drop) (drop) (i32.const 0))
  (func $sum16 (param ''' + P16 + ''') (result i32)
    (i32.add (local.get 0) (local.get 15)))
  (func (export "count") (param i64) (result i64) (return_call $count (local.get 0) (i64.const 0)))
  (func (export "even") (param i64) (result i64) (call $even (local.get 0) (i64.const 0)))
  (func (export "zero") (result i32) (local f64) (return_call_indirect (type $v) (i32.const 2)))
  (func (export "deep") (param i32) (result i32) (return_call $deep (local.get 0)))
  (func (export "sum16") (param i32) (result i32)
    (return_call $sum16 (local.get 0) (i32.const 1) (i32.const 2) (i32.const 3) (i32.const 4)
      (i32.const 5) (i32.const 6) (i32.const 7) (i32.const 8) (i32.const 9) (i32.const 10)
      (i32.const 11) (i32.const 12) (i32.const 13) (i32.const 14) (i32.const 15)))
  (func (export "oob") (result i32) (return_call_indirect (type $v) (i32.const 9)))
  (func (export "null") (result i32) (return_call_indirect (type $v) (i32.const 3)))
  (func (export "type") (result i32) (return_call_indirect (type $v) (i32.const 0))))'''

CALLS = [("count", 5000), ("count", 0), ("even", 1001), ("even", 400), ("zero",),
         ("deep", 3000), ("sum16", 40), ("oob",), ("null",), ("type",)]


def _wasmtime(wasm: bytes):
    store = wasmtime.Store()
    ex = wasmtime.Instance(store, wasmtime.Module(store.engine, wasm), []).exports(store)
    out = []
    for fn, *a in CALLS:
        try:
            out.append([ex[fn](store, *a) & 0xFFFF_FFFF_FFFF_FFFF])
        except wasmtime.Trap:
            out.append("trap")
    return out


def test_tail_calls_match_wasmtime():
    wasm = wasmtime.wat2wasm(WAT)
    ctx = Context(convert(wasm), call_depth=64)       # far below the recursion depth
    got = []
    for fn, *a in CALLS:
        try:
            got.append([v & 0xFFFF_FFFF_FFFF_FFFF for v in ctx.invoke(fn, list(a))])
        except TrapError:
            got.append("trap")
    assert got == _wasmtime(wasm)


def test_tail_call_instructions_are_used():
    text = isa.disasm(convert(wasmtime.wat2wasm(WAT)).code)
    assert "RETURN_CALL " in text and "RETURN_CALL_INDIRECT" in text


def test_tail_call_to_an_import_is_a_call_and_a_return():
    wasm = wasmtime.wat2wasm('(module (import "h" "f" (func $f (param i32) (result i32)))'
                             ' (func (export "g") (param i32) (result i32)'
                             '   (return_call $f (local.get 0))))')
    img = convert(wasm)
    assert "RETURN_CALL" not in isa.disasm(img.code)
    ctx = Context(img, imports={0: lambda a: [a[0] * 3]})
    assert ctx.invoke("g", [7]) == [21]


def test_tail_call_results_must_match():
    wasm = wasmtime.wat2wasm('(module (func $f (result i64) (i64.const 1))'
                             ' (func (result i32) (return_call $f)))')
    with pytest.raises(InvalidModule, match="tail call"):
        convert(wasm)


def test_deep_tail_recursion_needs_no_call_depth():
    ctx = Context(convert(wasmtime.wat2wasm(WAT)), call_depth=8)
    assert ctx.invoke("count", [100_000]) == [300_000]
    assert ctx.invoke("deep", [20_000]) == [5]
