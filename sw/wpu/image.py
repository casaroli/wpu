"""The WPU image: what the converter produces and the manager loads (converter.md §4).

Binary layout, little-endian:
    header:  magic b"WPUI", u16 format_version, u16 flags, u32 converter_version,
             u32 n_sections
    section: u32 id, u32 payload_length, payload
Unknown section ids are skipped, so newer converters stay loadable.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field

MAGIC = b"WPUI"
FORMAT_VERSION = 1
CONVERTER_VERSION = 1

FLAG_COMPACT = 1 << 0     # image uses compact (32-bit) forms
FLAG_DEBUG = 1 << 1       # debug build: full forms only, no fusion (D-022)

NULL_PC = 0xFFFF_FFFF
NULL_TYPE = 0xFFFF

I32, I64, F32, F64 = 0x7F, 0x7E, 0x7D, 0x7C
FUNCREF = 0x70           # a 64-bit slot holding a table entry: entry pc | type id << 32
VALTYPE_NAME = {I32: "i32", I64: "i64", F32: "f32", F64: "f64", FUNCREF: "funcref"}
NULL_REF = NULL_PC | NULL_TYPE << 32     # ref.null func, and an empty table entry

# Image flags: debug information; float instructions, for a core with the float unit
FLAG_DEBUG, FLAG_FLOAT_UNIT = 0x2, 0x4

# Floats emulated by the host (D-063): the converter turns every float operation into a
# call of this internal import, which the manager binds itself.
FLOAT_MODULE, FLOAT_NAME = "wpu:internal", "float"
FLOAT_IMPORT = 63              # its host-call index (the last capability bit)
# Bulk memory that needs the module's segments (memory.init, data.drop; D-068): the
# converter calls this internal import, which the manager computes from the image.
BULK_MODULE, BULK_NAME = "wpu:internal", "bulk"
BULK_IMPORT = 62
# The core has 64 capability bits: imports from the 62nd on are called through this
# host-call index, the import's own as the last argument; the manager checks that.
MORE_IMPORT = 61
# The op, after the operands (then the segment or table index): the Wasm opcode, 0xFC n
# for the bulk ones. table.get/set/size/grow/fill, table.init, table.copy, elem.drop:
# table 0 only; the ones that produce a value return one result (a 64-bit slot).
BULK_MEMORY_INIT, BULK_DATA_DROP = 8, 9
BULK_TABLE_INIT, BULK_ELEM_DROP, BULK_TABLE_COPY = 12, 13, 14
BULK_TABLE_GROW, BULK_TABLE_SIZE, BULK_TABLE_FILL = 15, 16, 17
BULK_TABLE_GET, BULK_TABLE_SET = 0x25, 0x26



def uses_internal(img: "Image", name: str) -> bool:
    """The image calls the manager's internal import `name` ("float" or "bulk")."""
    return any(im.module == FLOAT_MODULE and im.name == name for im in img.imports)


def vmask(t: int) -> int:
    """Bit mask of a value of type t in a 64-bit stack slot."""
    return 0xFFFF_FFFF if t in (I32, F32) else 0xFFFF_FFFF_FFFF_FFFF

(S_CODE, S_TYPES, S_FUNCS, S_IMPORTS, S_TABLE, S_MEMORY, S_GLOBALS, S_DATA,
 S_EXPORTS, S_START, S_PCMAP, S_CUSTOM, S_ELEMS, S_SEGS, S_ESEGS, S_COMPONENT) = range(1, 17)


@dataclass
class Component:
    """A WASI 0.2 program (R3, D-096): the image is its program module. `run` is the
    export behind wasi:cli/run's run, `realloc` the cabi_realloc the managers call to
    put a returned list or string in the program's memory (D-095)."""
    run: str
    realloc: str | None


