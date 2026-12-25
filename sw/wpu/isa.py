"""WPU instruction set: encodings, opcode map and trap codes (D-013).

This module is the single source of truth. The converter, the reference model,
the disassembler and (later) the generated SystemVerilog package all use it.
See docs/isa.md for the prose description.

Full form (64 bits, little-endian; word 0 = bits 31:0):

    63           32 31        16 15  12 11     6 5     2 1  0
    +--------------+------------+------+--------+-------+----+
    |      B       |     A      |  K   |   op   | class | 10 |
    +--------------+------------+------+--------+-------+----+

    len    [1:0]   length code: size = 16 << len bytes
                   00 = 16-bit (reserved), 01 = 32-bit compact (reserved for M5),
                   10 = 64-bit full form, 11 = 128-bit full form (I64_CONST)
    class  [5:2]   functional unit
    op     [11:6]  operation within the unit
    K      [15:12] small count: branch/return "keep" (result arity), host-call results
    A      [31:16] 16-bit field: branch "drop" count, host-call/enter parameter count
    B      [63:32] 32-bit field: immediate, index, offset or code address

128-bit form (I64_CONST only): bits [63:0] as above with A = K = B = 0,
bits [127:64] = the 64-bit immediate.

Code addresses (PC) are byte offsets from the start of the context's code
region. Instructions are 4-byte aligned. Unused fields are written as zero by
the converter and ignored by the hardware.
"""

from __future__ import annotations

import enum
import struct
from dataclasses import dataclass

LEN_16, LEN_32, LEN_64, LEN_128 = 0, 1, 2, 3
INSN_ALIGN = 4


class Cls(enum.IntEnum):
    CTRL = 0     # control flow, calls, stack manipulation, memory size/grow
    VAR = 1      # locals, globals, constants
    LOAD = 2
    STORE = 3
    CMP = 4      # integer comparisons (op bit 5 = 64-bit)
    ALU = 5      # integer arithmetic/logic (op bit 5 = 64-bit)
    CONV = 6     # integer width conversions and sign extension
    FLT = 7      # float arithmetic and comparisons (op bit 5 = f64), D-064
    FCV = 8      # float conversions (trapping and saturating), D-064
    ATOM = 9     # atomic loads/stores, cmpxchg, wait, notify, fence (R2, D-075)
    RMW = 10     # atomic read-modify-write (R2, D-075)
    BLK = 11     # blocks of linear memory: copy and fill (VERSION 15, D-106)
    # 12..15 reserved: fused operations, extensions


class Trap(enum.IntEnum):
    NONE = 0
    UNREACHABLE = 1
    DIV_ZERO = 2
    INT_OVERFLOW = 3
    BAD_CONVERSION = 4      # float -> int of a NaN
    OOB_MEMORY = 5
    INDIRECT_OOB = 6        # call_indirect index >= table length
    INDIRECT_NULL = 7       # call_indirect to an uninitialized table entry
    INDIRECT_TYPE = 8       # call_indirect signature mismatch
    STACK_OVERFLOW = 9
    STACK_UNDERFLOW = 10    # pop below the current frame's operand area
    LOCAL_OOB = 11
    GLOBAL_OOB = 12
    BAD_CALL_TARGET = 13    # call/call_indirect target is not an ENTER instruction
    CALL_DEPTH = 14
    FUEL = 15
    IMPORT_DENIED = 16
    CODE_OOB = 17           # fetch outside the code region, or misaligned
    ILLEGAL_OP = 18
    UNALIGNED_ATOMIC = 19   # an atomic access that is not naturally aligned (R2)


@dataclass(frozen=True)
class OpInfo:
    name: str
    cls: Cls
    op: int
    wasm: int | None          # Wasm opcode it comes from (None: WPU-only)
    fields: str = ""          # which of K/A/B carry meaning, for the disassembler
    pops: int = 0             # operand-stack effect (-1 = variable)
    pushes: int = 0

    @property
    def code(self) -> int:
        """10-bit opcode = {op, class}, i.e. instruction bits [11:2]."""
        return (self.op << 4) | int(self.cls)

    @property
    def length(self) -> int:
        return 16 if self.name == "I64_CONST" else 8


