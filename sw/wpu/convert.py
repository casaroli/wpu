"""Wasm -> WPU image converter (predecoder). Spec: docs/converter.md.

Parses and validates a .wasm module (feature profile v0, D-012) and emits a WPU
image in full forms. Validation follows the algorithm in the Wasm spec appendix;
it also yields the operand-stack height at every instruction, which is what lets
branches carry explicit keep/drop counts.

The converter is NOT trusted for isolation (D-008): the hardware checks everything
that matters between tenants. Being correct here is about the tenant's own results.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

from . import isa
from . import flt
from .image import (FLAG_DEBUG, FLAG_FLOAT_UNIT, BULK_DATA_DROP, BULK_ELEM_DROP, BULK_IMPORT, BULK_MEMORY_INIT,
                    BULK_NAME, BULK_TABLE_COPY, BULK_TABLE_FILL, BULK_TABLE_GET,
                    BULK_TABLE_GROW, BULK_TABLE_INIT, BULK_TABLE_SET, BULK_TABLE_SIZE,
                    F32, F64, FLOAT_IMPORT, MORE_IMPORT, Component, FLOAT_MODULE, FLOAT_NAME, FUNCREF, I32, I64,
                    NULL_PC, NULL_REF, NULL_TYPE, DataSegment, ElemSegment, Export, Func, FuncType, Global, Image,
                    Import)

PAGE = 65536
MAX_PAGES = 65536
MAX_LOCALS = 0xFFFF           # A/B field limits of ENTER and the frame hardware
MAX_DROP = 0xFFFF


class ConvertError(Exception):
    """Base class: the module cannot be converted."""


class InvalidModule(ConvertError):
    """The module is not valid WebAssembly."""


class Unsupported(ConvertError):
    """Valid WebAssembly that is outside feature profile v0 (D-012)."""


VALTYPES = {0x7F: I32, 0x7E: I64, 0x7D: F32, 0x7C: F64, 0x70: FUNCREF}
REF_FUNC = 1 << 64            # a global's init "ref.func f" (REF_FUNC | f) until code layout
MAX_RESULTS = 15              # K field of ENTER/RETURN/BR (keep)
OTHER_VALTYPES = {0x7B: "v128 (SIMD)",
                  0x6F: "externref", 0x63: "(ref null ...) (function references/GC)",
                  0x64: "(ref ...) (function references/GC)"}
OTHER_VALTYPES.update({b: "reference type (GC/exceptions)" for b in range(0x69, 0x6F)})
OTHER_VALTYPES.update({b: "reference type (GC)" for b in range(0x71, 0x75)})
MAX_TABLE = 1 << 16           # entries; the indirect-call table lives on chip


# ============================================================================ reader

class Reader:
    def __init__(self, data: bytes, pos: int = 0, end: int | None = None,
                 permissive: bool = False):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end
        self.permissive = permissive    # test mode: f32/f64 accepted as opaque types

    def eof(self) -> bool:
        return self.pos >= self.end

    def byte(self) -> int:
        if self.pos >= self.end:
            raise InvalidModule(f"unexpected end of data at offset {self.pos:#x}")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def bytes(self, n: int) -> bytes:
        if n < 0 or self.pos + n > self.end:
            raise InvalidModule(f"unexpected end of data at offset {self.pos:#x}")
        v = self.data[self.pos:self.pos + n]
        self.pos += n
        return v

    def _leb(self, bits: int, signed: bool) -> int:
        """LEB128 with the spec's limits: at most ceil(bits/7) bytes, and the unused
        bits of the last byte must be zero (unsigned) or a sign extension (signed)."""
        result = shift = 0
        start = self.pos
        max_bytes = (bits + 6) // 7
        for i in range(max_bytes):
            b = self.byte()
            payload = b & 0x7F
            if i == max_bytes - 1:
                if b & 0x80:
                    raise InvalidModule(f"integer representation too long at offset {start:#x}")
                used = bits - 7 * i               # value bits in this last byte
                if signed:
                    rest = payload >> (used - 1)  # sign bit and everything above it
                    if rest not in (0, 0x7F >> (used - 1)):
                        raise InvalidModule(f"integer too large at offset {start:#x}")
                elif payload >> used:
                    raise InvalidModule(f"integer too large at offset {start:#x}")
            result |= payload << shift
            shift += 7
            if not b & 0x80:
                if signed and b & 0x40:
                    result -= 1 << shift
                return result
        raise AssertionError("unreachable")

    def u32(self) -> int:
        return self._leb(32, False)

    def s32(self) -> int:
        return self._leb(32, True)

    def s33(self) -> int:
        return self._leb(33, True)

    def s64(self) -> int:
        return self._leb(64, True)

    def name(self) -> str:
        raw = self.bytes(self.u32())
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidModule("malformed UTF-8 name") from None

    def valtype(self) -> int:
        b = self.byte()
        if b in VALTYPES:
            return VALTYPES[b]
        if self.permissive and b in (0x70, 0x6F):
            return b
        if b in OTHER_VALTYPES:
            raise Unsupported(f"value type {OTHER_VALTYPES[b]} is not in profile v0 "
                              f"(offset {self.pos - 1:#x})")
        raise InvalidModule(f"bad value type {b:#x} at offset {self.pos - 1:#x}")

    shared = False          # the last limits() read were shared (threads, R2)

    def limits(self, what: str) -> tuple[int, int | None]:
        flag = self.byte()
        self.shared = False
        if flag == 0:
            return self.u32(), None
        if flag == 1:
            mn, mx = self.u32(), self.u32()
            return mn, mx
        if flag in (2, 3):
            if what != "memory":
                raise InvalidModule(f"a {what} cannot be shared")
            if flag == 2:
                raise InvalidModule("shared memory must have maximum")
            self.shared = True
            return self.u32(), self.u32()
        if flag in (4, 5, 6, 7):
            raise Unsupported(f"64-bit {what} (memory64) is not in profile v0")
        raise InvalidModule(f"bad limits flag {flag:#x}")


# ============================================================================ module

@dataclass
class Body:
    offset: int                     # file offset of the body (after its size)
    end: int
    locals: list[int] = field(default_factory=list)
    locals_offset: int = 0          # file offset of the first instruction


@dataclass
class Module:
    types: list[FuncType] = field(default_factory=list)
    imports: list[tuple[str, str, int]] = field(default_factory=list)  # (module, name, typeidx)
    funcs: list[int] = field(default_factory=list)                     # typeidx of defined funcs
    table: tuple[int, int | None] | None = None
    memory: tuple[int, int | None] | None = None
    memory_shared: bool = False                        # threads (R2)
    memory_import: tuple[str, str] | None = None       # the memory is imported (R2)
    globals: list[Global] = field(default_factory=list)
    exports: list[Export] = field(default_factory=list)
    start: int | None = None
    elems: list[tuple[int, list[int]]] = field(default_factory=list)   # (offset, funcidxs)
    esegs: list[list[int | None]] = field(default_factory=list)  # every segment (active: [])
    refs: set[int] = field(default_factory=set)     # functions ref.func may name (Wasm C.refs)
    datas: list[tuple[int, bytes]] = field(default_factory=list)       # active segments
    segs: list[bytes] = field(default_factory=list)    # every segment by index (active: b"")
    data_count: int | None = None                      # the data count section (bulk memory)
    bodies: list[Body] = field(default_factory=list)
    custom: list[tuple[str, bytes]] = field(default_factory=list)

    @property
    def n_imported_funcs(self) -> int:
        return len(self.imports)

    def func_type(self, idx: int) -> FuncType:
        if idx < len(self.imports):
            return self.types[self.imports[idx][2]]
        idx -= len(self.imports)
        if idx >= len(self.funcs):
            raise InvalidModule(f"unknown function {idx + len(self.imports)}")
        return self.types[self.funcs[idx]]

    @property
    def n_funcs(self) -> int:
        return len(self.imports) + len(self.funcs)


SECTION_ORDER = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8, 9: 9, 12: 10, 10: 11, 11: 12}


def parse(data: bytes, permissive: bool = False) -> Module:
    r = Reader(data, permissive=permissive)
    if r.bytes(4) != b"\0asm":
        raise InvalidModule("not a Wasm module (bad magic)")
    if r.bytes(4) != b"\1\0\0\0":
        raise InvalidModule("unsupported Wasm binary version")
    m = Module()
    last = 0
    func_count = None
    data_count = None
    while not r.eof():
        sid = r.byte()
        size = r.u32()
        start = r.pos
        if start + size > len(data):
            raise InvalidModule(f"section {sid} runs past the end of the module")
        s = Reader(data, start, start + size, permissive)
        if sid == 0:
            name = s.name()
            m.custom.append((name, data[s.pos:s.end]))
            r.pos = start + size
            continue
        if sid not in SECTION_ORDER:
            if sid == 13:
                raise Unsupported("tag section (exception handling) is not in profile v0")
            raise InvalidModule(f"unknown section id {sid}")
        if SECTION_ORDER[sid] <= last:
            raise InvalidModule(f"section {sid} out of order or duplicated")
        last = SECTION_ORDER[sid]

        if sid == 1:
            for _ in range(s.u32()):
                form = s.byte()
                if form != 0x60:
                    if form in (0x4E, 0x4F, 0x50, 0x5E, 0x5F):
                        raise Unsupported("GC types are not in profile v0")
                    raise InvalidModule(f"bad function type form {form:#x}")
                params = tuple(s.valtype() for _ in range(s.u32()))
                results = tuple(s.valtype() for _ in range(s.u32()))
                if len(results) > MAX_RESULTS:
                    raise Unsupported(f"functions with more than {MAX_RESULTS} results")
                m.types.append(FuncType(params, results))
        elif sid == 2:
            for _ in range(s.u32()):
                mod, nm, kind = s.name(), s.name(), s.byte()
                if kind == 0:
                    ti = s.u32()
                    if ti >= len(m.types):
                        raise InvalidModule(f"import {mod}.{nm}: unknown type {ti}")
                    m.imports.append((mod, nm, ti))
                elif kind == 2:                       # memory (threads: env.memory, R2)
                    if m.memory is not None:
                        raise Unsupported("more than one memory (multi-memory) is not in "
                                          "profile v0")
                    mn, mx = s.limits("memory")
                    if mn > MAX_PAGES or (mx is not None and mx > MAX_PAGES):
                        raise InvalidModule("memory size must be at most 65536 pages (4 GiB)")
                    if mx is not None and mx < mn:
                        raise InvalidModule("memory size minimum must not be greater than "
                                            "maximum")
                    m.memory, m.memory_shared, m.memory_import = (mn, mx), s.shared, (mod, nm)
                else:
                    what = {1: "table", 2: "memory", 3: "global", 4: "tag"}.get(kind)
                    if kind in (0x7E, 0x7F):
                        raise Unsupported("compact import encoding (a newer proposal) is "
                                          "not in profile v0")
                    if what is None:
                        raise InvalidModule(f"bad import kind {kind}")
                    raise Unsupported(f"import {mod}.{nm}: {what} imports are not in "
                                      "profile v0 (only function imports)")
        elif sid == 3:
            n = s.u32()
            for _ in range(n):
                ti = s.u32()
                if ti >= len(m.types):
                    raise InvalidModule(f"function declares unknown type {ti}")
                m.funcs.append(ti)
            func_count = n
        elif sid == 4:
            n = s.u32()
            if n > 1:
                raise Unsupported("more than one table is not in profile v0")
            for _ in range(n):
                rt = s.byte()
                if rt != 0x70:
                    if rt == 0x40:
                        raise Unsupported("tables with an initializer (function references) "
                                          "are not in profile v0")
                    if rt in OTHER_VALTYPES:
                        raise Unsupported(f"{OTHER_VALTYPES[rt]} tables are not in profile v0")
                    raise InvalidModule(f"bad table element type {rt:#x}")
                mn, mx = s.limits("table")
                if mn > MAX_TABLE:
                    raise Unsupported(f"table of {mn} entries (the WPU supports {MAX_TABLE})")
                if mx is not None and mx < mn:
                    raise InvalidModule("table size minimum must not be greater than maximum")
                m.table = (mn, mx)
        elif sid == 5:
            n = s.u32()
            if n + (m.memory is not None) > 1:
                raise Unsupported("more than one memory (multi-memory) is not in profile v0")
            for _ in range(n):
                mn, mx = s.limits("memory")
                m.memory_shared = s.shared
                if mn > MAX_PAGES or (mx is not None and mx > MAX_PAGES):
                    raise InvalidModule("memory size must be at most 65536 pages (4 GiB)")
                if mx is not None and mx < mn:
                    raise InvalidModule("memory size minimum must not be greater than maximum")
                m.memory = (mn, mx)
        elif sid == 6:
            for _ in range(s.u32()):
                vt = s.valtype()
                mut = s.byte()
                if mut not in (0, 1):
                    raise InvalidModule("bad global mutability flag")
                g = Global(vt, bool(mut), _const_expr(s, vt, m))
                if g.init >= REF_FUNC:
                    m.refs.add(g.init - REF_FUNC)
                m.globals.append(g)
        elif sid == 7:
            names = set()
            for _ in range(s.u32()):
                nm, kind, idx = s.name(), s.byte(), s.u32()
                if nm in names:
                    raise InvalidModule(f"duplicate export name {nm!r}")
                names.add(nm)
                limit = {0: m.n_funcs, 1: int(m.table is not None),
                         2: int(m.memory is not None), 3: len(m.globals)}.get(kind)
                if limit is None:
                    raise InvalidModule(f"bad export kind {kind}")
                if idx >= limit:
                    raise InvalidModule(f"export {nm!r} refers to an unknown index {idx}")
                m.exports.append(Export(nm, kind, idx))
                if kind == 0:
                    m.refs.add(idx)
        elif sid == 8:
            idx = s.u32()
            if idx >= m.n_funcs:
                raise InvalidModule(f"start function {idx} does not exist")
            t = m.func_type(idx)
            if t.params or t.results:
                raise InvalidModule("start function must have type [] -> []")
            m.start = idx
        elif sid == 9:
            for _ in range(s.u32()):
                _elem_segment(s, m, permissive)
        elif sid == 12:
            data_count = m.data_count = s.u32()
        elif sid == 10:
            n = s.u32()
            if n != (func_count or 0):
                raise InvalidModule("function and code section have inconsistent lengths")
            for _ in range(n):
                b_size = s.u32()
                b_start = s.pos
                if b_start + b_size > s.end:
                    raise InvalidModule("function body runs past the code section")
                body = Body(b_start, b_start + b_size)
                br = Reader(data, b_start, b_start + b_size, permissive)
                total = 0
                for _ in range(br.u32()):
                    cnt = br.u32()
                    vt = br.valtype()
                    total += cnt
                    if total > MAX_LOCALS:
                        raise Unsupported(f"function has more than {MAX_LOCALS} locals")
                    body.locals.extend([vt] * cnt)
                body.locals_offset = br.pos
                m.bodies.append(body)
                s.pos = b_start + b_size
        elif sid == 11:
            n = s.u32()
            if data_count is not None and n != data_count:
                raise InvalidModule("data count and data section have inconsistent lengths")
            for _ in range(n):
                flag = s.u32()
                if flag == 1:                          # passive: for memory.init (D-068)
                    m.segs.append(s.bytes(s.u32()))
                    continue
                if flag == 2:
                    if s.u32() != 0:
                        raise Unsupported("data segment for memory > 0 (multi-memory)")
                elif flag != 0:
                    raise InvalidModule(f"bad data segment flag {flag}")
                if m.memory is None:
                    raise InvalidModule("data segment without a memory")
                off = _const_expr(s, I32, m)
                m.datas.append((off, s.bytes(s.u32())))
                m.segs.append(b"")                     # dropped once applied (Wasm)
        if s.pos != s.end:
            raise InvalidModule(f"section {sid} size mismatch")
        r.pos = start + size

    if len(m.bodies) != len(m.funcs):
        raise InvalidModule("function and code section have inconsistent lengths")
    if data_count is not None and data_count != len(m.segs):
        raise InvalidModule("data count and data section have inconsistent lengths")
    return m


def _elem_segment(s: Reader, m: Module, permissive: bool) -> None:
    """Element segment, all eight encodings. Active segments for table 0 are kept
    (forms 2/4/6 are Wasm 2.0 encodings of the same MVP meaning); declarative
    segments have no run-time effect; passive ones need table.init (bulk memory)."""
    flag = s.u32()
    if flag > 7:
        raise InvalidModule(f"bad element segment flag {flag}")
    passive_or_decl, explicit_table, exprs = flag & 1, flag & 2, flag & 4
    if not passive_or_decl:
        if explicit_table and s.u32() != 0:
            raise Unsupported("element segment for a table other than 0")
        if m.table is None:
            raise InvalidModule("element segment without a table")
        off = _const_expr(s, I32, m)
    if flag & 3:                                  # elemkind / reftype present
        kind = s.byte()
        if exprs and kind != 0x70:
            raise Unsupported("element segment of a non-funcref type")
        if not exprs and kind != 0x00:
            raise InvalidModule(f"bad element kind {kind:#x}")
    funcs: list[int | None] = []
    for _ in range(s.u32()):
        if exprs:
            op = s.byte()
            if op == 0xD2:
                f = s.u32()
            elif op == 0xD0:
                if s.byte() != 0x70:
                    raise Unsupported("element expression of a non-funcref type")
                f = None
            else:
                raise Unsupported(f"element expression {op:#x} is not in profile v0")
            if s.byte() != 0x0B:
                raise Unsupported("extended element expressions are not in profile v0")
        else:
            f = s.u32()
        if f is not None and f >= m.n_funcs:
            raise InvalidModule(f"element segment refers to unknown function {f}")
        funcs.append(f)
    m.refs.update(f for f in funcs if f is not None)
    if not passive_or_decl:
        m.elems.append((off, funcs))
        m.esegs.append([])                        # dropped once applied (Wasm)
    elif not explicit_table:                      # flags 1 and 5: passive, for table.init
        m.esegs.append(funcs)
    else:                                         # declarative: only declares references
        m.esegs.append([])


def _const_expr(s: Reader, vt: int, m: Module) -> int:
    """A constant expression (Wasm 3.0, with extended constants): i32/i64/f32/f64
    constants, i32/i64 add, sub and mul, and global.get of an immutable global defined
    before this point (there are no imported globals). Reference constants are opaque
    in permissive (test) mode."""
    M = {I32: 0xFFFF_FFFF, I64: 0xFFFF_FFFF_FFFF_FFFF}
    arith = {0x6A: (I32, "add"), 0x6B: (I32, "sub"), 0x6C: (I32, "mul"),
             0x7C: (I64, "add"), 0x7D: (I64, "sub"), 0x7E: (I64, "mul")}
    st: list[tuple[int, int]] = []
    while True:
        op = s.byte()
        if op == 0x0B:
            break
        if op == 0x41:
            st.append((s.s32() & M[I32], I32))
        elif op == 0x42:
            st.append((s.s64() & M[I64], I64))
        elif op in (0x43, 0x44):
            n = 4 if op == 0x43 else 8
            st.append((int.from_bytes(s.bytes(n), "little"), F32 if op == 0x43 else F64))
        elif op == 0x23:
            idx = s.u32()
            if idx >= len(m.globals):
                raise InvalidModule(f"unknown global {idx} in a constant expression")
            g = m.globals[idx]
            if g.mutable:
                raise InvalidModule("constant expression reads a mutable global")
            st.append((g.init, g.valtype))
        elif op in arith:
            t, what = arith[op]
            if len(st) < 2 or st[-1][1] != t or st[-2][1] != t:
                raise InvalidModule("type mismatch in constant expression")
            (a, _), (b, _) = st[-2], st[-1]
            v = a + b if what == "add" else a - b if what == "sub" else a * b
            st[-2:] = [(v & M[t], t)]
        elif op == 0xD0:                           # ref.null
            ht = s.byte()
            if ht == 0x70:
                st.append((NULL_REF, FUNCREF))
            elif s.permissive:
                st.append((0, vt))                 # externref: opaque in test mode
            else:
                raise Unsupported("externref is not in profile v1")
        elif op == 0xD2:                           # ref.func: resolved after code layout
            f = s.u32()
            if f >= m.n_funcs:
                raise InvalidModule(f"unknown function {f} in a constant expression")
            st.append((REF_FUNC | f, FUNCREF))
        else:
            raise InvalidModule(f"bad constant expression opcode {op:#x}")
    if len(st) != 1 or st[0][1] != vt:
        raise InvalidModule("type mismatch in constant expression")
    return st[0][0]


# ============================================================================ emitter

@dataclass
class Ctrl:
    kind: str                 # "func", "block", "loop", "if", "else"
    results: tuple[int, ...]
    height: int               # operand-stack height at entry (excluding locals)
    dead_entry: bool          # emission: entered while dead -> everything inside is dead
    unreachable: bool = False  # validation: stack is polymorphic after br/return/...
    loop_pc: int = 0
    fixups: list[int] = field(default_factory=list)   # BR/entry pcs to patch with the end pc
    else_fixup: int | None = None
    targeted: bool = False    # a live branch targets this frame's end
    if_live: bool = False
    then_end_live: bool = False
    params: tuple[int, ...] = ()

    @property
    def label_types(self) -> tuple[int, ...]:
        return self.params if self.kind == "loop" else self.results


class Emitter:
    def __init__(self):
        self.code = bytearray()
        self.pcmap: dict[int, int] = {}

    @property
    def pc(self) -> int:
        return len(self.code)

    def emit(self, name: str, wasm_off: int | None, **fields) -> int:
        pc = self.pc
        self.code += isa.encode(name, **fields)
        if wasm_off is not None:
            self.pcmap[pc] = wasm_off
        return pc

    def patch_b(self, pc: int, value: int) -> None:
        self.code[pc + 4:pc + 8] = struct.pack("<I", value)

    def patch_imm64(self, pc: int, value: int) -> None:
        self.code[pc:pc + 16] = isa.encode("I64_CONST", imm64=value)


UNSUPPORTED_OPS = {
    0x06: "try (exception handling)", 0x07: "catch", 0x08: "throw", 0x09: "rethrow",
    0x0A: "throw_ref",
    0x14: "call_ref (function references)", 0x15: "return_call_ref", 0x18: "delegate",
    0x19: "catch_all", 0x1F: "try_table",
    0xD3: "ref.eq", 0xD4: "ref.as_non_null",
    0xD5: "br_on_null", 0xD6: "br_on_non_null",
    0xFB: "GC instructions", 0xFD: "SIMD",
}
FC_UNSUPPORTED: dict[int, str] = {}

# Float operations (profile v1): host-emulated (wpu.flt), typed here.
# key: opcode (0x100 + n for 0xFC n) -> (operand types, result type)
_FT: dict[int, tuple[tuple[int, ...], int]] = {}
for _i in range(6):
    _FT[0x5B + _i] = ((F32, F32), I32)
    _FT[0x61 + _i] = ((F64, F64), I32)
for _i in range(7):
    _FT[0x8B + _i] = ((F32,), F32)
    _FT[0x92 + _i] = ((F32, F32), F32)
    _FT[0x99 + _i] = ((F64,), F64)
    _FT[0xA0 + _i] = ((F64, F64), F64)
for _op_, _ft in ((0xA8, (F32, I32)), (0xA9, (F32, I32)), (0xAA, (F64, I32)), (0xAB, (F64, I32)),
                  (0xAE, (F32, I64)), (0xAF, (F32, I64)), (0xB0, (F64, I64)), (0xB1, (F64, I64)),
                  (0xB2, (I32, F32)), (0xB3, (I32, F32)), (0xB4, (I64, F32)), (0xB5, (I64, F32)),
                  (0xB6, (F64, F32)), (0xB7, (I32, F64)), (0xB8, (I32, F64)), (0xB9, (I64, F64)),
                  (0xBA, (I64, F64)), (0xBB, (F32, F64))):
    _FT[_op_] = ((_ft[0],), _ft[1])
for _i, _ft in enumerate(((F32, I32), (F32, I32), (F64, I32), (F64, I32),
                          (F32, I64), (F32, I64), (F64, I64), (F64, I64))):
    _FT[0x100 + _i] = ((_ft[0],), _ft[1])
assert set(_FT) == set(flt.OPS)
del _i, _op_, _ft
# reinterpretations: no code, only the type changes
_REINTERPRET = {0xBC: (F32, I32), 0xBD: (F64, I64), 0xBE: (I32, F32), 0xBF: (I64, F64)}
# abs and neg are bit operations: done natively
_SIGN_BIT = {0x8B: ("I32_AND", 0x7FFF_FFFF), 0x8C: ("I32_XOR", 0x8000_0000),
             0x99: ("I64_AND", 0x7FFF_FFFF_FFFF_FFFF), 0x9A: ("I64_XOR", 1 << 63)}

# Typing of the simple (no-immediate, fixed-type) operators: wasm opcode -> (pops, push)
_T = {}
for _w, _t in ((0, I32), (1, I64)):
    _base = 0x45 if not _w else 0x50
    _T[_base] = ((_t,), I32)                              # eqz
    for _i in range(1, 11):
        _T[_base + _i] = ((_t, _t), I32)                  # comparisons
    _base = 0x67 if not _w else 0x79
    for _i in range(3):
        _T[_base + _i] = ((_t,), _t)                      # clz ctz popcnt
    for _i in range(3, 18):
        _T[_base + _i] = ((_t, _t), _t)                   # binary arithmetic
_T[0xA7] = ((I64,), I32)
_T[0xAC] = ((I32,), I64)
_T[0xAD] = ((I32,), I64)
_T[0xC0] = ((I32,), I32)
_T[0xC1] = ((I32,), I32)
_T[0xC2] = ((I64,), I64)
_T[0xC3] = ((I64,), I64)
_T[0xC4] = ((I64,), I64)
del _w, _t, _base, _i

# load/store opcode -> (valtype, natural alignment log2)
_MEM = {0x28: (I32, 2), 0x29: (I64, 3), 0x2C: (I32, 0), 0x2D: (I32, 0), 0x2E: (I32, 1),
        0x2F: (I32, 1), 0x30: (I64, 0), 0x31: (I64, 0), 0x32: (I64, 1), 0x33: (I64, 1),
        0x34: (I64, 2), 0x35: (I64, 2),
        0x36: (I32, 2), 0x37: (I64, 3), 0x3A: (I32, 0), 0x3B: (I32, 1), 0x3C: (I64, 0),
        0x3D: (I64, 1), 0x3E: (I64, 2),
        0x2A: (F32, 2), 0x2B: (F64, 3), 0x38: (F32, 2), 0x39: (F64, 3)}
# float loads/stores move bits: the integer instruction of the same size
_MEM_NAME = {0x2A: "I32_LOAD", 0x2B: "I64_LOAD", 0x38: "I32_STORE", 0x39: "I64_STORE"}

FLOATS = ("unit", "soft", "host")
UNKNOWN = None   # bottom type on a polymorphic stack


class FuncConverter:
    def __init__(self, conv: "Converter", fidx: int, body: Body):
        self.c = conv
        self.m = conv.m
        self.e = conv.e
        self.fidx = fidx
        self.type = self.m.func_type(fidx)
        self.locals = list(self.type.params) + body.locals
        self.body = body
        self.vals: list[int | None] = []
        self.ctrls: list[Ctrl] = []
        self.max_stack = 0
        self.n_hidden = 0            # scratch locals after the declared ones (bulk memory)

    # -- validation helpers (spec appendix algorithm) ---------------------------
    def err(self, msg: str, off: int) -> InvalidModule:
        return InvalidModule(f"function {self.fidx}, offset {off:#x}: {msg}")

    def push(self, t):
        self.vals.append(t)
        self.max_stack = max(self.max_stack, len(self.vals))

    def pop(self, expect=UNKNOWN, off=0):
        top = self.ctrls[-1]
        if len(self.vals) == top.height:
            if top.unreachable:
                return expect
            raise self.err("type mismatch: operand stack underflow", off)
        actual = self.vals.pop()
        if actual is not UNKNOWN and expect is not UNKNOWN and actual != expect:
            raise self.err("type mismatch", off)
        return actual if actual is not UNKNOWN else expect

    def pop_vals(self, types, off):
        for t in reversed(types):
            self.pop(t, off)

    def live(self) -> bool:
        top = self.ctrls[-1]
        return not (top.dead_entry or top.unreachable)

    def set_unreachable(self):
        top = self.ctrls[-1]
        del self.vals[top.height:]
        top.unreachable = True

    # -- emission helpers ----------------------------------------------------
    def emit(self, name, off, **fields):
        if self.live():
            return self.e.emit(name, off, **fields)
        return None

    def branch_fields(self, depth: int, off: int) -> tuple[Ctrl, int, int]:
        if depth >= len(self.ctrls):
            raise self.err(f"unknown label {depth}", off)
        target = self.ctrls[-1 - depth]
        keep = len(target.label_types)
        drop = len(self.vals) - keep - target.height
        if not self.live():
            return target, 0, 0
        if not 0 <= drop <= MAX_DROP:
            raise Unsupported(f"function {self.fidx}: branch drops {drop} values (max {MAX_DROP})")
        if drop == 0:
            keep = 0          # nothing to clean up: a plain jump (converter.md §3)
        return target, keep, drop

    def emit_branch(self, name: str, depth: int, off: int) -> None:
        """Emit BR/BR_IF to label `depth`; the stack has already been typed."""
        target, keep, drop = self.branch_fields(depth, off)
        if not self.live():
            return
        if name == "BR" and target.kind == "func":
            # A return always moves the results to the frame base, whatever the drop.
            self.e.emit("RETURN", off, k=len(target.results))
            return
        if target.kind == "loop":
            self.e.emit(name, off, k=keep, a=drop, b=target.loop_pc)
        else:
            pc = self.e.emit(name, off, k=keep, a=drop, b=0)
            target.fixups.append(pc)
            target.targeted = True

    # -- main loop ---------------------------------------------------------------
    def run(self) -> Func:
        m, e = self.m, self.e
        n_params, n_locals = len(self.type.params), len(self.body.locals)
        entry = e.emit("ENTER", self.body.offset, a=n_params, b=n_locals,
                       k=len(self.type.results))
        self.ctrls.append(Ctrl("func", self.type.results, 0, False))
        if n_params + n_locals > MAX_LOCALS:
            raise Unsupported(f"function {self.fidx} has more than {MAX_LOCALS} locals")
        for j in range(n_params, n_params + n_locals):    # ENTER zeroes; a null is not 0
            if self.locals[j] == FUNCREF:
                e.emit("I64_CONST", None, imm64=NULL_REF)
                e.emit("LOCAL_SET", None, b=j)
                self.max_stack = max(self.max_stack, 1)
        r = Reader(self.c.data, self.body.locals_offset, self.body.end, self.c.permissive)

        while True:
            if r.eof():
                raise self.err("function body must end with 'end'", r.pos)
            off = r.pos
            op = r.byte()

            if op == 0x0B:                                    # end
                if self.end(off):
                    break
                continue
            if op in (0x02, 0x03, 0x04):                      # block loop if
                bparams, bt = self.blocktype(r)
                if op == 0x04:
                    self.pop(I32, off)
                self.pop_vals(bparams, off)
                live = self.live()
                frame = Ctrl({2: "block", 3: "loop", 4: "if"}[op], bt, len(self.vals), not live,
                             params=bparams)
                self.vals.extend(bparams)
                if op == 0x03:
                    frame.loop_pc = e.pc
                if op == 0x04:
                    frame.if_live = live
                    if live:
                        frame.else_fixup = e.emit("BR_UNLESS", off, b=0)
                self.ctrls.append(frame)
                continue
            if op == 0x05:                                    # else
                top = self.ctrls[-1]
                if top.kind != "if":
                    raise self.err("'else' without matching 'if'", off)
                self.pop_vals(top.results, off)
                if len(self.vals) != top.height:
                    raise self.err("type mismatch: values remaining at end of block", off)
                top.then_end_live = self.live()
                if top.then_end_live:
                    top.fixups.append(e.emit("BR", off, b=0))
                    top.targeted = True
                if top.else_fixup is not None:
                    e.patch_b(top.else_fixup, e.pc)
                    top.else_fixup = None
                top.kind = "else"
                top.unreachable = False
                self.vals.extend(top.params)
                top.dead_entry = not top.if_live
                continue

            if op == 0x00:                                    # unreachable
                self.emit("UNREACHABLE", off)
                self.set_unreachable()
            elif op == 0x01:
                self.emit("NOP", off)
            elif op == 0x0C:                                  # br
                depth = r.u32()
                target, _, _ = self.branch_fields(depth, off)
                self.pop_vals(target.label_types, off)
                self.vals.extend(target.label_types)
                self.emit_branch("BR", depth, off)
                self.set_unreachable()
            elif op == 0x0D:                                  # br_if
                depth = r.u32()
                self.pop(I32, off)
                target, _, _ = self.branch_fields(depth, off)
                self.pop_vals(target.label_types, off)
                self.vals.extend(target.label_types)
                self.emit_branch("BR_IF", depth, off)
            elif op == 0x0E:                                  # br_table
                labels = [r.u32() for _ in range(r.u32())]
                default = r.u32()
                self.pop(I32, off)
                tgt, _, _ = self.branch_fields(default, off)
                arity = len(tgt.label_types)
                for d in labels:
                    t, _, _ = self.branch_fields(d, off)
                    if len(t.label_types) != arity:
                        raise self.err("type mismatch: br_table labels have different arities", off)
                    saved = list(self.vals)
                    self.pop_vals(t.label_types, off)
                    self.vals[:] = saved
                self.pop_vals(tgt.label_types, off)
                self.vals.extend(tgt.label_types)
                if self.live():
                    if len(labels) + 1 > 0xFFFF:
                        raise Unsupported("br_table with more than 65535 targets")
                    e.emit("BR_TABLE", off, b=len(labels))
                    for d in labels + [default]:
                        target, keep, drop = self.branch_fields(d, off)
                        if target.kind == "loop":
                            e.emit("BR", None, k=keep, a=drop, b=target.loop_pc)
                        else:
                            target.fixups.append(e.emit("BR", None, k=keep, a=drop, b=0))
                            target.targeted = True
                self.set_unreachable()
            elif op == 0x0F:                                  # return
                self.pop_vals(self.type.results, off)
                self.emit("RETURN", off, k=len(self.type.results))
                self.set_unreachable()
            elif op == 0x10:                                  # call
                f = r.u32()
                if f >= m.n_funcs:
                    raise self.err(f"unknown function {f}", off)
                t = m.func_type(f)
                self.pop_vals(t.params, off)
                if self.live():
                    if f < m.n_imported_funcs:
                        self.c.call_import(f, t, off, self.fidx)
                    else:
                        pc = e.emit("CALL", off, b=0)
                        self.c.call_fixups.append((pc, f))
                for t_ in t.results:
                    self.push(t_)
            elif op == 0x11:                                  # call_indirect
                ti = r.u32()
                tbl = r.u32()
                if m.table is None or tbl != 0:
                    raise self.err("call_indirect needs table 0", off)
                if ti >= len(m.types):
                    raise self.err(f"unknown type {ti}", off)
                self.pop(I32, off)
                t = m.types[ti]
                self.pop_vals(t.params, off)
                self.emit("CALL_INDIRECT", off, b=self.c.canon_type(t), a=0)
                for t_ in t.results:
                    self.push(t_)
            elif op in (0x12, 0x13):                          # return_call(_indirect)
                self.tail_call(op, r, off)
            elif op == 0x1A:                                  # drop
                self.pop(UNKNOWN, off)
                self.emit("DROP", off)
            elif op in (0x1B, 0x1C):                          # select, typed select
                want = UNKNOWN
                if op == 0x1C:
                    n = r.u32()
                    ts = [r.valtype() for _ in range(n)]
                    if n != 1:
                        raise self.err("typed select needs one type", off)
                    want = ts[0]
                self.pop(I32, off)
                t1 = self.pop(want, off)
                t2 = self.pop(want, off)
                if t1 is not UNKNOWN and t2 is not UNKNOWN and t1 != t2:
                    raise self.err("type mismatch in select", off)
                if op == 0x1B and FUNCREF in (t1, t2):
                    raise self.err("type mismatch: untyped select of references", off)
                self.push(t1 if t1 is not UNKNOWN else t2)
                self.emit("SELECT", off)
            elif op in (0x20, 0x21, 0x22):                    # local.get/set/tee
                idx = r.u32()
                if idx >= len(self.locals):
                    raise self.err(f"unknown local {idx}", off)
                t = self.locals[idx]
                if op != 0x20:
                    self.pop(t, off)
                if op != 0x21:
                    self.push(t)
                self.emit(("LOCAL_GET", "LOCAL_SET", "LOCAL_TEE")[op - 0x20], off, b=idx)
            elif op in (0x23, 0x24):                          # global.get/set
                idx = r.u32()
                if idx >= len(m.globals):
                    raise self.err(f"unknown global {idx}", off)
                g = m.globals[idx]
                if op == 0x23:
                    self.push(g.valtype)
                    self.emit("GLOBAL_GET", off, b=idx)
                else:
                    if not g.mutable:
                        raise self.err("global is immutable", off)
                    self.pop(g.valtype, off)
                    self.emit("GLOBAL_SET", off, b=idx)
            elif op in _MEM:                                  # loads and stores
                vt, natural = _MEM[op]
                align = r.u32()
                if align >= 64:
                    raise Unsupported("multi-memory memarg is not in profile v0")
                offset = r.u32()
                if m.memory is None:
                    raise self.err("memory instruction without a memory", off)
                if align > natural:
                    raise self.err("alignment must not be larger than natural", off)
                info = isa.OPS[_MEM_NAME[op]] if op in _MEM_NAME else isa.BY_WASM[op]
                if info.cls == isa.Cls.LOAD:
                    self.pop(I32, off)
                    self.push(vt)
                else:
                    self.pop(vt, off)
                    self.pop(I32, off)
                self.emit(info.name, off, a=align, b=offset)
            elif op in (0x3F, 0x40):                          # memory.size / memory.grow
                if r.byte() != 0:
                    raise Unsupported("memory index other than 0 (multi-memory)")
                if m.memory is None:
                    raise self.err("memory instruction without a memory", off)
                if op == 0x40:
                    self.pop(I32, off)
                self.push(I32)
                self.emit("MEMORY_SIZE" if op == 0x3F else "MEMORY_GROW", off)
            elif op == 0x41:
                v = r.s32()
                self.push(I32)
                self.emit("I32_CONST", off, b=v & 0xFFFF_FFFF)
            elif op == 0x42:
                v = r.s64()
                self.push(I64)
                self.emit("I64_CONST", off, imm64=v & 0xFFFF_FFFF_FFFF_FFFF)
            elif op in _T:
                pops, push = _T[op]
                self.pop_vals(pops, off)
                self.push(push)
                self.emit(isa.BY_WASM[op].name, off)
            elif op == 0x43:
                self.push(F32)
                self.emit("I32_CONST", off, b=int.from_bytes(r.bytes(4), "little"))
            elif op == 0x44:
                self.push(F64)
                self.emit("I64_CONST", off, imm64=int.from_bytes(r.bytes(8), "little"))
            elif op in _REINTERPRET:
                src, dst = _REINTERPRET[op]
                self.pop(src, off)
                self.push(dst)
            elif op in _SIGN_BIT and self.c.floats != "unit":
                pops, push = _FT[op]
                self.pop_vals(pops, off)
                self.push(push)
                name, k = _SIGN_BIT[op]
                if name.startswith("I32"):
                    self.emit("I32_CONST", off, b=k)
                else:
                    self.emit("I64_CONST", off, imm64=k)
                self.emit(name, off)
            elif op in _FT:
                self.float_op(op, off)
            elif op == 0xFC:
                sub = r.u32()
                if 0x100 + sub in _FT:
                    self.float_op(0x100 + sub, off)
                elif sub in (10, 11):                         # memory.copy / memory.fill
                    if sub == 10:
                        if r.byte() != 0 or r.byte() != 0:
                            raise Unsupported("memory index other than 0 (multi-memory)")
                    elif r.byte() != 0:
                        raise Unsupported("memory index other than 0 (multi-memory)")
                    if m.memory is None:
                        raise self.err("memory instruction without a memory", off)
                    self.pop_vals((I32, I32, I32), off)
                    self.bulk(sub, off)
                elif sub in (8, 9):                           # memory.init / data.drop
                    self.data_op(sub, r, off)
                elif 12 <= sub <= 17:                         # table.* / elem.drop
                    self.table_fc(sub, r, off)
                elif sub in FC_UNSUPPORTED:
                    raise Unsupported(f"function {self.fidx}, offset {off:#x}: "
                                      f"{FC_UNSUPPORTED[sub]} is not in profile v1")
                else:
                    raise self.err(f"unknown opcode 0xfc {sub}", off)
            elif op == 0xFE:                                  # threads (R2, D-075)
                self.atomic(r.u32(), r, off)
            elif op in (0x25, 0x26):                          # table.get / table.set
                self.table_index(r, off)
                if op == 0x25:
                    self.pop(I32, off)
                    self.table_call(BULK_TABLE_GET, 0, 1, 1, off)
                    self.push(FUNCREF)
                else:
                    self.pop_vals((I32, FUNCREF), off)
                    self.table_call(BULK_TABLE_SET, 0, 2, 0, off)
            elif op == 0xD0:                                  # ref.null
                ht = r.byte()
                if ht == 0x6F:
                    raise Unsupported(f"function {self.fidx}: externref is not in profile v1")
                if ht != 0x70:
                    raise self.err(f"bad heap type {ht:#x}", off)
                self.emit("I64_CONST", off, imm64=NULL_REF)
                self.push(FUNCREF)
            elif op == 0xD1:                                  # ref.is_null
                t = self.pop(UNKNOWN, off)
                if t is not UNKNOWN and t != FUNCREF:
                    raise self.err("type mismatch: ref.is_null of a number", off)
                self.emit("I64_CONST", off, imm64=NULL_REF)
                self.emit("I64_EQ", off)
                self.push(I32)
            elif op == 0xD2:                                  # ref.func
                f = r.u32()
                if f >= m.n_funcs:
                    raise self.err(f"unknown function {f}", off)
                if f not in m.refs:
                    raise self.err(f"undeclared function reference {f}", off)
                pc = self.emit("I64_CONST", off, imm64=0)
                if pc is not None:
                    self.c.ref_fixups.append((pc, f))
                self.push(FUNCREF)
            elif op in UNSUPPORTED_OPS:
                raise Unsupported(f"function {self.fidx}, offset {off:#x}: "
                                  f"{UNSUPPORTED_OPS[op]} is not in profile v0")
            else:
                raise self.err(f"unknown opcode {op:#04x}", off)

        if r.pos != self.body.end:
            raise self.err("function body has bytes after its final 'end'", r.pos)
        if self.n_hidden:
            n_locals += self.n_hidden
            if n_params + n_locals > MAX_LOCALS:
                raise Unsupported(f"function {self.fidx} has more than {MAX_LOCALS} locals")
            e.patch_b(entry, n_locals)
        return Func(self.fidx, entry, self.c.canon_type(self.type), n_params, n_locals,
                    len(self.type.results), self.max_stack)

    # -- profile v1 lowering ------------------------------------------------------
    def float_op(self, op: int, off: int) -> None:
        """A float operation: an instruction of the core's float unit (D-064), a call of
        the software one (D-108), or of the manager's float import (D-063)."""
        pops, push = _FT[op]
        self.pop_vals(pops, off)
        self.push(push)
        if self.c.floats == "unit":
            self.c.uses_unit |= self.live()
            self.emit(isa.BY_FLT_KEY[op].name, off)
            return
        if self.c.floats == "soft":
            if self.live():
                self.c.soft_fixups.append((self.emit("CALL", off, b=0), op))
            return
        self.max_stack = max(self.max_stack, len(self.vals) + len(pops))
        self.c.uses_float = True
        self.emit("I32_CONST", off, b=op)
        self.emit("HOSTCALL", off, b=FLOAT_IMPORT, a=len(pops) + 1, k=1)

    def tail_call(self, op: int, r: Reader, off: int) -> None:
        """return_call f / return_call_indirect t (D-068): RETURN_CALL and
        RETURN_CALL_INDIRECT reuse the frame (K = the argument count, at most 15). An
        import, or more arguments, become a call and a return: same results, but the
        frame stays until the callee returns."""
        m, e = self.m, self.e
        if op == 0x12:
            f = r.u32()
            if f >= m.n_funcs:
                raise self.err(f"unknown function {f}", off)
            t = m.func_type(f)
        else:
            ti, tbl = r.u32(), r.u32()
            if m.table is None or tbl != 0:
                raise self.err("return_call_indirect needs table 0", off)
            if ti >= len(m.types):
                raise self.err(f"unknown type {ti}", off)
            t = m.types[ti]
            self.pop(I32, off)
        if tuple(t.results) != tuple(self.type.results):
            raise self.err("type mismatch: tail call results differ from the function's", off)
        self.pop_vals(t.params, off)
        if self.live():
            n = len(t.params)
            k = len(t.results)
            if op == 0x12 and f < m.n_imported_funcs:
                self.c.call_import(f, t, off, self.fidx)
                e.emit("RETURN", off, k=k)
            elif op == 0x12 and n <= 15:
                self.c.call_fixups.append((e.emit("RETURN_CALL", off, k=n, b=0), f))
            elif op == 0x12:
                self.c.call_fixups.append((e.emit("CALL", off, b=0), f))
                e.emit("RETURN", off, k=k)
            elif n <= 15:
                e.emit("RETURN_CALL_INDIRECT", off, k=n, b=self.c.canon_type(t), a=0)
            else:
                e.emit("CALL_INDIRECT", off, b=self.c.canon_type(t), a=0)
                e.emit("RETURN", off, k=k)
        self.set_unreachable()

    def table_index(self, r: Reader, off: int) -> None:
        x = r.u32()
        if self.m.table is None or x != 0:
            raise self.err(f"unknown table {x}", off)

    def table_call(self, op: int, x: int, nargs: int, nres: int, off: int) -> None:
        """A table operation as a call of the manager's bulk import (D-068): the
        operands are on the stack (already popped by validation), then op and x."""
        if not self.live():
            return
        self.max_stack = max(self.max_stack, len(self.vals) + nargs + 2)
        self.c.uses_bulk = True
        self.emit("I32_CONST", off, b=op)
        self.emit("I32_CONST", off, b=x)
        self.emit("HOSTCALL", off, b=BULK_IMPORT, a=nargs + 2, k=nres)

    def table_fc(self, sub: int, r: Reader, off: int) -> None:
        """0xFC 12..17: table.init, elem.drop, table.copy, table.grow, table.size,
        table.fill (table 0)."""
        m = self.m
        if sub in (12, 13):
            x = r.u32()
            if x >= len(m.esegs):
                raise self.err(f"unknown element segment {x}", off)
            if sub == 12:
                self.table_index(r, off)
                self.pop_vals((I32, I32, I32), off)
                self.table_call(BULK_TABLE_INIT, x, 3, 0, off)
            else:
                self.table_call(BULK_ELEM_DROP, x, 0, 0, off)
        elif sub == 14:
            self.table_index(r, off)
            self.table_index(r, off)
            self.pop_vals((I32, I32, I32), off)
            self.table_call(BULK_TABLE_COPY, 0, 3, 0, off)
        elif sub == 15:
            self.table_index(r, off)
            self.pop_vals((FUNCREF, I32), off)
            self.table_call(BULK_TABLE_GROW, 0, 2, 1, off)
            self.push(I32)
        elif sub == 16:
            self.table_index(r, off)
            self.table_call(BULK_TABLE_SIZE, 0, 0, 1, off)
            self.push(I32)
        else:
            self.table_index(r, off)
            self.pop_vals((I32, FUNCREF, I32), off)
            self.table_call(BULK_TABLE_FILL, 0, 3, 0, off)

    def atomic(self, sub: int, r, off: int) -> None:
        """0xFE sub: atomic memory access, wait, notify, fence (threads, R2)."""
        m = self.c.m
        if sub == 3:                                          # atomic.fence
            if r.byte() != 0:
                raise self.err("atomic.fence: expected a zero byte", off)
            self.emit("ATOMIC_FENCE", off)
            return
        info = isa.BY_WASM.get(0xFE00 + sub)
        if info is None or info.cls not in (isa.Cls.ATOM, isa.Cls.RMW):
            raise self.err(f"unknown opcode 0xfe {sub}", off)
        align = r.u32()
        if align >= 64:
            raise Unsupported("multi-memory memarg is not in profile v0")
        offset = r.u32()
        if m.memory is None:
            raise self.err("unknown memory", off)
        if align != info.op & 3:
            raise self.err("atomic alignment must be natural", off)
        t = I64 if info.op >> 2 & 1 else I32
        kind = info.op >> 3
        if info.cls == isa.Cls.RMW:
            self.pop_vals((I32, t), off)
            self.push(t)
        elif kind == isa.ATOM_LOAD:
            self.pop(I32, off)
            self.push(t)
        elif kind == isa.ATOM_STORE:
            self.pop_vals((I32, t), off)
        elif kind == isa.ATOM_CMPXCHG:
            self.pop_vals((I32, t, t), off)
            self.push(t)
        elif kind == isa.ATOM_WAIT:
            self.pop_vals((I32, t, I64), off)
            self.push(I32)
            if not m.memory_shared:              # waiting on an unshared memory traps
                self.emit("UNREACHABLE", off)
                return
        elif kind == isa.ATOM_NOTIFY:
            self.pop_vals((I32, I32), off)
            self.push(I32)
        self.emit(info.name, off, a=align, b=offset)

    def data_op(self, sub: int, r: Reader, off: int) -> None:
        """memory.init x / data.drop x: a call of the manager's bulk import (D-068),
        which holds the segments; the operands go first, then the op and x."""
        m = self.c.m
        x = r.u32()
        if sub == 8 and r.byte() != 0:
            raise Unsupported("memory index other than 0 (multi-memory)")
        if m.data_count is None:
            raise self.err("data count section required", off)
        if x >= m.data_count:
            raise self.err(f"unknown data segment {x}", off)
        if sub == 8:
            if m.memory is None:
                raise self.err("memory instruction without a memory", off)
            self.pop_vals((I32, I32, I32), off)
        if not self.live():
            return
        n = 3 if sub == 8 else 0
        self.max_stack = max(self.max_stack, len(self.vals) + n + 2)
        self.c.uses_bulk = True
        self.emit("I32_CONST", off, b=BULK_MEMORY_INIT if sub == 8 else BULK_DATA_DROP)
        self.emit("I32_CONST", off, b=x)
        self.emit("HOSTCALL", off, b=BULK_IMPORT, a=n + 2, k=0)

    def bulk(self, sub: int, off: int) -> None:
        """memory.copy (10) / memory.fill (11) as a loop of core instructions, 8 bytes
        per iteration, then bytes. The whole range is checked first (Wasm 2.0)."""
        if not self.live():
            return
        e = self.e
        self.n_hidden = max(self.n_hidden, 3)
        self.max_stack = max(self.max_stack, len(self.vals) + 6)
        base = len(self.locals)
        D, S, N = base, base + 1, base + 2           # fill: S holds the value

        def em(name, **f):
            return e.emit(name, off, **f)

        def jump(name):                              # forward branch; patch later
            return em(name, b=0)

        def oob(a):                                  # trap unless a + N <= memory bytes
            em("LOCAL_GET", b=a)
            em("I64_EXTEND_I32_U")
            em("LOCAL_GET", b=N)
            em("I64_EXTEND_I32_U")
            em("I64_ADD")
            em("MEMORY_SIZE")
            em("I64_EXTEND_I32_U")
            em("I64_CONST", imm64=16)
            em("I64_SHL")
            em("I64_GT_U")
            ok = jump("BR_UNLESS")
            em("I32_CONST", b=0)
            em("I32_LOAD", a=0, b=0xFFFF_FFFF)       # always out of bounds: OOB_MEMORY
            em("DROP")
            e.patch_b(ok, e.pc)

        def step(loc, delta):                        # loc += delta (delta may be negative)
            em("LOCAL_GET", b=loc)
            em("I32_CONST", b=delta & 0xFFFF_FFFF)
            em("I32_ADD")
            em("LOCAL_SET", b=loc)

        def loop(width, backward):
            """while N >= width: move one unit; returns nothing."""
            top = e.pc
            em("LOCAL_GET", b=N)
            em("I32_CONST", b=width)
            em("I32_LT_U")
            out = jump("BR_IF")
            if backward:
                step(D, -width)
                if sub == 10:
                    step(S, -width)
            em("LOCAL_GET", b=D)
            if sub == 10:
                em("LOCAL_GET", b=S)
                em("I64_LOAD" if width == 8 else "I32_LOAD8_U", a=0, b=0)
            else:
                em("LOCAL_GET", b=S)
            em("I64_STORE" if width == 8 else "I32_STORE8", a=0, b=0)
            if not backward:
                step(D, width)
                if sub == 10:
                    step(S, width)
            step(N, -width)
            em("BR", b=top)
            e.patch_b(out, e.pc)

        em("LOCAL_SET", b=N)
        em("LOCAL_SET", b=S)
        em("LOCAL_SET", b=D)
        oob(D)
        if sub == 10:
            oob(S)
            em("LOCAL_GET", b=D)
            em("LOCAL_GET", b=S)
            em("I32_GT_U")
            bwd = jump("BR_IF")
            loop(8, False)
            loop(1, False)
            done = jump("BR")
            e.patch_b(bwd, e.pc)
            em("LOCAL_GET", b=D)                     # D += N, S += N
            em("LOCAL_GET", b=N)
            em("I32_ADD")
            em("LOCAL_SET", b=D)
            em("LOCAL_GET", b=S)
            em("LOCAL_GET", b=N)
            em("I32_ADD")
            em("LOCAL_SET", b=S)
            loop(8, True)
            loop(1, True)
            e.patch_b(done, e.pc)
        else:
            em("LOCAL_GET", b=S)                     # S = (value & 0xFF) * 0x0101...01
            em("I32_CONST", b=0xFF)
            em("I32_AND")
            em("I64_EXTEND_I32_U")
            em("I64_CONST", imm64=0x0101_0101_0101_0101)
            em("I64_MUL")
            em("LOCAL_SET", b=S)
            loop(8, False)
            loop(1, False)

    def blocktype(self, r: Reader) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """(params, results) of a block."""
        b = r.data[r.pos] if r.pos < r.end else None
        if b == 0x40:
            r.pos += 1
            return (), ()
        if b in VALTYPES:
            r.pos += 1
            return (), (VALTYPES[b],)
        if b in OTHER_VALTYPES:
            r.pos += 1
            raise Unsupported(f"block type {OTHER_VALTYPES[b]} is not in profile v0")
        idx = r.s33()
        if idx < 0 or idx >= len(self.m.types):
            raise InvalidModule(f"bad block type at offset {r.pos:#x}")
        t = self.m.types[idx]
        return t.params, t.results

    def end(self, off: int) -> bool:
        """Handle 'end'. Returns True at the end of the function."""
        e = self.e
        top = self.ctrls[-1]
        self.pop_vals(top.results, off)
        if len(self.vals) != top.height:
            raise self.err("type mismatch: values remaining at end of block", off)
        live_at_end = self.live()
        if top.kind == "if" and top.results != top.params:
            raise self.err("type mismatch: 'if' without 'else' must not produce values", off)

        if top.kind == "func":
            if live_at_end or top.targeted:
                pc = e.emit("RETURN", off, k=len(top.results))
                for fx in top.fixups:
                    e.patch_b(fx, pc)
            self.ctrls.pop()
            return True

        end_pc = e.pc
        for fx in top.fixups:
            e.patch_b(fx, end_pc)
        if top.else_fixup is not None:                 # 'if' without 'else'
            e.patch_b(top.else_fixup, end_pc)
        if top.kind == "loop":
            end_live = live_at_end
        elif top.kind == "if":
            end_live = live_at_end or top.if_live or top.targeted
        else:                                          # block, else
            end_live = live_at_end or top.targeted
        self.ctrls.pop()
        self.vals.extend(top.results)
        self.max_stack = max(self.max_stack, len(self.vals))
        if not end_live:
            # Nothing reaches the code after this 'end': it is dead until the parent ends.
            self.ctrls[-1].dead_entry = True
        return False


