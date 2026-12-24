"""Software floats for a core without the float unit (D-108): the routines of
sw/softfloat as the converter adds them, against wpu.flt, for every float operation.
sw/softfloat/check.c compares the same source with a CPU's own floats, on many more
values; tests/sw/test_spec.py runs the spec's float files on them."""

import random
import struct

import pytest

from wpu import flt, isa
from wpu.convert import _FT, F32, F64, FLOATS, I32, I64, convert
from wpu.image import FLAG_FLOAT_UNIT, Image
from wpu.isa import Trap
from wpu.model import Context, TrapError

SEC = {I32: 0x7F, I64: 0x7E, F32: 0x7D, F64: 0x7C}
TRAPS = {"nan": Trap.BAD_CONVERSION, "overflow": Trap.INT_OVERFLOW}


def leb(n):
    out = b""
    while True:
        n, b = n >> 7, n & 0x7F
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def vec(xs):
    return leb(len(xs)) + b"".join(xs)


def module(ops):
    """A module that exports each operation as a function, named by its opcode and place."""
    types = [b"\x60" + vec([bytes([SEC[p]]) for p in _FT[op][0]]) + vec([bytes([SEC[_FT[op][1]]])]) for op in ops]
    code = []
    for op in ops:
        b = b"\0" + b"".join(b"\x20" + leb(k) for k in range(len(_FT[op][0])))
        b += (bytes([op]) if op < 0x100 else b"\xFC" + leb(op - 0x100)) + b"\x0B"
        code.append(leb(len(b)) + b)
    exports = [vec([bytes([c]) for c in f"{op:x}.{i}".encode()]) + b"\0" + leb(i) for i, op in enumerate(ops)]
    secs = ((1, vec(types)), (3, vec([leb(i) for i in range(len(ops))])), (7, vec(exports)), (10, vec(code)))
    return b"\0asm\x01\0\0\0" + b"".join(bytes([i]) + leb(len(b)) + b for i, b in secs)


def edges(t):
    """Values where something changes, of either sign, and by them."""
    if t in (F32, F64):
        p, emax, bits = (23, 255, 32) if t == F32 else (52, 2047, 64)
        bias = emax >> 1
        es = (0, 1, bias - 1, bias, bias + 1, bias + 31, bias + 32, bias + 63, bias + 64, bias + p, emax - 1, emax)
        xs = {(e << p) + d for e in es for d in (-1, 0, 1, 1 << p - 1)} | {0, 1, (emax << p) + 5}
        if t == F64:                                # what rounds to f32's largest, least and to no f32
            xs |= {struct.unpack("<Q", struct.pack("<d", x))[0] + d for d in (-1, 0, 1)
                   for x in (3.4028234663852886e38, 3.4028235677973366e38, 1.1754943508222875e-38, 1.401298464324817e-45,
                             7.006492321624085e-46, 2147483648.0, 4294967296.0, 2147483649.0)}
        xs = {x for x in xs if 0 <= x < 1 << bits - 1}
        return sorted(xs | {x | 1 << bits - 1 for x in xs})
    n = 32 if t == I32 else 64
    return sorted({(s * ((1 << k) + d)) & (1 << n) - 1 for k in (0, 1, 23, 24, 25, 31, 32, 52, 53, 54, 62, 63)
                   for d in (-1, 0, 1) for s in (1, -1)})


def cases(op, n=120):
    rng = random.Random(op)
    ps = _FT[op][0]
    es = [edges(p) for p in ps]
    if len(ps) == 1:
        out = [(x,) for x in es[0]]
    else:
        out = [(rng.choice(es[0]), rng.choice(es[1])) for _ in range(3 * n)]
    for _ in range(n):
        a = [rng.getrandbits(32 if p in (I32, F32) else 64) for p in ps]
        if len(a) == 2 and rng.random() < .7:       # near each other: sums cancel, quotients near 1
            p = 23 if ps[0] == F32 else 52
            a[1] = (a[0] ^ rng.getrandbits(rng.randrange(1, p)) ^ rng.getrandbits(1) << p) & (1 << (32 if p == 23 else 64)) - 1
        out.append(tuple(a))
    return out


def test_every_operation():
    ops = sorted(_FT)
    img = Image.from_bytes(convert(module(ops), floats="soft").to_bytes())
    ctx = Context(img)
    for i, op in enumerate(ops):
        for a in cases(op):
            try:
                want = [flt.execute(op, list(a))]
            except flt.FloatTrap as e:
                want = TRAPS[e.kind]
            try:
                got = ctx.invoke(f"{op:x}.{i}", list(a))
            except TrapError as e:
                got = e.code
                ctx = Context(img)
            assert got == want, (f"{op:#x}", [hex(x) for x in a], want, got)


def instructions(img):
    pc, out = 0, []
    while pc < len(img.code):
        i = isa.decode(img.code, pc)
        out.append(i.info)
        pc += i.length
    return out


@pytest.mark.parametrize("floats", FLOATS)
def test_what_is_in_the_image(floats):
    """The unit's instructions and the flag that asks for it, or neither; a routine once,
    and only the ones the program uses."""
    add, eq = 0xA0, 0x61
    img = convert(module([add, add, eq]), floats=floats)
    unit = [i for i in instructions(img) if i.cls in (isa.Cls.FLT, isa.Cls.FCV)]
    assert len(unit) == (3 if floats == "unit" else 0)
    assert bool(img.flags & FLAG_FLOAT_UNIT) == (floats == "unit")
    assert len(img.funcs) == (5 if floats == "soft" else 3)
    if floats == "soft":
        assert max(img.pcmap) < min(f.entry_pc for f in img.funcs[3:])
    plain = convert(module([]), floats=floats)
    assert not plain.flags & FLAG_FLOAT_UNIT and not plain.funcs
