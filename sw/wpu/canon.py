"""The canonical ABI (R3 step B): values of component types in a program's memory and
on its stack, lifted from one program and lowered into another.

A type is a string for a primitive ("u8", "string", ...), or a tuple: ("list", t),
("record" | "variant", ((name, t), ...)), ("tuple", (t, ...)), ("flags" | "enum",
(name, ...)), ("option", t), ("result", ok, err), ("own" | "borrow", resource); a
variant case, ok and err may be None (no payload). ("stream" | "future", t) is the
readable end of one, whose elements are of type t (None: no data). `Func`: parameters
and one result.

A lifted value is an int (integers, bool, char, flags, enum, handles, and a float's
bits), bytes (string, and a list of u8), a list (list, record, tuple), or (case,
payload) (variant, option, result). Core values are raw bits, as in the managers.

`Side` is what a program gives the ABI: its memory, its realloc and its handle table.
Every pointer is checked for alignment and bounds, every discriminant, char and string
as the ABI says; a failure is the call's trap (AbiTrap).
"""

from __future__ import annotations

from dataclasses import dataclass

from .image import F32, F64, I32, I64
from .wasi2 import AbiTrap

MAX_FLAT_PARAMS = 16
MAX_FLAT_ASYNC_PARAMS = 4                     # of an import lowered `async`
MAX_FLAT_RESULTS = 1
M32, M64 = 0xFFFF_FFFF, 0xFFFF_FFFF_FFFF_FFFF
INTS = {"bool": 1, "s8": 1, "u8": 1, "s16": 2, "u16": 2, "s32": 4, "u32": 4, "s64": 8, "u64": 8,
        "f32": 4, "f64": 8, "char": 4}
SIGNED = {"s8": 8, "s16": 16}
ENDS = ("stream", "future")
HANDLES = ("own", "borrow", *ENDS)


@dataclass(frozen=True)
class Func:
    params: tuple
    result: object = None
    async_: bool = False


class Side:
    """One program: `mem` (wasi.Memory: size, read, write), `realloc(align, size)` and
    its handles: `lift_own`, `lift_borrow` (handle, resource) -> the resource's value,
    `lower_own`, `lower_borrow` (value, resource) -> a handle; the same for the end of a
    stream or future: `lift_end` (handle, type) -> the end, `lower_end` (end, type)."""
    mem = None

    def realloc(self, align: int, size: int) -> int:
        raise AbiTrap("no realloc")

    def _none(self, *_):
        raise AbiTrap("no resources here")

    lift_own = lift_borrow = lower_own = lower_borrow = lift_end = lower_end = _none


# ------------------------------------------------------------------ layout
def _cases(t) -> list:
    """The payload type of each case of a variant, option, result or enum."""
    k = t[0]
    if k == "variant":
        return [x for _, x in t[1]]
    if k == "option":
        return [None, t[1]]
    if k == "result":
        return [t[1], t[2]]
    return [None] * len(t[1])                # enum


def _fields(t) -> list:
    return [x for _, x in t[1]] if t[0] == "record" else list(t[1])


def _disc(n: int) -> int:
    return 1 if n <= 1 << 8 else 2 if n <= 1 << 16 else 4


def _flags(t) -> int:
    n = len(t[1])
    if not 0 < n <= 32:
        raise AbiTrap(f"flags of {n} labels")
    return 1 if n <= 8 else 2 if n <= 16 else 4


