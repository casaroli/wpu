"""Every v0 operator against Wasmtime, on edge-case and random operands."""

from __future__ import annotations

import itertools
import random
import sys
from pathlib import Path

import pytest
import wasmtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.diff import compare  # noqa: E402

EDGE32 = [0, 1, 2, 3, 7, 8, 31, 32, 33, 63, 64, 0x7F, 0x80, 0xFF, 0x7FFF, 0x8000, 0xFFFF,
          0x7FFF_FFFF, 0x8000_0000, 0x8000_0001, 0xFFFF_FFFE, 0xFFFF_FFFF, 0x1234_5678]
EDGE64 = EDGE32 + [0x1_0000_0000, 0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000,
                   0xFFFF_FFFF_FFFF_FFFF, 0xFFFF_FFFF_0000_0000, 0x0123_4567_89AB_CDEF]

BINOPS = ["add", "sub", "mul", "div_s", "div_u", "rem_s", "rem_u", "and", "or", "xor",
          "shl", "shr_s", "shr_u", "rotl", "rotr",
          "eq", "ne", "lt_s", "lt_u", "gt_s", "gt_u", "le_s", "le_u", "ge_s", "ge_u"]
UNOPS = ["clz", "ctz", "popcnt", "eqz"]
CONVS = [("i32.wrap_i64", "i64", "i32"), ("i64.extend_i32_s", "i32", "i64"),
         ("i64.extend_i32_u", "i32", "i64"), ("i32.extend8_s", "i32", "i32"),
         ("i32.extend16_s", "i32", "i32"), ("i64.extend8_s", "i64", "i64"),
         ("i64.extend16_s", "i64", "i64"), ("i64.extend32_s", "i64", "i64")]


def _module(funcs: list[str], extra: str = "") -> bytes:
    return wasmtime.wat2wasm("(module " + extra + "\n" + "\n".join(funcs) + ")")


@pytest.mark.parametrize("t", ["i32", "i64"])
def test_binary_ops(t):
    edge = EDGE32 if t == "i32" else EDGE64
    rng = random.Random(t)
    bits = 32 if t == "i32" else 64
    funcs = [f'(func (export "{op}") (param {t} {t}) (result {"i32" if op in BINOPS[15:] else t})'
             f" local.get 0 local.get 1 {t}.{op})" for op in BINOPS]
    pairs = list(itertools.product(edge, edge))
    pairs += [(rng.getrandbits(bits), rng.getrandbits(bits)) for _ in range(300)]
    calls = [(op, [a, b]) for op in BINOPS for a, b in pairs]
    compare(_module(funcs), calls)


@pytest.mark.parametrize("t", ["i32", "i64"])
def test_unary_ops(t):
    edge = EDGE32 if t == "i32" else EDGE64
    rng = random.Random(t)
    funcs = [f'(func (export "{op}") (param {t}) (result {"i32" if op == "eqz" else t})'
             f" local.get 0 {t}.{op})" for op in UNOPS]
    vals = edge + [rng.getrandbits(32 if t == "i32" else 64) for _ in range(200)]
    compare(_module(funcs), [(op, [v]) for op in UNOPS for v in vals])


def test_conversions():
    funcs = [f'(func (export "{op}") (param {src}) (result {dst}) local.get 0 {op})'
             for op, src, dst in CONVS]
    calls = [(op, [v]) for op, src, _ in CONVS for v in (EDGE32 if src == "i32" else EDGE64)]
    compare(_module(funcs), calls)


def test_const_and_select():
    funcs = [
        '(func (export "c32") (result i32) i32.const -123456789)',
        '(func (export "c64") (result i64) i64.const -1234567890123456789)',
        '(func (export "c64b") (result i64) i64.const 0x7fffffffffffffff)',
        '(func (export "sel") (param i32 i64 i64) (result i64)'
        ' local.get 1 local.get 2 local.get 0 select)',
        '(func (export "nop_drop") (param i32) (result i32) nop local.get 0 i32.const 5 drop)',
    ]
    calls = [("c32", []), ("c64", []), ("c64b", [])]
    calls += [("sel", [c, 11, 22]) for c in (0, 1, 2, 0xFFFF_FFFF)]
    calls += [("nop_drop", [9])]
    compare(_module(funcs), calls)


