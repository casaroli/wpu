"""A tolerant Wasm instruction scanner (test/analysis tool, not part of the converter).

Unlike the converter it does not validate. It decodes the immediates of every
instruction it knows, including floats and bulk-memory/table operations, so it can:
  * tell whether a function may write module state (for the spec-test runner), and
  * count instruction frequencies (to choose the compact-encoding subset, D-013).
"""

from __future__ import annotations

from collections import Counter

from wpu.convert import InvalidModule, Reader, parse

STATE_WRITERS = {0x24, 0x26, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x40}
FC_WRITERS = {8, 9, 10, 11, 12, 13, 14, 15, 17}      # memory.init/copy/fill, table ops, drops
MEMARG = set(range(0x28, 0x3F))


class _Opaque(Exception):
    """An instruction the scanner cannot decode (e.g. SIMD): assume the worst."""


def _blocktype(r: Reader) -> None:
    b = r.data[r.pos]
    if b == 0x40 or b in (0x7F, 0x7E, 0x7D, 0x7C, 0x7B, 0x70, 0x6F) or 0x69 <= b <= 0x74:
        r.pos += 1
    elif b in (0x63, 0x64):
        r.pos += 1
        r.s33()
    else:
        r.s33()


def _valtype(r: Reader) -> None:
    b = r.byte()
    if b in (0x63, 0x64):
        r.s33()


def scan_body(data: bytes, start: int, end: int) -> list[tuple[int, int | None]]:
    """Returns [(opcode, sub-opcode or immediate of interest)] for one function body
    (start = offset of its first instruction, after the locals)."""
    r = Reader(data, start, end)
    out: list[tuple[int, int | None]] = []
    while not r.eof():
        op = r.byte()
        arg = None
        if op in (0x02, 0x03, 0x04):
            _blocktype(r)
        elif op in (0x0C, 0x0D, 0x10, 0x12, 0x14, 0x15, 0xD2, 0xD5, 0xD6):
            arg = r.u32()
        elif op == 0x0E:
            for _ in range(r.u32()):
                r.u32()
            r.u32()
        elif op in (0x11, 0x13):
            r.u32()
            r.u32()
        elif op == 0x1C:
            for _ in range(r.u32()):
                _valtype(r)
        elif 0x20 <= op <= 0x26:
            arg = r.u32()
        elif op in MEMARG:
            align = r.u32()
            if align & 0x40:
                r.u32()
            r.u32()
        elif op in (0x3F, 0x40):
            r.u32()
        elif op == 0x41:
            r.s32()
        elif op == 0x42:
            r.s64()
        elif op == 0x43:
            r.bytes(4)
        elif op == 0x44:
            r.bytes(8)
        elif op == 0xD0:
            r.s33()
        elif op == 0xFC:
            arg = r.u32()
            if arg in (8, 12, 10, 14):
                r.u32()
                r.u32()
            elif arg in (9, 11, 13, 15, 16, 17):
                r.u32()
        elif op in (0xFB, 0xFD, 0xFE, 0x06, 0x07, 0x08, 0x09, 0x1F):
            raise _Opaque(hex(op))
        out.append((op, arg))
    return out


class ModuleScan:
    def __init__(self, data: bytes):
        self.m = parse(data, permissive=True)
        self.data = data
        self.n_imports = self.m.n_imported_funcs
        self.bodies: dict[int, list[tuple[int, int | None]] | None] = {}
        for i, b in enumerate(self.m.bodies):
            try:
                self.bodies[self.n_imports + i] = scan_body(data, b.locals_offset, b.end)
            except (_Opaque, InvalidModule):
                self.bodies[self.n_imports + i] = None
        self._writes: dict[int, bool] = {}
        # An indirect call can only reach functions placed by element segments, unless
        # some function changes the table (table.set/init/copy/grow/fill) or can't be scanned.
        self.table_funcs = {f for _, fs in self.m.elems for f in fs if f is not None}
        self.table_mutable = any(
            body is None or any(op == 0x26 or (op == 0xFC and arg in (12, 14, 15, 17))
                                for op, arg in body)
            for body in self.bodies.values())

    def may_write_state(self, fidx: int) -> bool:
        """Conservative: True unless the function provably writes no memory, global
        or table, directly or through anything it can call."""
        if not self._writes:
            self._writes = self._writers_fixpoint()
        return fidx in self._writes

    def _writers_fixpoint(self) -> dict[int, bool]:
        # Least fixed point over the call graph: a function may write if it writes
        # directly, can't be scanned, calls an import or a writer, or calls indirectly
        # while the table is mutable or holds a writer.
        writers: set[int] = set(range(self.n_imports))       # imports: unknown effects
        calls: dict[int, set[int]] = {}
        indirect: set[int] = set()
        for f, body in self.bodies.items():
            if body is None:
                writers.add(f)
                continue
            calls[f] = set()
            for op, arg in body:
                if op in STATE_WRITERS or (op == 0xFC and arg in FC_WRITERS) or op in (0x14, 0x15):
                    writers.add(f)
                elif op in (0x10, 0x12):
                    calls[f].add(arg)
                elif op in (0x11, 0x13):
                    indirect.add(f)
        changed = True
        while changed:
            changed = False
            table_writes = self.table_mutable or bool(self.table_funcs & writers)
            for f, callees in calls.items():
                if f not in writers and (callees & writers or (f in indirect and table_writes)):
                    writers.add(f)
                    changed = True
        return {f: True for f in writers} or {-1: True}

    def opcode_counts(self) -> Counter:
        c: Counter = Counter()
        for body in self.bodies.values():
            for op, arg in body or ():
                c[(op, arg) if op == 0xFC else op] += 1
        return c
