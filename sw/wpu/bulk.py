"""The manager's internal bulk-memory import (D-068): memory.init and data.drop.

The converter turns `memory.init x` into `HOSTCALL BULK_IMPORT (d, s, n, op, x)` and
`data.drop x` into `HOSTCALL BULK_IMPORT (op, x)`. The manager answers from its copy
of the image's segments, bounds-checked first as Wasm does (a trap writes nothing).
The call is deterministic, so replay executes it again rather than logging it.
"""
from __future__ import annotations

from .image import BULK_DATA_DROP, BULK_MEMORY_INIT

M32 = 0xFFFF_FFFF


class BulkTrap(Exception):
    """The operation traps; `kind` names an isa.Trap."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Bulk:
    """One instance's segment state: the image's segments and which are dropped."""

    def __init__(self, segs: list[bytes], memory):
        self.segs = segs
        self.dropped: set[int] = set()
        self.memory = memory            # wasi.Memory: size(), read(), write()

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
        raise BulkTrap("ILLEGAL_OP")