LOADS = ["i32.load", "i64.load", "i32.load8_s", "i32.load8_u", "i32.load16_s", "i32.load16_u",
         "i64.load8_s", "i64.load8_u", "i64.load16_s", "i64.load16_u", "i64.load32_s",
         "i64.load32_u"]
STORES = ["i32.store", "i64.store", "i32.store8", "i32.store16", "i64.store8", "i64.store16",
          "i64.store32"]


def test_loads_stores_and_bounds():
    """Every width, at addresses and offsets around the end of a 1-page memory."""
    funcs = []
    for op in LOADS:
        t = op[:3]
        for off in (0, 1, 65532, 65535, 65536, 0xFFFF_FFFF):
            funcs.append(f'(func (export "{op}@{off}") (param i32) (result {t})'
                         f" local.get 0 {op} offset={off})")
    for op in STORES:
        t = op[:3]
        for off in (0, 3, 65535):
            funcs.append(f'(func (export "{op}@{off}") (param i32 {t})'
                         f" local.get 0 local.get 1 {op} offset={off})")
    data = '(data (i32.const 0) "\\80\\81\\82\\83\\84\\85\\86\\87\\fe\\ff\\7f")' \
           '(data (i32.const 65528) "\\01\\02\\03\\04\\05\\06\\07\\f8")'
    wasm = _module(funcs, '(memory (export "mem") 1)' + data)
    addrs = [0, 1, 3, 4, 7, 8, 65527, 65528, 65529, 65531, 65532, 65533, 65535, 65536,
             0x7FFF_FFFF, 0xFFFF_FFF0, 0xFFFF_FFFF]
    calls = []
    for op in STORES:
        for off in (0, 3, 65535):
            for a in addrs:
                calls.append((f"{op}@{off}", [a, 0x1122_3344_5566_7788 & (0xFFFF_FFFF if op[:3] == "i32" else ~0)]))
    for op in LOADS:
        for off in (0, 1, 65532, 65535, 65536, 0xFFFF_FFFF):
            for a in addrs:
                calls.append((f"{op}@{off}", [a]))
    compare(wasm, calls)


def test_memory_size_and_grow():
    wat = '''(module (memory (export "mem") 1 5)
      (func (export "size") (result i32) memory.size)
      (func (export "grow") (param i32) (result i32) local.get 0 memory.grow)
      (func (export "poke") (param i32 i32) local.get 0 local.get 1 i32.store)
      (func (export "peek") (param i32) (result i32) local.get 0 i32.load))'''
    calls = [("size", []), ("peek", [70000]), ("grow", [1]), ("size", []), ("peek", [70000]),
             ("poke", [131068, 7]), ("peek", [131068]), ("grow", [10]), ("grow", [3]),
             ("size", []), ("grow", [0]), ("grow", [1]), ("peek", [327676]), ("grow", [0xFFFF_FFFF])]
    compare(wasmtime.wat2wasm(wat), calls)


def test_globals():
    wat = '''(module
      (global $a (export "a") (mut i32) (i32.const -5))
      (global $b (export "b") (mut i64) (i64.const 0x123456789))
      (global $c (export "c") i32 (i32.const 77))
      (func (export "bump") (param i32) (result i32)
        global.get $a local.get 0 i32.add global.set $a
        global.get $b i64.const 1 i64.shl global.set $b
        global.get $a global.get $c i32.add))'''
    compare(wasmtime.wat2wasm(wat), [("bump", [v]) for v in (1, 2, 0xFFFF_FFFF, 100)])


def test_isa_doc_tables_are_current():
    """docs/isa.md's opcode and trap tables are generated from isa.py."""
    import subprocess
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run([sys.executable, str(root / "tools" / "gen_isa_tables.py"), "--check"])
    assert r.returncode == 0, "run tools/gen_isa_tables.py"


def test_isa_sv_package_is_current():
    """rtl/core/wpu_isa_pkg.sv is generated from isa.py."""
    import subprocess
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run([sys.executable, str(root / "tools" / "gen_isa_sv.py"), "--check"])
    assert r.returncode == 0, "run tools/gen_isa_sv.py"


def test_mgr_regs_are_current():
    """sw/wpu-mgr/src/regs.rs (the native manager's map) is generated from device.py."""
    import subprocess
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run([sys.executable, str(root / "tools" / "gen_mgr_regs.py"), "--check"])
    assert r.returncode == 0, "run tools/gen_mgr_regs.py"