OPS: dict[str, OpInfo] = {}
BY_CODE: dict[int, OpInfo] = {}
BY_WASM: dict[int, OpInfo] = {}


def _op(name, cls, op, wasm=None, fields="", pops=0, pushes=0):
    info = OpInfo(name, cls, op, wasm, fields, pops, pushes)
    assert name not in OPS and info.code not in BY_CODE, name
    assert 0 <= op < 64
    OPS[name] = info
    BY_CODE[info.code] = info
    if wasm is not None:
        BY_WASM[wasm] = info
    return info


# --- CTRL ---------------------------------------------------------------------
_op("NOP", Cls.CTRL, 0, 0x01)
_op("UNREACHABLE", Cls.CTRL, 1, 0x00)
_op("BR", Cls.CTRL, 2, None, "KAB")                # B=target K=keep A=drop
_op("BR_IF", Cls.CTRL, 3, None, "KAB", pops=1)     # pop c; if c != 0: branch
_op("BR_UNLESS", Cls.CTRL, 4, None, "KAB", pops=1)  # pop c; if c == 0: branch
_op("BR_TABLE", Cls.CTRL, 5, 0x0E, "B", pops=1)    # B=n; n+1 BR-format entries follow
_op("RETURN", Cls.CTRL, 6, 0x0F, "K", pops=-1)     # K=result count
_op("CALL", Cls.CTRL, 7, 0x10, "B", pops=-1, pushes=-1)          # B=entry pc
_op("CALL_INDIRECT", Cls.CTRL, 8, 0x11, "AB", pops=-1, pushes=-1)  # B=type id A=table
_op("HOSTCALL", Cls.CTRL, 9, None, "KAB", pops=-1, pushes=-1)    # B=import K=results A=params
_op("ENTER", Cls.CTRL, 10, None, "KAB")            # function entry: A=params B=locals K=results
_op("BRK", Cls.CTRL, 11, None, "B")                # software breakpoint (debugging.md)
_op("DROP", Cls.CTRL, 12, 0x1A, pops=1)
_op("SELECT", Cls.CTRL, 13, 0x1B, pops=3, pushes=1)
_op("MEMORY_SIZE", Cls.CTRL, 14, 0x3F, "A", pushes=1)
_op("MEMORY_GROW", Cls.CTRL, 15, 0x40, "A", pops=1, pushes=1)
# tail calls (D-068): move the K arguments to the frame base (as RETURN moves results),
# then enter the target like CALL but in the current frame: no call-stack push
_op("RETURN_CALL", Cls.CTRL, 16, 0x12, "KB", pops=-1, pushes=-1)           # B=entry pc K=params
_op("RETURN_CALL_INDIRECT", Cls.CTRL, 17, 0x13, "KAB", pops=-1, pushes=-1)  # B=type K=params A=table

# --- VAR ----------------------------------------------------------------------
_op("LOCAL_GET", Cls.VAR, 0, 0x20, "B", pushes=1)
_op("LOCAL_SET", Cls.VAR, 1, 0x21, "B", pops=1)
_op("LOCAL_TEE", Cls.VAR, 2, 0x22, "B", pops=1, pushes=1)
_op("GLOBAL_GET", Cls.VAR, 3, 0x23, "B", pushes=1)
_op("GLOBAL_SET", Cls.VAR, 4, 0x24, "B", pops=1)
_op("I32_CONST", Cls.VAR, 5, 0x41, "B", pushes=1)
_op("I64_CONST", Cls.VAR, 6, 0x42, "I", pushes=1)  # 128-bit form

