"""Wasm floating point on bit patterns (R1: floats emulated by the host, D-057).

One implementation for the reference model and for the manager, which computes the
FLOAT instructions the core hands to the host. Values are unsigned bit patterns
(f32 in 32 bits, f64 in 64), as they sit in the operand stack. Pure Python, no
numpy (the board's manager uses the same code).

Rounding: f32 add/sub/mul/div/sqrt are computed in f64 and rounded once to f32;
double rounding is exact for these operations because 53 >= 2*24 + 2. Integer to
f32 conversions round directly (round half to even). NaN results are the canonical
NaN (positive, quiet bit only), which the spec allows for every arithmetic result;
abs, neg and copysign work on the bits and keep any NaN payload.
"""

from __future__ import annotations

import math
import struct

M32, M64 = (1 << 32) - 1, (1 << 64) - 1
CNAN32, CNAN64 = 0x7FC0_0000, 0x7FF8_0000_0000_0000


class FloatTrap(Exception):
    """A float-to-int conversion that traps: kind is 'nan' or 'overflow'."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


# ---------------------------------------------------------------- bits <-> float
def f32(b: int) -> float:
    return struct.unpack("<f", struct.pack("<I", b & M32))[0]


def f64(b: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", b & M64))[0]


def b32(x: float) -> int:
    """Round x (an f64) to f32 (round to nearest even) and return its bits."""
    if math.isnan(x):
        return CNAN32
    try:
        return struct.unpack("<I", struct.pack("<f", x))[0]
    except OverflowError:                       # rounds past the largest finite f32
        return 0xFF80_0000 if x < 0 else 0x7F80_0000


def b64(x: float) -> int:
    if math.isnan(x):
        return CNAN64
    return struct.unpack("<Q", struct.pack("<d", x))[0]


# ---------------------------------------------------------------- helpers
def _div(a: float, b: float) -> float:
    if b == 0.0:
        if a == 0.0 or math.isnan(a):
            return math.nan
        return math.copysign(math.inf, a) * math.copysign(1.0, b)
    return a / b


def _sqrt(a: float) -> float:
    if math.isnan(a) or a < 0:
        return math.nan
    return math.sqrt(a)


def _min(a: float, b: float) -> float:
    if math.isnan(a) or math.isnan(b):
        return math.nan
    if a == b == 0.0:                           # -0 < +0
        return a if math.copysign(1.0, a) < 0 else b
    return a if a < b else b


def _max(a: float, b: float) -> float:
    if math.isnan(a) or math.isnan(b):
        return math.nan
    if a == b == 0.0:
        return a if math.copysign(1.0, a) > 0 else b
    return a if a > b else b


def _round_op(x: float, f) -> float:
    """ceil/floor/trunc/nearest, keeping the sign of zero; NaN and inf pass."""
    if math.isnan(x) or math.isinf(x) or x == 0.0:
        return x
    if abs(x) >= 2.0 ** 52:                     # already an integer
        return x
    r = float(f(x))
    return math.copysign(0.0, x) if r == 0.0 else r


def _nearest(x: float) -> float:
    return _round_op(x, round)                  # Python rounds half to even


def _int_to_f32(n: int) -> int:
    """Signed or unsigned integer to f32 bits, rounded once (half to even)."""
    if n == 0:
        return 0
    neg, m = n < 0, abs(n)
    bl = m.bit_length()
    if bl > 24:
        sh = bl - 24
        q, r, half = m >> sh, m & ((1 << sh) - 1), 1 << (sh - 1)
        if r > half or (r == half and q & 1):
            q += 1
        m = q << sh
    return b32(-float(m) if neg else float(m))      # exact in f64, then exact in f32


def _trunc(x: float, lo: int, hi: int, sat: bool) -> int:
    """x truncated to an integer in [lo, hi]; traps (or saturates)."""
    if math.isnan(x):
        if sat:
            return 0
        raise FloatTrap("nan")
    if math.isinf(x):
        if sat:
            return lo if x < 0 else hi
        raise FloatTrap("overflow")
    t = math.trunc(x)
    if t < lo or t > hi:
        if sat:
            return lo if t < lo else hi
        raise FloatTrap("overflow")
    return t


def _s32(v: int) -> int:
    v &= M32
    return v - (1 << 32) if v >> 31 else v


def _s64(v: int) -> int:
    v &= M64
    return v - (1 << 64) if v >> 63 else v


# ---------------------------------------------------------------- the operations
# key: Wasm opcode (one byte), or 0x100 + sub-opcode for the 0xFC prefix.
# value: (number of operands, result is 64-bit, function on bit patterns)
def _un32(f):
    return 1, False, lambda a: b32(f(f32(a)))


def _bin32(f):
    return 2, False, lambda a, b: b32(f(f32(a), f32(b)))


def _un64(f):
    return 1, True, lambda a: b64(f(f64(a)))


def _bin64(f):
    return 2, True, lambda a, b: b64(f(f64(a), f64(b)))


def _cmp(f, wide):
    g = f64 if wide else f32
    return 2, False, lambda a, b: int(f(g(a), g(b)))


OPS: dict[int, tuple] = {
    # comparisons (NaN: false, except ne)
    0x5B: _cmp(lambda a, b: a == b, False), 0x5C: _cmp(lambda a, b: a != b, False),
    0x5D: _cmp(lambda a, b: a < b, False), 0x5E: _cmp(lambda a, b: a > b, False),
    0x5F: _cmp(lambda a, b: a <= b, False), 0x60: _cmp(lambda a, b: a >= b, False),
    0x61: _cmp(lambda a, b: a == b, True), 0x62: _cmp(lambda a, b: a != b, True),
    0x63: _cmp(lambda a, b: a < b, True), 0x64: _cmp(lambda a, b: a > b, True),
    0x65: _cmp(lambda a, b: a <= b, True), 0x66: _cmp(lambda a, b: a >= b, True),
    # f32 arithmetic
    0x8B: (1, False, lambda a: a & 0x7FFF_FFFF),
    0x8C: (1, False, lambda a: (a ^ 0x8000_0000) & M32),
    0x8D: _un32(lambda x: _round_op(x, math.ceil)),
    0x8E: _un32(lambda x: _round_op(x, math.floor)),
    0x8F: _un32(lambda x: _round_op(x, math.trunc)),
    0x90: _un32(_nearest),
    0x91: _un32(_sqrt),
    0x92: _bin32(lambda a, b: a + b), 0x93: _bin32(lambda a, b: a - b),
    0x94: _bin32(lambda a, b: a * b), 0x95: _bin32(_div),
    0x96: _bin32(_min), 0x97: _bin32(_max),
    0x98: (2, False, lambda a, b: (a & 0x7FFF_FFFF) | (b & 0x8000_0000)),
    # f64 arithmetic
    0x99: (1, True, lambda a: a & 0x7FFF_FFFF_FFFF_FFFF),
    0x9A: (1, True, lambda a: a ^ 0x8000_0000_0000_0000),
    0x9B: _un64(lambda x: _round_op(x, math.ceil)),
    0x9C: _un64(lambda x: _round_op(x, math.floor)),
    0x9D: _un64(lambda x: _round_op(x, math.trunc)),
    0x9E: _un64(_nearest),
    0x9F: _un64(_sqrt),
    0xA0: _bin64(lambda a, b: a + b), 0xA1: _bin64(lambda a, b: a - b),
    0xA2: _bin64(lambda a, b: a * b), 0xA3: _bin64(_div),
    0xA4: _bin64(_min), 0xA5: _bin64(_max),
    0xA6: (2, True, lambda a, b: (a & 0x7FFF_FFFF_FFFF_FFFF) | (b & 0x8000_0000_0000_0000)),
    # float -> int (trapping)
    0xA8: (1, False, lambda a: _trunc(f32(a), -2**31, 2**31 - 1, False) & M32),
    0xA9: (1, False, lambda a: _trunc(f32(a), 0, 2**32 - 1, False)),
    0xAA: (1, False, lambda a: _trunc(f64(a), -2**31, 2**31 - 1, False) & M32),
    0xAB: (1, False, lambda a: _trunc(f64(a), 0, 2**32 - 1, False)),
    0xAE: (1, True, lambda a: _trunc(f32(a), -2**63, 2**63 - 1, False) & M64),
    0xAF: (1, True, lambda a: _trunc(f32(a), 0, 2**64 - 1, False)),
    0xB0: (1, True, lambda a: _trunc(f64(a), -2**63, 2**63 - 1, False) & M64),
    0xB1: (1, True, lambda a: _trunc(f64(a), 0, 2**64 - 1, False)),
    # int -> float, f32 <-> f64
    0xB2: (1, False, lambda a: _int_to_f32(_s32(a))),
    0xB3: (1, False, lambda a: _int_to_f32(a & M32)),
    0xB4: (1, False, lambda a: _int_to_f32(_s64(a))),
    0xB5: (1, False, lambda a: _int_to_f32(a & M64)),
    0xB6: (1, False, lambda a: b32(f64(a))),
    0xB7: (1, True, lambda a: b64(float(_s32(a)))),
    0xB8: (1, True, lambda a: b64(float(a & M32))),
    0xB9: (1, True, lambda a: b64(float(_s64(a)))),     # float(int) rounds correctly
    0xBA: (1, True, lambda a: b64(float(a & M64))),
    0xBB: (1, True, lambda a: b64(f32(a))),
    # saturating float -> int (0xFC 0..7)
    0x100: (1, False, lambda a: _trunc(f32(a), -2**31, 2**31 - 1, True) & M32),
    0x101: (1, False, lambda a: _trunc(f32(a), 0, 2**32 - 1, True)),
    0x102: (1, False, lambda a: _trunc(f64(a), -2**31, 2**31 - 1, True) & M32),
    0x103: (1, False, lambda a: _trunc(f64(a), 0, 2**32 - 1, True)),
    0x104: (1, True, lambda a: _trunc(f32(a), -2**63, 2**63 - 1, True) & M64),
    0x105: (1, True, lambda a: _trunc(f32(a), 0, 2**64 - 1, True)),
    0x106: (1, True, lambda a: _trunc(f64(a), -2**63, 2**63 - 1, True) & M64),
    0x107: (1, True, lambda a: _trunc(f64(a), 0, 2**64 - 1, True)),
}


def execute(op: int, args: list[int]) -> int:
    """Run float operation `op` on operand bit patterns (first operand first).
    Returns the result's bits; raises FloatTrap for a trapping conversion."""
    n, _, f = OPS[op]
    assert len(args) == n, (op, args)
    return f(*args)


def host(args: list[int]) -> list[int]:
    """The internal float import: arguments are the operands, then the operation."""
    return [execute(args[-1], args[:-1])]
