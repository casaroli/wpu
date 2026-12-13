"""Table 0 and function references (D-068): ref.null/is_null/func, table.get/set/
size/grow/fill, passive element segments with table.init/elem.drop, table.copy, and
funcref locals and globals. The model must give Wasmtime's results and traps, before
and after the image goes through its binary form."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import wasmtime

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sw"))

from wpu.convert import InvalidModule, convert  # noqa: E402
from wpu.image import Image  # noqa: E402
from wpu.model import Context, TrapError  # noqa: E402

WAT = r'''(module
  (type $ii (func (param i32) (result i32)))
  (table $t 4 8 funcref)
  (func $dbl (type $ii) (i32.mul (local.get 0) (i32.const 2)))
  (func $inc (type $ii) (i32.add (local.get 0) (i32.const 1)))
  (elem $e funcref (ref.func $dbl) (ref.null func) (ref.func $inc))
  (elem declare func $inc)
  (global $g (mut funcref) (ref.func $dbl))
  (func (export "size") (result i32) (table.size $t))
  (func (export "grow") (param i32) (result i32) (table.grow $t (ref.func $inc) (local.get 0)))
  (func (export "init") (param i32 i32 i32)
    (table.init $t $e (local.get 0) (local.get 1) (local.get 2)))
  (func (export "drop") (elem.drop $e))
  (func (export "copy") (param i32 i32 i32) (table.copy (local.get 0) (local.get 1) (local.get 2)))
  (func (export "fill") (param i32 i32) (table.fill $t (local.get 0) (global.get $g) (local.get 1)))
  (func (export "setnull") (param i32) (table.set $t (local.get 0) (ref.null func)))
  (func (export "isnull") (param i32) (result i32) (ref.is_null (table.get $t (local.get 0))))
  (func (export "call") (param i32 i32) (result i32)
    (call_indirect $t (type $ii) (local.get 1) (local.get 0)))
  (func (export "loc") (result i32) (local $r funcref) (ref.is_null (local.get $r)))
  (func (export "setg") (global.set $g (table.get $t (i32.const 0)))))'''

CALLS = [("size",), ("isnull", 0), ("init", 0, 0, 3), ("isnull", 0), ("isnull", 1),
         ("call", 0, 5), ("call", 2, 5), ("call", 1, 5), ("copy", 1, 0, 2), ("call", 1, 5),
         ("call", 2, 5), ("grow", 3), ("size",), ("call", 6, 5), ("grow", 2), ("size",),
         ("fill", 5, 2), ("call", 5, 7), ("call", 6, 7), ("setnull", 6), ("call", 6, 7),
         ("fill", 6, 3), ("isnull", 4), ("init", 0, 4, 0), ("init", 0, 3, 1), ("drop",),
         ("init", 0, 0, 0), ("init", 0, 0, 1), ("loc",), ("setg",), ("fill", 3, 1),
         ("call", 3, 9), ("isnull", 8), ("copy", 5, 6, 2)]


def _wasmtime(wasm: bytes):
    store = wasmtime.Store()
    ex = wasmtime.Instance(store, wasmtime.Module(store.engine, wasm), []).exports(store)
    out = []
    for fn, *a in CALLS:
        try:
            r = ex[fn](store, *a)
            out.append([] if r is None else [r & 0xFFFF_FFFF])
        except wasmtime.Trap:
            out.append("trap")
    return out


@pytest.mark.parametrize("roundtrip", [False, True])
def test_tables_match_wasmtime(roundtrip):
    wasm = wasmtime.wat2wasm(WAT)
    img = convert(wasm)
    if roundtrip:
        img = Image.from_bytes(img.to_bytes())
    ctx = Context(img)
    got = []
    for fn, *a in CALLS:
        try:
            got.append(ctx.invoke(fn, list(a)))
        except TrapError:
            got.append("trap")
    assert got == _wasmtime(wasm)


def test_ref_func_must_be_declared():
    with pytest.raises(InvalidModule, match="undeclared function reference"):
        convert(wasmtime.wat2wasm('(module (func $f) (func (drop (ref.func $f))))'))


def test_untyped_select_of_references_is_invalid():
    wasm = wasmtime.wat2wasm(       # parses without validating: untyped 0x1B select
        '(module (func (drop (select (ref.null func) (ref.null func) (i32.const 0)))))')
    with pytest.raises(InvalidModule, match="select"):
        convert(wasm)
