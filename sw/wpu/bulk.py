"""The manager's internal bulk import (D-068): memory.init, data.drop, and table 0.

The converter turns `memory.init x` into `HOSTCALL BULK_IMPORT (d, s, n, op, x)`,
`data.drop x` into `(op, x)`, and every table instruction the same way: the Wasm
operands, then op (the opcode, image.BULK_*) and x (the segment, or 0). table.get,
table.size and table.grow return one value. The manager answers from its copy of the
image's segments, bounds-checked first as Wasm does (a trap writes nothing). A funcref
is a table entry as a 64-bit value: entry pc | type id << 32 (image.NULL_REF: null).
The call is deterministic, so replay executes it again rather than logging it.
"""
from __future__ import annotations

from .image import (BULK_DATA_DROP, BULK_ELEM_DROP, BULK_MEMORY_INIT, BULK_TABLE_COPY,
                    BULK_TABLE_FILL, BULK_TABLE_GET, BULK_TABLE_GROW, BULK_TABLE_INIT,
                    BULK_TABLE_SET, BULK_TABLE_SIZE)

M32 = 0xFFFF_FFFF
M64 = 0xFFFF_FFFF_FFFF_FFFF


class Table:
    """Table 0 as the bulk import sees it; managers subclass it over their storage.
    Values are 64-bit funcrefs."""

    def size(self) -> int:
        raise NotImplementedError

    def limit(self) -> int:
        """The most entries table.grow may reach."""
        raise NotImplementedError

    def read(self, i: int, n: int) -> list[int]:
        raise NotImplementedError

    def write(self, i: int, vals: list[int]) -> None:
        raise NotImplementedError

    def resize(self, n: int) -> None:
        """Set the length to n (> size); write() then fills the new entries."""
        raise NotImplementedError


class BulkTrap(Exception):
    """The operation traps; `kind` names an isa.Trap."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Parked(Exception):
    """A host function leaves its call unanswered (R3 step C4): the program stays in it,
    and `answer` goes on with it later. `wait` says when (wasi3.Wait)."""

    def __init__(self, wait):
        super().__init__("a host call left unanswered")
        self.wait = wait


class Bulk:
    """One instance's segment state: the image's segments and which are dropped."""

    def __init__(self, segs: list[bytes], memory, esegs=(), table: Table | None = None):
        self.segs = segs
        self.dropped: set[int] = set()
        self.memory = memory            # wasi.Memory: size(), read(), write()
        self.esegs = [[pc | tid << 32 for pc, tid in es] for es in esegs]
        self.edropped: set[int] = set()
        self.table = table

    def state(self):
        """The dropped segments, for a checkpoint (the table itself is the manager's)."""
        return frozenset(self.dropped), frozenset(self.edropped)

    def set_state(self, st) -> None:
        self.dropped, self.edropped = set(st[0]), set(st[1])

    def seg(self, x: int) -> bytes:
        if x >= len(self.segs):
            raise BulkTrap("OOB_MEMORY")            # the converter validated x; defensive
        return b"" if x in self.dropped else self.segs[x]

    def __call__(self, args: list[int]) -> list[int]:
        op, x = args[-2] & M32, args[-1] & M32
        if op == BULK_MEMORY_INIT:
            d, s, n = (a & M32 for a in args[:3])
            seg = self.seg(x)
            if s + n > len(seg) or d + n > self.memory.size():
                raise BulkTrap("OOB_MEMORY")
            if n:
                self.memory.write(d, seg[s:s + n])
            return []
        if op == BULK_DATA_DROP:
            self.dropped.add(x)
            return []
        if op == BULK_ELEM_DROP:
            self.edropped.add(x)
            return []
        t = self.table
        if t is None:
            raise BulkTrap("ILLEGAL_OP")
        a = [v & M32 for v in args[:-2]]
        size = t.size()
        if op == BULK_TABLE_GET:
            if a[0] >= size:
                raise BulkTrap("INDIRECT_OOB")
            return t.read(a[0], 1)
        if op == BULK_TABLE_SET:
            if a[0] >= size:
                raise BulkTrap("INDIRECT_OOB")
            t.write(a[0], [args[1] & M64])
            return []
        if op == BULK_TABLE_SIZE:
            return [size]
        if op == BULK_TABLE_GROW:
            v, n = args[0] & M64, a[1]
            if size + n > t.limit():
                return [M32]                          # -1: the table cannot grow
            if n:
                t.resize(size + n)
                t.write(size, [v] * n)
            return [size]
        if op == BULK_TABLE_FILL:
            i, v, n = a[0], args[1] & M64, a[2]
            if i + n > size:
                raise BulkTrap("INDIRECT_OOB")
            if n:
                t.write(i, [v] * n)
            return []
        if op == BULK_TABLE_INIT:
            d, s, n = a[:3]
            seg = [] if x in self.edropped or x >= len(self.esegs) else self.esegs[x]
            if s + n > len(seg) or d + n > size:
                raise BulkTrap("INDIRECT_OOB")
            if n:
                t.write(d, seg[s:s + n])
            return []
        if op == BULK_TABLE_COPY:
            d, s, n = a[:3]
            if s + n > size or d + n > size:
                raise BulkTrap("INDIRECT_OOB")
            if n:
                t.write(d, t.read(s, n))
            return []
        raise BulkTrap("ILLEGAL_OP")