def _up(a: int, n: int) -> int:
    return -(-a // n) * n


def align(t) -> int:
    if t is None:
        return 1
    if isinstance(t, str):
        return 4 if t == "string" else INTS[t]
    k = t[0]
    if k in ("list", *HANDLES):
        return 4
    if k in ("record", "tuple"):
        return max([align(x) for x in _fields(t)], default=1)
    if k == "flags":
        return _flags(t)
    c = _cases(t)
    return max([_disc(len(c))] + [align(x) for x in c])


def size(t) -> int:
    if t is None:
        return 0
    if isinstance(t, str):
        return 8 if t == "string" else INTS[t]
    k = t[0]
    if k == "list":
        return 8
    if k in HANDLES:
        return 4
    if k in ("record", "tuple"):
        n = 0
        for x in _fields(t):
            n = _up(n, align(x)) + size(x)
        return _up(n, align(t))
    if k == "flags":
        return _flags(t)
    c = _cases(t)
    return _up(_payload(c) + max(size(x) for x in c), align(t))


def _payload(cases) -> int:
    return _up(_disc(len(cases)), max(align(x) for x in cases))


def flat(t) -> list[int]:
    if t is None:
        return []
    if isinstance(t, str):
        return {"string": [I32, I32], "s64": [I64], "u64": [I64], "f32": [F32], "f64": [F64]}.get(t, [I32])
    k = t[0]
    if k == "list":
        return [I32, I32]
    if k in HANDLES or k == "flags":
        return [I32]
    if k in ("record", "tuple"):
        return [f for x in _fields(t) for f in flat(x)]
    out: list[int] = []
    for x in _cases(t):
        for i, f in enumerate(flat(x)):
            if i == len(out):
                out.append(f)
            elif out[i] != f:
                out[i] = I32 if {out[i], f} == {I32, F32} else I64
    return [I32] + out


def _any(t, ks) -> bool:
    if t is None or isinstance(t, str):
        return t in ks
    if t[0] in ks:
        return True
    if t[0] in HANDLES or t[0] in ("flags", "enum"):
        return False
    return any(_any(x, ks) for x in ([t[1]] if t[0] == "list" else
                                     _fields(t) if t[0] in ("record", "tuple") else _cases(t)))


def has_list(t) -> bool:
    return _any(t, ("string", "list"))


def _flat_params(t: Func) -> list[int]:
    return [f for _, x in t.params for f in flat(x)]


def spills_params(t: Func) -> bool:
    return len(_flat_params(t)) > MAX_FLAT_PARAMS


def spills_result(t: Func) -> bool:
    return len(flat(t.result)) > MAX_FLAT_RESULTS


def needs_memory(t: Func) -> bool:
    return spills_params(t) or spills_result(t) or has_list(t.result) or any(has_list(x) for _, x in t.params)


def core_sig(t: Func, lowering: bool) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The core type of a lifted (its export) or lowered (its import) function; an
    import lowered `async`: `async_sig`."""
    ps = (I32,) if spills_params(t) else tuple(_flat_params(t))
    if not spills_result(t):
        return ps, tuple(flat(t.result))
    return (ps + (I32,), ()) if lowering else (ps, (I32,))


def async_sig(t: Func) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The core type of an import lowered `async`: it returns the call's state."""
    ps = tuple(_flat_params(t))
    return (ps if len(ps) <= MAX_FLAT_ASYNC_PARAMS else (I32,)) + (I32,) * bool(flat(t.result)), (I32,)


# ------------------------------------------------------------------ memory
def _area(s: Side, p: int, n: int, a: int, what: str) -> None:
    if p % a or p + n > s.mem.size():
        raise AbiTrap(f"{what} at {p:#x}, {n} bytes (align {a})")


def _nan(t: str, v: int) -> int:
    """NaNs are made canonical when a float is lifted."""
    if t == "f32" and v & 0x7FFF_FFFF > 0x7F80_0000:
        return 0x7FC0_0000
    if t == "f64" and v & (M64 >> 1) > 0x7FF0 << 48:
        return 0x7FF8 << 48
    return v


def _check(t: str, v: int) -> int:
    """A lifted primitive, from its bits."""
    if t == "bool":
        return int(v != 0)
    if t == "char" and (v >= 0x11_0000 or 0xD800 <= v <= 0xDFFF):
        raise AbiTrap(f"{v:#x} is not a char")
    return _nan(t, v)


def _case(n: int, i: int) -> int:
    if i >= n:
        raise AbiTrap(f"case {i} of {n}")
    return i


def _lift_list(s: Side, t, p: int, n: int):
    if t == "string" or t[1] == "u8":
        _area(s, p, n, 1, "a string" if t == "string" else "a list")
        b = bytes(s.mem.read(p, n)) if n else b""
        if t == "string":
            try:
                b.decode("utf-8")
            except UnicodeDecodeError:
                raise AbiTrap("a string is not UTF-8") from None
        return b
    e, z = t[1], size(t[1])
    _area(s, p, n * z, align(e), "a list")
    return [load(s, e, p + i * z) for i in range(n)]


def _lower_list(s: Side, t, v) -> tuple[int, int]:
    if isinstance(v, bytes):
        a, n = 1, len(v)
    else:
        a, n = align(t[1]), len(v) * size(t[1])
    if n > M32:
        raise AbiTrap("a list too long")
    p = s.realloc(a, n)
    _area(s, p, n, a, "realloc's block")
    if isinstance(v, bytes):
        if n:
            s.mem.write(p, v)
    else:
        for i, x in enumerate(v):
            store(s, t[1], x, p + i * size(t[1]))
    return p, len(v)


def load(s: Side, t, p: int):
    if isinstance(t, str) and t != "string":
        return _check(t, int.from_bytes(s.mem.read(p, INTS[t]), "little"))
    if t == "string" or t[0] == "list":
        b = s.mem.read(p, 8)
        return _lift_list(s, t, int.from_bytes(b[:4], "little"), int.from_bytes(b[4:], "little"))
    k = t[0]
    if k in ("own", "borrow"):
        h = int.from_bytes(s.mem.read(p, 4), "little")
        return (s.lift_own if k == "own" else s.lift_borrow)(h, t[1])
    if k in ENDS:
        return s.lift_end(int.from_bytes(s.mem.read(p, 4), "little"), t)
    if k == "flags":
        return int.from_bytes(s.mem.read(p, _flags(t)), "little") & (1 << len(t[1])) - 1
    if k in ("record", "tuple"):
        out = []
        for x in _fields(t):
            p = _up(p, align(x))
            out.append(load(s, x, p))
            p += size(x)
        return out
    c = _cases(t)
    i = _case(len(c), int.from_bytes(s.mem.read(p, _disc(len(c))), "little"))
    return i, None if c[i] is None else load(s, c[i], p + _payload(c))


def store(s: Side, t, v, p: int) -> None:
    if isinstance(t, str) and t != "string":
        s.mem.write(p, v.to_bytes(INTS[t], "little"))
        return
    if t == "string" or t[0] == "list":
        a, n = _lower_list(s, t, v)
        s.mem.write(p, a.to_bytes(4, "little") + n.to_bytes(4, "little"))
        return
    k = t[0]
    if k in ("own", "borrow"):
        s.mem.write(p, (s.lower_own if k == "own" else s.lower_borrow)(v, t[1]).to_bytes(4, "little"))
    elif k in ENDS:
        s.mem.write(p, s.lower_end(v, t).to_bytes(4, "little"))
    elif k == "flags":
        s.mem.write(p, v.to_bytes(_flags(t), "little"))
    elif k in ("record", "tuple"):
        for x, y in zip(_fields(t), v):
            p = _up(p, align(x))
            store(s, x, y, p)
            p += size(x)
    else:
        c = _cases(t)
        s.mem.write(p, v[0].to_bytes(_disc(len(c)), "little"))
        if c[v[0]] is not None:
            store(s, c[v[0]], v[1], p + _payload(c))


# ------------------------------------------------------------------ the stack
def _lift_flat(s: Side, t, vs):
    """`vs`: an iterator over core values (raw bits)."""
    if isinstance(t, str) and t != "string":
        v = next(vs) & (1 << 8 * INTS[t]) - 1 if t != "bool" else next(vs) & M32
        return _check(t, v)
    if t == "string" or t[0] == "list":
        p, n = next(vs) & M32, next(vs) & M32
        return _lift_list(s, t, p, n)
    k = t[0]
    if k in ("own", "borrow"):
        return (s.lift_own if k == "own" else s.lift_borrow)(next(vs) & M32, t[1])
    if k in ENDS:
        return s.lift_end(next(vs) & M32, t)
    if k == "flags":
        return next(vs) & (1 << len(t[1])) - 1
    if k in ("record", "tuple"):
        return [_lift_flat(s, x, vs) for x in _fields(t)]
    c = _cases(t)
    i = _case(len(c), next(vs) & M32)
    rest = [next(vs) for _ in flat(t)[1:]]
    # (a joined value holds the case's own in its low bits)
    return i, None if c[i] is None else _lift_flat(s, c[i], iter(rest))


def _lower_flat(s: Side, t, v) -> list[int]:
    if isinstance(t, str) and t != "string":
        w = SIGNED.get(t)                     # narrower than its i32: sign-extended
        return [v | M32 & ~((1 << w) - 1) if w and v >> w - 1 else v]
    if t == "string" or t[0] == "list":
        return list(_lower_list(s, t, v))
    k = t[0]
    if k in ("own", "borrow"):
        return [(s.lower_own if k == "own" else s.lower_borrow)(v, t[1])]
    if k in ENDS:
        return [s.lower_end(v, t)]
    if k == "flags":
        return [v]
    if k in ("record", "tuple"):
        return [f for x, y in zip(_fields(t), v) for f in _lower_flat(s, x, y)]
    c = _cases(t)
    out = [] if c[v[0]] is None else _lower_flat(s, c[v[0]], v[1])
    return [v[0]] + out + [0] * (len(flat(t)) - 1 - len(out))


def _params(t: Func):
    return ("tuple", tuple(x for _, x in t.params))


def _at(s: Side, t, p: int) -> int:
    _area(s, p, size(t), align(t), "a value")
    return p


# A call between two programs has four halves, which may be far apart in time when it is
# async (wasi3.py): the arguments lifted from the caller and lowered into the callee when
# it starts, the result lifted when the callee returns it and lowered into the caller.
def split(t: Func, args: list[int], async_: bool) -> tuple[list[int], int | None]:
    """A lowered import's core arguments: the parameters', and where its result goes."""
    out = bool(flat(t.result)) if async_ else spills_result(t)
    return (args[:-1], args[-1] & M32) if out else (args, None)


def lift_args(t: Func, s: Side, args: list[int], async_: bool = False):
    ps = _params(t)
    if len(flat(ps)) > (MAX_FLAT_ASYNC_PARAMS if async_ else MAX_FLAT_PARAMS):
        return load(s, ps, _at(s, ps, args[0] & M32))
    return _lift_flat(s, ps, iter(args))


def lower_args(t: Func, s: Side, v) -> list[int]:
    ps = _params(t)
    if not spills_params(t):
        return _lower_flat(s, ps, v)
    p = s.realloc(align(ps), size(ps))
    _area(s, p, size(ps), align(ps), "realloc's block")
    store(s, ps, v, p)
    return [p]


def lift_result(t: Func, s: Side, got: list[int]):
    """A synchronous lift's result."""
    if t.result is None:
        return None
    if spills_result(t):
        return load(s, t.result, _at(s, t.result, got[0] & M32))
    return _lift_flat(s, t.result, iter(got))


def lower_result(t: Func, s: Side, v, at: int | None) -> list[int]:
    """The import's core results; `at`: where it goes in memory, if it does."""
    if at is not None:
        store(s, t.result, v, _at(s, t.result, at))
        return []
    return [] if t.result is None else _lower_flat(s, t.result, v)