@dataclass
class FuncType:
    params: tuple[int, ...]
    results: tuple[int, ...]

    def __str__(self):
        p = " ".join(VALTYPE_NAME[t] for t in self.params)
        r = " ".join(VALTYPE_NAME[t] for t in self.results)
        return f"({p}) -> ({r})"


@dataclass
class Func:
    wasm_index: int        # function index in the Wasm module (imports first)
    entry_pc: int          # address of its ENTER instruction
    type_id: int
    n_params: int
    n_locals: int          # declared locals, excluding parameters
    n_results: int
    max_stack: int         # operand-stack high-water mark from validation (informational)


@dataclass
class Import:
    wasm_index: int
    type_id: int
    module: str
    name: str
    stub_pc: int = NULL_PC   # ENTER/HOSTCALL/RETURN stub, used by tables and exports


@dataclass
class Global:
    valtype: int
    mutable: bool
    init: int              # stored as an unsigned 64-bit pattern


@dataclass
class DataSegment:
    offset: int
    data: bytes


@dataclass
class ElemSegment:
    """Active element segment: table[offset + i] = entries[i] at instantiation.
    An entry is (entry_pc, type_id), or (NULL_PC, NULL_TYPE) for a null reference."""
    offset: int
    entries: list[tuple[int, int]]


@dataclass
class Export:
    name: str
    kind: int              # 0 func, 1 table, 2 memory, 3 global (Wasm export kinds)
    index: int