# --- LOAD: op = {i64 result[3], signed[2], log2 size[1:0]} ---------------------
for _name, _wasm, _i64, _sgn, _sz in (
        ("I32_LOAD", 0x28, 0, 0, 2), ("I64_LOAD", 0x29, 1, 0, 3),
        ("I32_LOAD8_S", 0x2C, 0, 1, 0), ("I32_LOAD8_U", 0x2D, 0, 0, 0),
        ("I32_LOAD16_S", 0x2E, 0, 1, 1), ("I32_LOAD16_U", 0x2F, 0, 0, 1),
        ("I64_LOAD8_S", 0x30, 1, 1, 0), ("I64_LOAD8_U", 0x31, 1, 0, 0),
        ("I64_LOAD16_S", 0x32, 1, 1, 1), ("I64_LOAD16_U", 0x33, 1, 0, 1),
        ("I64_LOAD32_S", 0x34, 1, 1, 2), ("I64_LOAD32_U", 0x35, 1, 0, 2)):
    _op(_name, Cls.LOAD, (_i64 << 3) | (_sgn << 2) | _sz, _wasm, "AB", pops=1, pushes=1)

# --- STORE: op = {i64 source[3], 0, log2 size[1:0]} ----------------------------
for _name, _wasm, _i64, _sz in (
        ("I32_STORE", 0x36, 0, 2), ("I64_STORE", 0x37, 1, 3),
        ("I32_STORE8", 0x3A, 0, 0), ("I32_STORE16", 0x3B, 0, 1),
        ("I64_STORE8", 0x3C, 1, 0), ("I64_STORE16", 0x3D, 1, 1), ("I64_STORE32", 0x3E, 1, 2)):
    _op(_name, Cls.STORE, (_i64 << 3) | _sz, _wasm, "AB", pops=2)

# --- CMP and ALU: op bit 5 = 64-bit; low bits follow the Wasm opcode order ------
CMP_OPS = ("EQZ", "EQ", "NE", "LT_S", "LT_U", "GT_S", "GT_U", "LE_S", "LE_U", "GE_S", "GE_U")
ALU_OPS = ("CLZ", "CTZ", "POPCNT", "ADD", "SUB", "MUL", "DIV_S", "DIV_U", "REM_S", "REM_U",
           "AND", "OR", "XOR", "SHL", "SHR_S", "SHR_U", "ROTL", "ROTR")
for _w, _base_cmp, _base_alu in ((0, 0x45, 0x67), (1, 0x50, 0x79)):
    _t = "I64" if _w else "I32"
    for _i, _n in enumerate(CMP_OPS):
        _op(f"{_t}_{_n}", Cls.CMP, (_w << 5) | _i, _base_cmp + _i,
            pops=1 if _n == "EQZ" else 2, pushes=1)
    for _i, _n in enumerate(ALU_OPS):
        _op(f"{_t}_{_n}", Cls.ALU, (_w << 5) | _i, _base_alu + _i,
            pops=1 if _i < 3 else 2, pushes=1)

# --- CONV ---------------------------------------------------------------------
for _i, (_name, _wasm) in enumerate((
        ("I32_WRAP_I64", 0xA7), ("I64_EXTEND_I32_S", 0xAC), ("I64_EXTEND_I32_U", 0xAD),
        ("I32_EXTEND8_S", 0xC0), ("I32_EXTEND16_S", 0xC1),
        ("I64_EXTEND8_S", 0xC2), ("I64_EXTEND16_S", 0xC3), ("I64_EXTEND32_S", 0xC4))):
    _op(_name, Cls.CONV, _i, _wasm, pops=1, pushes=1)

# --- FLT: op = {f64[5], index[4:0]}; FCV: op = index -------------------------
# The key of each operation in wpu.flt (the Wasm opcode, or 0x100 + n for 0xFC n).
FLT_OPS = ("ABS", "NEG", "CEIL", "FLOOR", "TRUNC", "NEAREST", "SQRT", "ADD", "SUB", "MUL",
           "DIV", "MIN", "MAX", "COPYSIGN", "EQ", "NE", "LT", "GT", "LE", "GE")