class Converter:
    def __init__(self, data: bytes, debug: bool = False, permissive: bool = False,
                 floats: str = "unit", natives: dict[int, tuple[str, int]] | None = None,
                 guards: dict[int, int] | None = None):
        # guards: import index -> the function every other one calls in its place (it
        # calls the import and checks what comes back, compose.py)
        # floats: "unit", the core's (D-064); "soft", routines added to the program (D-108);
        # "host", the manager's (D-063)
        assert floats in FLOATS, floats
        self.data = data
        self.floats = floats
        self.permissive = permissive
        self.m = parse(data, permissive)
        self.natives = self.native_globals(natives or {})
        self.guards = guards or {}
        self.e = Emitter()
        self.debug = debug
        self.type_ids: dict[tuple, int] = {}
        self.types: list[FuncType] = []
        self.call_fixups: list[tuple[int, int]] = []
        self.ref_fixups: list[tuple[int, int]] = []      # I64_CONST pc of ref.func, f
        self.uses_float = False      # the manager's
        self.uses_unit = False
        self.soft_fixups: list[tuple[int, int]] = []     # CALL pc, the float operation
        self.uses_bulk = False

    def native_globals(self, natives: dict[int, tuple[str, int]]) -> dict[int, tuple[str, int]]:
        """Imports that need no host (R3 step C): `context.get` and `context.set` of a
        slot of the task's storage become reads and writes of a global added for the
        slot. import index -> (GLOBAL_GET | GLOBAL_SET, the global)."""
        m, out, slots = self.m, {}, {}
        for i, (kind, slot) in sorted(natives.items()):
            t = m.func_type(i)
            ps, rs = tuple(t.params), tuple(t.results)
            vt = (rs if kind == "context.get" else ps or (None,))[0]
            if (ps, rs) != (((), (vt,)) if kind == "context.get" else ((vt,), ())) or vt not in (I32, I64):
                raise InvalidModule(f"{kind}'s type")
            if slot not in slots:
                slots[slot] = len(m.globals), vt
                m.globals.append(Global(vt, True, 0))
            g, was = slots[slot]
            if was != vt:
                raise Unsupported(f"context slot {slot} with two types")
            out[i] = ("GLOBAL_GET" if kind == "context.get" else "GLOBAL_SET"), g
        return out

    def call_import(self, i: int, t: FuncType, off: int | None, by: int | None = None) -> None:
        """A call of import i, its arguments on the stack, in function `by`."""
        n, k = len(t.params), len(t.results)
        if self.guards.get(i, by) != by:
            pc = self.e.emit("CALL", off, b=0)
            self.call_fixups.append((pc, self.guards[i]))
        elif i in self.natives:
            self.e.emit(self.natives[i][0], off, b=self.natives[i][1])
        elif i < MORE_IMPORT:
            self.e.emit("HOSTCALL", off, b=i, a=n, k=k)
        else:                                 # beyond the core's capability bits
            self.e.emit("I32_CONST", off, b=i)
            self.e.emit("HOSTCALL", off, b=MORE_IMPORT, a=n + 1, k=k)

    def add_softfloat(self, img: Image) -> None:
        """The software float routines the program calls (D-108), behind its own
        functions and numbered after them."""
        e, at = self.e, {}
        for pc, op in self.soft_fixups:
            if op not in at:
                lib = SoftFloat(self)
                n = len(e.pcmap)
                f = lib.routine(op)
                # (a routine's instructions are nowhere in the program's Wasm)
                for k in list(e.pcmap)[n:]:
                    del e.pcmap[k]
                f.wasm_index += self.m.n_funcs
                img.funcs.append(f)
                at[op] = f.entry_pc
            e.patch_b(pc, at[op])

    def canon_type(self, t: FuncType) -> int:
        key = (t.params, t.results)
        if key not in self.type_ids:
            self.type_ids[key] = len(self.types)
            self.types.append(FuncType(t.params, t.results))
        return self.type_ids[key]

    def run(self) -> Image:
        m, e = self.m, self.e
        img = Image()

        # Import stubs, for imports reachable through tables, exports or start.
        needed = set(m.refs)          # elements (any mode), exports, ref.func in globals
        if m.start is not None:
            needed.add(m.start)
        for i, (mod, nm, ti) in enumerate(m.imports):
            t = m.types[ti]
            imp = Import(i, self.canon_type(t), mod, nm)
            if i in needed:
                # After ENTER the arguments are the stub's locals: push them back.
                imp.stub_pc = e.emit("ENTER", None, a=len(t.params), b=0, k=len(t.results))
                for j in range(len(t.params)):
                    e.emit("LOCAL_GET", None, b=j)
                self.call_import(i, t, None)
                e.emit("RETURN", None, k=len(t.results))
            img.imports.append(imp)

        stub_pcs: set[int] = set()
        for i, body in enumerate(m.bodies):
            fidx = m.n_imported_funcs + i
            fc = FuncConverter(self, fidx, body)
            mark = (len(e.code), dict(e.pcmap), len(self.call_fixups), len(self.ref_fixups), len(self.soft_fixups))
            try:
                img.funcs.append(fc.run())
            except Unsupported:
                if not self.permissive:
                    raise
                # Test mode: replace the function by a stub that traps if it is ever run.
                del e.code[mark[0]:]
                e.pcmap = mark[1]
                del self.call_fixups[mark[2]:]
                del self.ref_fixups[mark[3]:]
                del self.soft_fixups[mark[4]:]
                t = m.func_type(fidx)
                pc = e.emit("ENTER", body.offset, a=len(t.params), b=0,
                            k=min(len(t.results), 15))
                stub_pcs.add(e.emit("UNREACHABLE", body.offset))
                img.funcs.append(Func(fidx, pc, self.canon_type(t), len(t.params), 0,
                                      len(t.results), 0))

        self.add_softfloat(img)

        if self.uses_float:
            img.imports.append(Import(FLOAT_IMPORT, self.canon_type(FuncType((), (I64,))),
                                      FLOAT_MODULE, FLOAT_NAME))

        if self.uses_bulk:
            img.imports.append(Import(BULK_IMPORT, self.canon_type(FuncType((), ())),
                                      FLOAT_MODULE, BULK_NAME))
            img.segs = list(m.segs)

        entry = {f.wasm_index: f.entry_pc for f in img.funcs}
        for pc, f in self.call_fixups:
            e.patch_b(pc, entry[f])

        def ent(f: int | None) -> tuple[int, int]:
            """A table entry, and a funcref value split in two: (entry pc, type id)."""
            if f is None:
                return NULL_PC, NULL_TYPE
            pc = entry[f] if f in entry else img.imports[f].stub_pc
            return pc, self.canon_type(m.func_type(f))

        def ref(f: int) -> int:
            pc, tid = ent(f)
            return pc | tid << 32
        for pc, f in self.ref_fixups:
            e.patch_imm64(pc, ref(f))
        for g in m.globals:
            if g.init >= REF_FUNC:
                g.init = ref(g.init - REF_FUNC)
        if self.uses_bulk:
            img.esegs = [[ent(f) for f in es] for es in m.esegs]

        # Table: starts all-null; active element segments are applied by the manager at
        # instantiation (bounds-checked there, as Wasm 2.0 requires), before data segments.
        if m.table is not None:
            img.table_size, img.table_max = m.table
        for off, fs in m.elems:
            img.elems.append(ElemSegment(off, [ent(f) for f in fs]))

        img.code = bytes(e.code)
        img.pcmap = e.pcmap
        img.types = self.types
        img.memory = m.memory
        img.memory_shared, img.memory_import = m.memory_shared, m.memory_import
        img.globals = m.globals
        img.data = [DataSegment(off, d) for off, d in m.datas]
        img.exports = m.exports
        img.start = m.start
        img.custom = [(n, d) for n, d in m.custom if n.startswith(".debug") or n == "name"]
        img.flags = (FLAG_DEBUG if self.debug else 0) | (FLAG_FLOAT_UNIT if self.uses_unit else 0)
        if self.permissive:
            img.stub_pcs = stub_pcs
        return img