@dataclass
class Image:
    code: bytes = b""
    types: list[FuncType] = field(default_factory=list)
    funcs: list[Func] = field(default_factory=list)
    imports: list[Import] = field(default_factory=list)
    table_size: int | None = None                                # None: no table
    table_max: int | None = None
    elems: list[ElemSegment] = field(default_factory=list)       # applied at instantiation
    memory: tuple[int, int | None] | None = None                 # (min pages, max pages)
    memory_shared: bool = False                 # a shared memory (threads, R2)
    memory_import: tuple[str, str] | None = None   # the memory is imported: (module, name)
    globals: list[Global] = field(default_factory=list)
    data: list[DataSegment] = field(default_factory=list)
    # every data segment by Wasm index, for memory.init; active segments are empty here
    # (Wasm drops them at instantiation). Only kept when the module uses memory.init.
    segs: list[bytes] = field(default_factory=list)
    # every element segment by Wasm index, for table.init: (entry pc, type id) per
    # entry; active and declarative ones are empty (dropped at instantiation)
    esegs: list[list[tuple[int, int]]] = field(default_factory=list)
    exports: list[Export] = field(default_factory=list)
    start: int | None = None                                     # Wasm function index
    pcmap: dict[int, int] = field(default_factory=dict)          # pc -> Wasm byte offset
    custom: list[tuple[str, bytes]] = field(default_factory=list)
    flags: int = 0
    component: Component | None = None          # a WASI 0.2 program (R3)
    stub_pcs: set[int] = field(default_factory=set)  # permissive (test) mode only; not serialized

    # -- lookups used by the manager --------------------------------------------
    def func_by_wasm_index(self, idx: int) -> Func | Import:
        for f in self.imports:
            if f.wasm_index == idx and f.module != FLOAT_MODULE:   # (internal imports)
                return f
        for f in self.funcs:
            if f.wasm_index == idx:
                return f
        raise KeyError(idx)

    def export(self, name: str) -> Export:
        for e in self.exports:
            if e.name == name:
                return e
        raise KeyError(name)

    # -- serialization ---------------------------------------------------------
    def to_bytes(self) -> bytes:
        secs: list[tuple[int, bytes]] = [(S_CODE, self.code)]
        w = _W()
        w.u32(len(self.types))
        for t in self.types:
            w.u16(len(t.params)); w.u16(len(t.results))
            w.raw(bytes(t.params)); w.raw(bytes(t.results))
        secs.append((S_TYPES, w.get()))
        w = _W()
        w.u32(len(self.funcs))
        for f in self.funcs:
            w.u32(f.wasm_index); w.u32(f.entry_pc); w.u16(f.type_id)
            w.u16(f.n_params); w.u32(f.n_locals); w.u16(f.n_results); w.u32(f.max_stack)
        secs.append((S_FUNCS, w.get()))
        w = _W()
        w.u32(len(self.imports))
        for im in self.imports:
            w.u32(im.wasm_index); w.u16(im.type_id); w.u32(im.stub_pc)
            w.str(im.module); w.str(im.name)
        secs.append((S_IMPORTS, w.get()))
        if self.table_size is not None:
            w = _W()
            w.u32(self.table_size); w.u32(NULL_PC if self.table_max is None else self.table_max)
            secs.append((S_TABLE, w.get()))
        w = _W()
        w.u32(len(self.elems))
        for seg in self.elems:
            w.u32(seg.offset); w.u32(len(seg.entries))
            for pc, tid in seg.entries:
                w.u32(pc); w.u16(tid)
        secs.append((S_ELEMS, w.get()))
        if self.memory is not None:
            w = _W()
            w.u32(self.memory[0]); w.u32(NULL_PC if self.memory[1] is None else self.memory[1])
            if self.memory_shared or self.memory_import:     # R2; older readers skip it
                w.u8(int(self.memory_shared))
                mod, nm = self.memory_import or ("", "")
                w.str(mod); w.str(nm)
            secs.append((S_MEMORY, w.get()))
        w = _W()
        w.u32(len(self.globals))
        for g in self.globals:
            w.u8(g.valtype); w.u8(int(g.mutable)); w.u64(g.init)
        secs.append((S_GLOBALS, w.get()))
        w = _W()
        w.u32(len(self.data))
        for d in self.data:
            w.u32(d.offset); w.u32(len(d.data)); w.raw(d.data)
        secs.append((S_DATA, w.get()))
        if self.segs:
            w = _W()
            w.u32(len(self.segs))
            for d in self.segs:
                w.u32(len(d)); w.raw(d)
            secs.append((S_SEGS, w.get()))
        if self.esegs:
            w = _W()
            w.u32(len(self.esegs))
            for es in self.esegs:
                w.u32(len(es))
                for pc, tid in es:
                    w.u32(pc); w.u16(tid)
            secs.append((S_ESEGS, w.get()))
        w = _W()
        w.u32(len(self.exports))
        for e in self.exports:
            w.u8(e.kind); w.u32(e.index); w.str(e.name)
        secs.append((S_EXPORTS, w.get()))
        if self.start is not None:
            secs.append((S_START, struct.pack("<I", self.start)))
        w = _W()
        w.u32(len(self.pcmap))
        for pc, off in sorted(self.pcmap.items()):
            w.u32(pc); w.u32(off)
        secs.append((S_PCMAP, w.get()))
        for name, payload in self.custom:
            w = _W()
            w.str(name); w.raw(payload)
            secs.append((S_CUSTOM, w.get()))
        if self.component is not None:
            w = _W()
            w.str(self.component.run); w.str(self.component.realloc or "")
            secs.append((S_COMPONENT, w.get()))

        out = io.BytesIO()
        out.write(MAGIC)
        out.write(struct.pack("<HHII", FORMAT_VERSION, self.flags, CONVERTER_VERSION, len(secs)))
        for sid, payload in secs:
            out.write(struct.pack("<II", sid, len(payload)))
            out.write(payload)
        return out.getvalue()

    @classmethod
    def from_bytes(cls, data: bytes) -> "Image":
        r = _R(data)
        if r.raw(4) != MAGIC:
            raise ValueError("not a WPU image (bad magic)")
        ver, flags, _conv, nsec = struct.unpack("<HHII", r.raw(12))
        if ver != FORMAT_VERSION:
            raise ValueError(f"unsupported image format version {ver}")
        img = cls(flags=flags)
        for _ in range(nsec):
            sid, n = r.u32(), r.u32()
            s = _R(r.raw(n))
            if sid == S_CODE:
                img.code = s.data
            elif sid == S_TYPES:
                for _ in range(s.u32()):
                    np_, nr = s.u16(), s.u16()
                    img.types.append(FuncType(tuple(s.raw(np_)), tuple(s.raw(nr))))
            elif sid == S_FUNCS:
                for _ in range(s.u32()):
                    img.funcs.append(Func(s.u32(), s.u32(), s.u16(), s.u16(), s.u32(),
                                          s.u16(), s.u32()))
            elif sid == S_IMPORTS:
                for _ in range(s.u32()):
                    wi, tid, stub = s.u32(), s.u16(), s.u32()
                    img.imports.append(Import(wi, tid, s.str(), s.str(), stub))
            elif sid == S_TABLE:
                img.table_size, mx = s.u32(), s.u32()
                img.table_max = None if mx == NULL_PC else mx
            elif sid == S_ELEMS:
                for _ in range(s.u32()):
                    off, n = s.u32(), s.u32()
                    img.elems.append(ElemSegment(off, [(s.u32(), s.u16()) for _ in range(n)]))
            elif sid == S_MEMORY:
                mn, mx = s.u32(), s.u32()
                img.memory = (mn, None if mx == NULL_PC else mx)
                if s.pos < len(s.data):                      # R2: shared, imported
                    img.memory_shared = bool(s.u8())
                    mod, nm = s.str(), s.str()
                    img.memory_import = (mod, nm) if mod or nm else None
            elif sid == S_GLOBALS:
                for _ in range(s.u32()):
                    img.globals.append(Global(s.u8(), bool(s.u8()), s.u64()))
            elif sid == S_DATA:
                for _ in range(s.u32()):
                    off, ln = s.u32(), s.u32()
                    img.data.append(DataSegment(off, s.raw(ln)))
            elif sid == S_SEGS:
                for _ in range(s.u32()):
                    img.segs.append(s.raw(s.u32()))
            elif sid == S_ESEGS:
                for _ in range(s.u32()):
                    img.esegs.append([(s.u32(), s.u16()) for _ in range(s.u32())])
            elif sid == S_EXPORTS:
                for _ in range(s.u32()):
                    kind, idx = s.u8(), s.u32()
                    img.exports.append(Export(s.str(), kind, idx))
            elif sid == S_START:
                img.start = s.u32()
            elif sid == S_PCMAP:
                for _ in range(s.u32()):
                    pc = s.u32()
                    img.pcmap[pc] = s.u32()
            elif sid == S_CUSTOM:
                name = s.str()
                img.custom.append((name, s.data[s.pos:]))
            elif sid == S_COMPONENT:
                run = s.str()
                img.component = Component(run, s.str() or None)
        return img


class _W:
    def __init__(self):
        self.b = io.BytesIO()

    def u8(self, v): self.b.write(struct.pack("<B", v))
    def u16(self, v): self.b.write(struct.pack("<H", v))
    def u32(self, v): self.b.write(struct.pack("<I", v))
    def u64(self, v): self.b.write(struct.pack("<Q", v))
    def raw(self, v): self.b.write(v)

    def str(self, v):
        e = v.encode()
        self.u32(len(e)); self.raw(e)

    def get(self):
        return self.b.getvalue()


class _R:
    def __init__(self, data: bytes):
        self.data, self.pos = bytes(data), 0

    def raw(self, n):
        if self.pos + n > len(self.data):
            raise ValueError("truncated WPU image")
        v = self.data[self.pos:self.pos + n]
        self.pos += n
        return v

    def u8(self): return self.raw(1)[0]
    def u16(self): return struct.unpack("<H", self.raw(2))[0]
    def u32(self): return struct.unpack("<I", self.raw(4))[0]
    def u64(self): return struct.unpack("<Q", self.raw(8))[0]
    def str(self): return self.raw(self.u32()).decode()
