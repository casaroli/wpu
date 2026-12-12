"""wpu.flt (host float emulation) against the official spec tests' float files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wpu import flt

ROOT = Path(__file__).resolve().parents[2]
JSON = ROOT / "build/spec/json"

ARITH = {"add": 0x92, "sub": 0x93, "mul": 0x94, "div": 0x95, "sqrt": 0x91, "min": 0x96,
         "max": 0x97, "ceil": 0x8D, "floor": 0x8E, "trunc": 0x8F, "nearest": 0x90,
         "abs": 0x8B, "neg": 0x8C, "copysign": 0x98,
         "eq": 0x5B, "ne": 0x5C, "lt": 0x5D, "gt": 0x5E, "le": 0x5F, "ge": 0x60}
CONV = {"i32.trunc_f32_s": 0xA8, "i32.trunc_f32_u": 0xA9, "i32.trunc_f64_s": 0xAA,
        "i32.trunc_f64_u": 0xAB, "i64.trunc_f32_s": 0xAE, "i64.trunc_f32_u": 0xAF,
        "i64.trunc_f64_s": 0xB0, "i64.trunc_f64_u": 0xB1,
        "f32.convert_i32_s": 0xB2, "f32.convert_i32_u": 0xB3, "f32.convert_i64_s": 0xB4,
        "f32.convert_i64_u": 0xB5, "f32.demote_f64": 0xB6, "f64.convert_i32_s": 0xB7,
        "f64.convert_i32_u": 0xB8, "f64.convert_i64_s": 0xB9, "f64.convert_i64_u": 0xBA,
        "f64.promote_f32": 0xBB,
        "i32.trunc_sat_f32_s": 0x100, "i32.trunc_sat_f32_u": 0x101,
        "i32.trunc_sat_f64_s": 0x102, "i32.trunc_sat_f64_u": 0x103,
        "i64.trunc_sat_f32_s": 0x104, "i64.trunc_sat_f32_u": 0x105,
        "i64.trunc_sat_f64_s": 0x106, "i64.trunc_sat_f64_u": 0x107}
WIDTH = {"i32": 32, "i64": 64, "f32": 32, "f64": 64}


def _val(v):
    return int(v["value"]) & ((1 << WIDTH[v["type"]]) - 1)


def _is_nan(bits, t):
    return (bits >> 23 & 0xFF) == 0xFF and bits & 0x7F_FFFF if t == "f32" else \
        (bits >> 52 & 0x7FF) == 0x7FF and bits & 0xF_FFFF_FFFF_FFFF


def _op(stem, field):
    if stem in ("conversions",):
        return CONV.get(field)
    if field not in ARITH:
        return None
    op = ARITH[field]
    if stem.startswith("f64"):
        op += 0x0E if op >= 0x8B else 0x06
    return op


@pytest.mark.parametrize("stem", ["f32", "f64", "f32_cmp", "f64_cmp", "f32_bitwise",
                                  "f64_bitwise", "conversions"])
def test_spec_floats(stem):
    path = JSON / stem / f"{stem}.json"
    if not path.exists():
        pytest.skip("run the spec tests once to generate build/spec/json")
    n = 0
    bad = []
    for c in json.loads(path.read_text())["commands"]:
        if c["type"] not in ("assert_return", "assert_trap") or c["action"]["type"] != "invoke":
            continue
        op = _op(stem, c["action"]["field"])
        if op is None:
            continue
        args = [_val(a) for a in c["action"]["args"]]
        try:
            got = flt.execute(op, args)
        except flt.FloatTrap as e:
            got = e
        if c["type"] == "assert_trap":
            ok = isinstance(got, flt.FloatTrap)
        else:
            (e,) = c["expected"]
            if isinstance(got, flt.FloatTrap):
                ok = False
            elif str(e.get("value", "")).startswith("nan:"):
                ok = _is_nan(got, e["type"])
            else:
                ok = got == _val(e)
        n += 1
        if not ok:
            bad.append((c["line"], c["action"]["field"], args, got, c.get("expected")))
    assert n > 50, n
    assert not bad, f"{len(bad)}/{n} wrong, first: {bad[:5]}"