class SoftFloat(Converter):
    """softfloat.wasm (sw/softfloat), its routines converted into another program's code.
    They call nothing but two imports that stand for traps, and use no memory."""
    _module: Module | None = None
    _data = b""

    def __init__(self, into: Converter):
        cls = SoftFloat
        if cls._module is None:
            cls._data = (Path(__file__).parent / "softfloat.wasm").read_bytes()
            cls._module = parse(cls._data)
        self.data, self.m, self.e = cls._data, cls._module, into.e
        self.floats, self.permissive, self.natives, self.guards = "unit", False, {}, {}
        self.call_fixups, self.ref_fixups = [], []
        self.canon_type = into.canon_type

    def routine(self, op: int) -> Func:
        i = next(x.index for x in self.m.exports if x.name == f"op_{op:02x}")
        f = FuncConverter(self, i, self.m.bodies[i - self.m.n_imported_funcs]).run()
        assert not self.call_fixups, op
        return f

    def call_import(self, i: int, t: FuncType, off: int | None, by: int | None = None) -> None:
        if self.m.imports[i][1] == "nan":
            self.e.emit("UNREACHABLE", off, b=1)            # BAD_CONVERSION
        else:                                               # INT_OVERFLOW, as INT_MIN / -1
            self.e.emit("I32_CONST", off, b=1 << 31)
            self.e.emit("I32_CONST", off, b=0xFFFF_FFFF)
            self.e.emit("I32_DIV_S", off)


def convert(data: bytes, debug: bool = False, permissive: bool = False,
            floats: str = "unit") -> Image:
    """Convert a module. permissive=True is for tests only: functions that use
    unsupported features become stubs whose UNREACHABLE addresses are listed in
    image.stub_pcs, so a test can tell "reached a stub" from a genuine trap.
    floats: how float operations run (FLOATS): on the core's float unit (D-064), in
    software for a core without it (D-108), or in the manager (D-063, tests only).

    A WASI 0.2 program (a component, R3, D-096) converts as its program module, the
    image marked with a "wpu:component" section (image.Component)."""
    from . import component
    if component.is_component(data):
        prog = component.unpack(data)
        img = Converter(prog.main, debug, permissive, floats).run()
        img.component = Component(prog.run, prog.realloc)
        return img
    return Converter(data, debug, permissive, floats).run()