FLT_KEY: dict[str, int] = {}
for _w, (_t, _ba, _bc) in enumerate((("F32", 0x8B, 0x5B), ("F64", 0x99, 0x61))):
    for _i, _n in enumerate(FLT_OPS):
        _wasm = _ba + _i if _i < 14 else _bc + _i - 14
        _op(f"{_t}_{_n}", Cls.FLT, (_w << 5) | _i, _wasm, pops=1 if _i < 7 else 2, pushes=1)
        FLT_KEY[f"{_t}_{_n}"] = _wasm
FCV_OPS = (("I32_TRUNC_F32_S", 0xA8), ("I32_TRUNC_F32_U", 0xA9), ("I32_TRUNC_F64_S", 0xAA),
           ("I32_TRUNC_F64_U", 0xAB), ("I64_TRUNC_F32_S", 0xAE), ("I64_TRUNC_F32_U", 0xAF),
           ("I64_TRUNC_F64_S", 0xB0), ("I64_TRUNC_F64_U", 0xB1),
           ("F32_CONVERT_I32_S", 0xB2), ("F32_CONVERT_I32_U", 0xB3),
           ("F32_CONVERT_I64_S", 0xB4), ("F32_CONVERT_I64_U", 0xB5), ("F32_DEMOTE_F64", 0xB6),
           ("F64_CONVERT_I32_S", 0xB7), ("F64_CONVERT_I32_U", 0xB8),
           ("F64_CONVERT_I64_S", 0xB9), ("F64_CONVERT_I64_U", 0xBA), ("F64_PROMOTE_F32", 0xBB),
           ("I32_TRUNC_SAT_F32_S", 0x100), ("I32_TRUNC_SAT_F32_U", 0x101),
           ("I32_TRUNC_SAT_F64_S", 0x102), ("I32_TRUNC_SAT_F64_U", 0x103),
           ("I64_TRUNC_SAT_F32_S", 0x104), ("I64_TRUNC_SAT_F32_U", 0x105),
           ("I64_TRUNC_SAT_F64_S", 0x106), ("I64_TRUNC_SAT_F64_U", 0x107))
for _i, (_n, _wasm) in enumerate(FCV_OPS):
    _op(_n, Cls.FCV, _i, _wasm if _wasm < 0x100 else None, pops=1, pushes=1)
    FLT_KEY[_n] = _wasm
BY_FLT_KEY = {k: OPS[n] for n, k in FLT_KEY.items()}

# --- ATOM and RMW (R2, D-075): the 0xFE instructions, keyed by 0xFE00 + n ------------
# ATOM: op = {kind[5:3], i64[2], log2 size[1:0]}; kind 0 load (zero-extending), 1 store,
# 2 cmpxchg, 3 wait (i64 = wait64), 4 notify, 5 fence. RMW: op = {fn[5:3], i64[2], log2
# size[1:0]}; fn 0 add, 1 sub, 2 and, 3 or, 4 xor, 5 xchg. A = the alignment hint,
# B = the offset, as for LOAD and STORE.
ATOM_LOAD, ATOM_STORE, ATOM_CMPXCHG, ATOM_WAIT, ATOM_NOTIFY, ATOM_FENCE = range(6)
RMW_FNS = ("ADD", "SUB", "AND", "OR", "XOR", "XCHG")
# Wasm order of the sized variants in every group: (i64, log2 size, name part)
_ASIZES = ((0, 2, "I32_ATOMIC", ""), (1, 3, "I64_ATOMIC", ""), (0, 0, "I32_ATOMIC", "8"),
           (0, 1, "I32_ATOMIC", "16"), (1, 0, "I64_ATOMIC", "8"), (1, 1, "I64_ATOMIC", "16"),
           (1, 2, "I64_ATOMIC", "32"))
_op("MEMORY_ATOMIC_NOTIFY", Cls.ATOM, ATOM_NOTIFY << 3 | 2, 0xFE00, "AB", pops=2, pushes=1)
_op("MEMORY_ATOMIC_WAIT32", Cls.ATOM, ATOM_WAIT << 3 | 2, 0xFE01, "AB", pops=3, pushes=1)
_op("MEMORY_ATOMIC_WAIT64", Cls.ATOM, ATOM_WAIT << 3 | 4 | 3, 0xFE02, "AB", pops=3, pushes=1)
_op("ATOMIC_FENCE", Cls.ATOM, ATOM_FENCE << 3, 0xFE03)
for _j, (_x, _asz, _at, _bits) in enumerate(_ASIZES):
    _u = "_U" if _bits else ""
    _op(f"{_at}_LOAD{_bits}{_u}", Cls.ATOM, ATOM_LOAD << 3 | _x << 2 | _asz, 0xFE10 + _j,
        "AB", pops=1, pushes=1)
    _op(f"{_at}_STORE{_bits}", Cls.ATOM, ATOM_STORE << 3 | _x << 2 | _asz, 0xFE17 + _j,
        "AB", pops=2)
    for _f, _fn in enumerate(RMW_FNS):
        _op(f"{_at}_RMW{_bits}_{_fn}{_u}", Cls.RMW, _f << 3 | _x << 2 | _asz,
            0xFE1E + 7 * _f + _j, "AB", pops=2, pushes=1)
    _op(f"{_at}_RMW{_bits}_CMPXCHG{_u}", Cls.ATOM, ATOM_CMPXCHG << 3 | _x << 2 | _asz,
        0xFE48 + _j, "AB", pops=3, pushes=1)
del _j, _x, _asz, _at, _bits, _u, _f, _fn

# --- BLK (VERSION 15, D-106): the operands are the destination, the source (fill: the
# value) and the length. Each execution moves one piece, at most a line of the
# destination, and stays at its pc with the operands of the rest until the length is 0.
BLK_LINE = 64
_op("MEMORY_COPY", Cls.BLK, 0, 0xFC0A, pops=3)
_op("MEMORY_FILL", Cls.BLK, 1, 0xFC0B, pops=3)
# from the memory of the program that made this call through a gate: the source is an
# offset in window K (0, 1) of those the gate lends (r4.md 7)
_op("LENT_COPY", Cls.BLK, 2, None, "K", pops=3)

del _name, _wasm, _i64, _sgn, _sz, _w, _base_cmp, _base_alu, _t, _i, _n, _ba, _bc


# --- encoding -----------------------------------------------------------------

@dataclass(frozen=True)
class Insn:
    """A decoded instruction (always in full-form terms)."""
    info: OpInfo
    k: int = 0
    a: int = 0
    b: int = 0
    imm64: int = 0

    @property
    def length(self) -> int:
        return self.info.length

    def encode(self) -> bytes:
        return encode(self.info.name, k=self.k, a=self.a, b=self.b, imm64=self.imm64)

    def __str__(self) -> str:
        return disasm_insn(self)


def encode(name: str, *, k: int = 0, a: int = 0, b: int = 0, imm64: int = 0) -> bytes:
    info = OPS[name]
    if not (0 <= k < 16 and 0 <= a < 1 << 16 and 0 <= b < 1 << 32):
        raise ValueError(f"{name}: field out of range (k={k}, a={a}, b={b:#x})")
    length = LEN_128 if info.length == 16 else LEN_64
    w0 = length | (info.code << 2) | (k << 12) | (a << 16)
    data = struct.pack("<II", w0, b)
    if info.length == 16:
        data += struct.pack("<Q", imm64 & (1 << 64) - 1)
    return data


def insn_length(word0: int) -> int:
    """Instruction length in bytes from its first 32-bit word."""
    return 2 << (word0 & 3)


def decode(code: bytes | memoryview, pc: int) -> Insn | Trap:
    """Decode the instruction at byte offset pc, exactly as the hardware does.

    Returns a Trap (CODE_OOB or ILLEGAL_OP) instead of raising, because a bad
    image is an expected input (D-008)."""
    if pc % INSN_ALIGN or pc < 0 or pc + 4 > len(code):
        return Trap.CODE_OOB
    w0 = int.from_bytes(code[pc:pc + 4], "little")
    lc = w0 & 3
    if lc not in (LEN_64, LEN_128):        # 16/32-bit forms not implemented yet (M5)
        return Trap.ILLEGAL_OP
    length = 8 if lc == LEN_64 else 16
    if pc + length > len(code):
        return Trap.CODE_OOB
    info = BY_CODE.get((w0 >> 2) & 0x3FF)
    if info is None or info.length != length:
        return Trap.ILLEGAL_OP
    b = int.from_bytes(code[pc + 4:pc + 8], "little")
    imm = int.from_bytes(code[pc + 8:pc + 16], "little") if length == 16 else 0
    return Insn(info, (w0 >> 12) & 0xF, (w0 >> 16) & 0xFFFF, b, imm)


def disasm_insn(i: Insn) -> str:
    n, f = i.info.name, i.info.fields
    if n in ("BR", "BR_IF", "BR_UNLESS"):
        adj = f" keep={i.k} drop={i.a}" if (i.k or i.a) else ""
        return f"{n:<14}-> {i.b:#06x}{adj}"
    if n == "ENTER":
        return f"{n:<14}params={i.a} locals={i.b} results={i.k}"
    if n == "HOSTCALL":
        return f"{n:<14}import={i.b} params={i.a} results={i.k}"
    if n == "CALL_INDIRECT":
        return f"{n:<14}type={i.b} table={i.a}"
    if n == "RETURN_CALL":
        return f"{n:<14}-> {i.b:#06x} params={i.k}"
    if n == "RETURN_CALL_INDIRECT":
        return f"{n:<14}type={i.b} table={i.a} params={i.k}"
    if n == "CALL":
        return f"{n:<14}-> {i.b:#06x}"
    if n == "RETURN":
        return f"{n:<14}{i.k}"
    if n == "I64_CONST":
        v = i.imm64 - (1 << 64) if i.imm64 >> 63 else i.imm64
        return f"{n:<14}{v}"
    if n == "I32_CONST":
        v = i.b - (1 << 32) if i.b >> 31 else i.b
        return f"{n:<14}{v}"
    if i.info.cls in (Cls.LOAD, Cls.STORE, Cls.RMW) or (
            i.info.cls == Cls.ATOM and n != "ATOMIC_FENCE"):
        return f"{n:<14}offset={i.b}"
    if "B" in f:
        return f"{n:<14}{i.b}"
    return n


def disasm(code: bytes, pcmap: dict[int, int] | None = None) -> str:
    """Disassemble a code region. BR_TABLE entries are shown as table rows."""
    out, pc, table_left = [], 0, 0
    while pc < len(code):
        r = decode(code, pc)
        if isinstance(r, Trap):
            out.append(f"{pc:06x}  {code[pc:pc + 4].hex()}  ??? ({r.name})")
            pc += 4
            continue
        prefix = f"{pc:06x}  "
        if table_left:
            out.append(f"{prefix}  [entry] -> {r.b:#06x} keep={r.k} drop={r.a}")
            table_left -= 1
        else:
            where = f"   ; wasm+{pcmap[pc]:#x}" if pcmap and pc in pcmap else ""
            out.append(f"{prefix}{disasm_insn(r)}{where}")
            if r.info.name == "BR_TABLE":
                table_left = r.b + 1
        pc += r.length
    return "\n".join(out)
