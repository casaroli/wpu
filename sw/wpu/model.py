"""Reference model of one WPU context (docs/isa.md, docs/converter.md §6).

It executes WPU *images*, never the original Wasm, exactly as the hardware will:
same state, same checks, same check order, same trap codes. The RTL is verified
against it in lockstep through the commit log (D-024), and it is checked against
Wasmtime on the original .wasm (D-011, M1).

Values live in 64-bit stack slots. An i32 value is stored zero-extended;
i32 operations read the low 32 bits.

The model is also the first *manager*: it instantiates an image (memory, data
segments, globals, table), grants import capabilities and services host calls.
All outside input arrives through the logged host-call path (D-019).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, ClassVar

from . import isa
from . import bulk, flt
from .bulk import Parked
from .image import (BULK_IMPORT, BULK_NAME, FLOAT_IMPORT, FLOAT_MODULE, FLOAT_NAME, I64, MORE_IMPORT, NULL_PC, Image, Import,
                    uses_internal, vmask)
from .isa import Trap

M32 = 0xFFFF_FFFF
M64 = 0xFFFF_FFFF_FFFF_FFFF
PAGE = 65536
HOST_RETURN = -1               # return address marking a return to the host

DEFAULT_STACK_SLOTS = 16384    # operand stack + locals, 64-bit slots
DEFAULT_CALL_DEPTH = 1024
DEFAULT_MAX_PAGES = 1024       # manager policy: at most 64 MiB of linear memory


class TrapError(Exception):
    def __init__(self, code: Trap, pc: int, retired: int, wasm_offset: int | None = None):
        self.code, self.pc, self.retired, self.wasm_offset = code, pc, retired, wasm_offset
        where = f" (wasm offset {wasm_offset:#x})" if wasm_offset is not None else ""
        super().__init__(f"trap {code.name} at pc {pc:#06x}{where} after {retired} instructions")


class Halted(Exception):
    """The context stopped for the debugger (BRK)."""


class Waiting(Exception):
    """WAIT found the expected value and the timeout is not 0 (R2, D-076). The
    instruction has retired with the result 0 on the stack; the context is WAITING.
    `notify` wakes it (resume() as is); a timeout replaces the result with 2."""

    def __init__(self, ea: int, timeout: int):
        super().__init__(f"waiting on {ea:#x}")
        self.ea, self.timeout = ea, timeout


class Preempted(Exception):
    """Fuel ran out with `fuel_yield`: add fuel and `resume()` (hardware state PREEMPTED)."""


HostFn = Callable[[list[int]], list[int]]



class _MemView:
    """Linear memory of a model context, for the manager's internal imports."""

    def __init__(self, ctx):
        self.ctx = ctx

    def size(self) -> int:
        return len(self.ctx.mem)

    def write(self, addr: int, data: bytes) -> None:
        self.ctx.mem[addr:addr + len(data)] = data


TABLE_LIMIT = 1 << 16          # entries a model table may grow to (convert.MAX_TABLE)


class _TableView(bulk.Table):
    """Table 0 of a model context, for the bulk import: (pc, type id) per entry."""

    def __init__(self, ctx):
        self.ctx = ctx

    def size(self) -> int:
        return len(self.ctx.table)

    def limit(self) -> int:
        return self.ctx.table_limit

    def read(self, i: int, n: int) -> list[int]:
        return [pc | tid << 32 for pc, tid in self.ctx.table[i:i + n]]

    def write(self, i: int, vals: list[int]) -> None:
        self.ctx.table[i:i + len(vals)] = [(v & 0xFFFF_FFFF, v >> 32 & 0xFFFF) for v in vals]

    def resize(self, n: int) -> None:
        self.ctx.table.extend([(NULL_PC, 0xFFFF)] * (n - len(self.ctx.table)))

@dataclass
class HostEvent:
    """One entry of the host-call log (record/replay, D-019/D-020)."""
    retired: int
    kind: str                  # "call" or "grow"
    index: int                 # import index, or 0 for memory.grow
    args: list[int]
    results: list[int]


def _sx(v: int, bits: int) -> int:
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


def _rotl64(v: int, n: int) -> int:
    return ((v << n) | (v >> (64 - n))) & M64


def commit_sig(sig: int, pc: int, code: int, sp: int, tos: int | None,
               store: tuple[int, int, int] | None) -> int:
    """Fold one commit-log line into the 64-bit commit signature (debugging.md).

    Bit-exact with sig_next in rtl/core/wpu_core.sv: the board has no commit log, but
    equal signatures after a call mean equal commit logs (up to hash collisions)."""
    a = ((pc & M32) << 32 | (tos is not None) << 31 | (store is not None) << 30
         | code << 16 | (sp & 0xFFFF))
    t = (_rotl64(sig, 7) ^ a) + (tos or 0)
    if store:
        ea, size, val = store
        t = _rotl64(t & M64, 17) ^ (((ea << 4 | size) << 20) & M64)
        return (t + val) & M64
    return _rotl64(t & M64, 17)


@dataclass
class Context:
    image: Image
    imports: dict[int, HostFn] = field(default_factory=dict)
    import_cap: int | None = None          # bitmap; None = every provided import
    stack_slots: int = DEFAULT_STACK_SLOTS
    call_depth: int = DEFAULT_CALL_DEPTH
    max_pages: int = DEFAULT_MAX_PAGES
    max_table: int | None = None           # entries table.grow may reach (None: the image's max)
    fuel: int | None = None
    trace: Callable[[str], None] | None = None
    sign: bool = False                 # keep `signature` (commit_sig over every commit)
    debug: bool = True                 # debug capability: without it BRK traps ILLEGAL_OP
    fuel_yield: bool = False           # fuel exhausted: stop resumably instead of trapping
    # D-081: an atomic read-modify-write or compare-exchange that leaves memory
    # unchanged ends the slice (the core's rule; a scheduler sets it, never the replay)
    yield_unchanged: bool = False
    # R2 replay: the manager grew the shared memory before this context's memory.grow
    # retired (a GROW line, VERSION 10): the grow returns this page count and grows
    # nothing more
    grown_from: int | None = None
    memory: bytearray | None = None    # a shared memory to use (a thread of a program, R2)
    float_unit: ClassVar[bool] = True  # False: a core without it (D-107), FLT and FCV are illegal

    def __post_init__(self):
        img = self.image
        self.code = img.code
        self._decoded: dict[int, isa.Insn | Trap] = {}
        if self.import_cap is None:
            self.import_cap = sum(1 << i for i in self.imports)
        self.internal = {}                                             # the manager's own
        if uses_internal(img, FLOAT_NAME):
            self.internal[FLOAT_IMPORT] = flt.host
        if uses_internal(img, BULK_NAME):                              # memory.init (D-068)
            self.internal[BULK_IMPORT] = bulk.Bulk(img.segs, _MemView(self), img.esegs, _TableView(self))
        self.stack = [0] * self.stack_slots
        self._hc_extra = 0
        self.sp = self.fp = self.nloc = 0
        self.cstack: list[tuple[int, int, int]] = []
        self.pc = 0
        self.retired = 0
        self.host_log: list[HostEvent] = []
        self.globals = [g.init for g in img.globals]
        self.table = [(NULL_PC, 0xFFFF)] * (img.table_size or 0)
        self.table_limit = max(len(self.table), min(
            img.table_max if img.table_max is not None else TABLE_LIMIT,
            self.max_table if self.max_table is not None else TABLE_LIMIT))
        self._import_results = {im.wasm_index: img.types[im.type_id].results
                                for im in img.imports if im.module != FLOAT_MODULE}
        if img.memory is not None:
            mn, mx = img.memory
            self.mem_max_pages = min(mx if mx is not None else 65536, self.max_pages)
            if mn > self.mem_max_pages:
                raise ValueError(f"module needs {mn} pages; the manager allows {self.mem_max_pages}")
            if self.memory is not None:                   # another thread's memory (R2)
                if len(self.memory) < mn * PAGE:
                    raise ValueError("the shared memory is smaller than the module's minimum")
                self.mem = self.memory
            else:
                self.mem = bytearray(mn * PAGE)
        else:
            self.mem_max_pages = 0
            self.mem = bytearray()
        for seg in img.elems:                         # Wasm 2.0 order: elements, data, start
            if seg.offset + len(seg.entries) > len(self.table):
                raise TrapError(Trap.INDIRECT_OOB, 0, 0)   # instantiation fails
            self.table[seg.offset:seg.offset + len(seg.entries)] = seg.entries
        for seg in img.data:
            if seg.offset + len(seg.data) > len(self.mem):
                raise TrapError(Trap.OOB_MEMORY, 0, 0)   # instantiation fails (Wasm 2.0)
            self.mem[seg.offset:seg.offset + len(seg.data)] = seg.data
        if img.start is not None:
            self.call_index(img.start, [])

    # ------------------------------------------------------------------ host API
    def invoke(self, name: str, args: list[int]) -> list[int]:
        e = self.image.export(name)
        if e.kind != 0:
            raise ValueError(f"export {name!r} is not a function")
        return self.call_index(e.index, args)

    def call_index(self, wasm_index: int, args: list[int]) -> list[int]:
        self.prepare(wasm_index, args)
        return self.resume()

    def prepare(self, wasm_index: int, args: list[int]) -> None:
        """Set up a call without running it; resume() runs it (a thread, R2)."""
        f = self.image.func_by_wasm_index(wasm_index)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        ftype = self.image.types[f.type_id]
        if len(args) != len(ftype.params):
            raise ValueError(f"function {wasm_index} takes {len(ftype.params)} arguments")
        # The host pushes the arguments and starts a call, as the manager will.
        self.sp = self.fp = self.nloc = 0
        self.cstack = []
        for v, t in zip(args, ftype.params):
            self.stack[self.sp] = v & vmask(t)
            self.sp += 1
        self.pc = -1
        self._results = ftype.results
        self._call(entry, HOST_RETURN)

    def call_nested(self, name: str, args: list[int]) -> list[int]:
        """Call an export from inside a host call (D-095), as the manager does on the
        core: a frame above the call's, its arguments from SP + max(nargs, nres); then
        the host call's state as it was. A trap is the program's (TrapError)."""
        e = self.image.export(name)
        f = self.image.func_by_wasm_index(e.index)
        ftype = self.image.types[f.type_id]
        keep = (self.pc, self.sp, self.fp, self.nloc, len(self.cstack), self._results,
                self._hc_extra)
        base = self.sp + self._hc_extra
        self.sp = base
        for v, t in zip(args, ftype.params):
            self._push(v & vmask(t))
        self._results = ftype.results
        self._call(f.stub_pc if isinstance(f, Import) else f.entry_pc, HOST_RETURN)
        self._run()
        out = [self.stack[base + j] & vmask(t) for j, t in enumerate(ftype.results)]
        self.pc, self.sp, self.fp, self.nloc, n, self._results, self._hc_extra = keep
        assert len(self.cstack) == n
        return out

    def answer(self, _name: str, results: list[int]) -> list[int]:
        """Answer the host call the program was left in (its host function raised Parked,
        R3 step C4), and go on with the call: its results."""
        b, args, rtypes = self._left
        results = [v & vmask(t) for v, t in zip(results, rtypes)]
        self.host_log.append(HostEvent(self.retired, "call", b, args, results))
        for v in results:
            self._push(v)
        self.retired += 1
        return self.resume()

    def resume(self) -> list[int]:
        """Continue the current call (after Preempted, or Halted once the BRK is gone)."""
        self._run()
        n = len(self._results)
        return [self.stack[i] & vmask(t)
                for i, t in zip(range(n), self._results)]

    def memory_read(self, addr: int, n: int) -> bytes:
        return bytes(self.mem[addr:addr + n])

    # ----------------------------------------------------------------- helpers
    def _trap(self, code: Trap):
        raise TrapError(code, self.pc, self.retired, self.image.pcmap.get(self.pc))

    def _push(self, v: int):
        if self.sp >= self.stack_slots:
            self._trap(Trap.STACK_OVERFLOW)
        self.stack[self.sp] = v
        self.sp += 1

    def _pop(self) -> int:
        if self.sp <= self.fp + self.nloc:
            self._trap(Trap.STACK_UNDERFLOW)
        self.sp -= 1
        return self.stack[self.sp]

    def _need(self, n: int):
        """n values must exist in the current frame's operand area."""
        if self.sp - n < self.fp + self.nloc:
            self._trap(Trap.STACK_UNDERFLOW)

    def _branch(self, keep: int, drop: int, target: int) -> int:
        if drop:
            self._need(keep + drop)
            base = self.sp - keep - drop
            for i in range(keep):
                self.stack[base + i] = self.stack[self.sp - keep + i]
            self.sp -= drop
        return target

    def _call(self, target: int, ret: int):
        ent = self._decode(target)
        if not isinstance(ent, isa.Insn) or ent.info.name != "ENTER":
            self._trap(Trap.BAD_CALL_TARGET)
        if len(self.cstack) >= self.call_depth:
            self._trap(Trap.CALL_DEPTH)
        n_params, n_locals = ent.a, ent.b
        self._need(n_params)
        new_fp = self.sp - n_params
        if self.sp + n_locals > self.stack_slots:
            self._trap(Trap.STACK_OVERFLOW)
        for i in range(self.sp, self.sp + n_locals):
            self.stack[i] = 0
        self.sp += n_locals
        self.cstack.append((ret, self.fp, self.nloc))
        self.fp, self.nloc = new_fp, n_params + n_locals
        self.pc = target + ent.length

    def _tail(self, k: int, target: int):
        """RETURN_CALL: the k arguments move to the frame base and the target is
        entered in the current frame (the caller's return entry stays)."""
        self._need(k)
        for j in range(k):
            self.stack[self.fp + j] = self.stack[self.sp - k + j]
        self.sp = self.fp + k
        self.nloc = 0
        ent = self._decode(target)
        if not isinstance(ent, isa.Insn) or ent.info.name != "ENTER":
            self._trap(Trap.BAD_CALL_TARGET)
        n_params, n_locals = ent.a, ent.b
        self._need(n_params)
        new_fp = self.sp - n_params
        if self.sp + n_locals > self.stack_slots:
            self._trap(Trap.STACK_OVERFLOW)
        for i in range(self.sp, self.sp + n_locals):
            self.stack[i] = 0
        self.sp += n_locals
        self.fp, self.nloc = new_fp, n_params + n_locals
        self.pc = target + ent.length

    def _decode(self, pc: int) -> isa.Insn | Trap:
        d = self._decoded.get(pc)
        if d is None:
            d = self._decoded[pc] = isa.decode(self.code, pc)
        return d

    def _mem_ea(self, addr: int, offset: int, size: int) -> int:
        ea = (addr & M32) + offset
        if ea + size > len(self.mem):
            self._trap(Trap.OOB_MEMORY)
        return ea

    # --------------------------------------------------------------------- run
    def _run(self):
        """Execute until the outermost function returns to the host."""
        while True:
            pc = self.pc
            insn = self._decode(pc)
            if isinstance(insn, Trap):
                self._trap(insn)
            if self.fuel is not None:
                if self.fuel == 0:
                    if self.fuel_yield:
                        raise Preempted(pc)
                    self._trap(Trap.FUEL)
            done = self._exec(insn, pc)
            self.retired += 1
            if self.fuel is not None:
                self.fuel -= 1
            if self.trace or self.sign:
                self._commit(pc, insn)
            if done:
                if isinstance(done, tuple):                 # WAIT blocked (R2)
                    raise Waiting(done[1], done[2])
                return

    def _commit(self, pc: int, insn: isa.Insn):
        tos = self.stack[self.sp - 1] if self.sp > self.fp + self.nloc else None
        st = self._last_store
        if self.sign:
            self.signature = commit_sig(self.signature, pc, insn.info.code, self.sp, tos, st)
        if self.trace:
            self.trace(f"{self.retired} {pc:06x} {insn.info.name} sp={self.sp} "
                       f"tos={'-' if tos is None else f'{tos:x}'}"
                       + (f" M[{st[0]:x}]/{st[1]}={st[2]:x}" if st else ""))
        self._last_store = None

    _last_store: tuple[int, int, int] | None = None     # (ea, size, value) of a store
    signature: int = 0

    def _exec(self, i: isa.Insn, pc: int) -> bool:
        info = i.info
        nxt = pc + i.length
        cls, op = info.cls, info.op

        if cls == isa.Cls.ALU:
            wide = op >> 5
            mask, bits = (M64, 64) if wide else (M32, 32)
            o = op & 31
            if o < 3:
                a = self._pop() & mask
                if o == 0:
                    r = bits - a.bit_length()
                elif o == 1:
                    r = bits if a == 0 else (a & -a).bit_length() - 1
                else:
                    r = a.bit_count()
            else:
                b = self._pop() & mask
                a = self._pop() & mask
                r = self._alu(ALU_NAMES[o], a, b, bits, mask)
            self._push(r & mask)
        elif cls == isa.Cls.CMP:
            wide = op >> 5
            mask, bits = (M64, 64) if wide else (M32, 32)
            o = op & 31
            if o == 0:
                r = int((self._pop() & mask) == 0)
            else:
                b = self._pop() & mask
                a = self._pop() & mask
                sa, sb = _sx(a, bits), _sx(b, bits)
                r = int({1: a == b, 2: a != b, 3: sa < sb, 4: a < b, 5: sa > sb, 6: a > b,
                         7: sa <= sb, 8: a <= b, 9: sa >= sb, 10: a >= b}[o])
            self._push(r)
        elif cls == isa.Cls.VAR:
            n = info.name
            if n == "I32_CONST":
                self._push(i.b)
            elif n == "I64_CONST":
                self._push(i.imm64)
            elif n.startswith("LOCAL"):
                if i.b >= self.nloc:
                    self._trap(Trap.LOCAL_OOB)
                slot = self.fp + i.b
                if n == "LOCAL_GET":
                    self._push(self.stack[slot])
                else:
                    v = self._pop()
                    self.stack[slot] = v
                    if n == "LOCAL_TEE":
                        self._push(v)
            else:
                if i.b >= len(self.globals):
                    self._trap(Trap.GLOBAL_OOB)
                if n == "GLOBAL_GET":
                    self._push(self.globals[i.b])
                else:
                    self.globals[i.b] = self._pop()
        elif cls == isa.Cls.LOAD:
            size, signed, wide = 1 << (op & 3), (op >> 2) & 1, (op >> 3) & 1
            ea = self._mem_ea(self._pop(), i.b, size)
            v = int.from_bytes(self.mem[ea:ea + size], "little")
            if signed:
                v = _sx(v, 8 * size)
            self._push(v & (M64 if wide else M32))
        elif cls == isa.Cls.STORE:
            size = 1 << (op & 3)
            v = self._pop()
            ea = self._mem_ea(self._pop(), i.b, size)
            self.mem[ea:ea + size] = (v & ((1 << 8 * size) - 1)).to_bytes(size, "little")
            if self.trace or self.sign:
                self._last_store = (ea, size, v & ((1 << 8 * size) - 1))
        elif cls in (isa.Cls.ATOM, isa.Cls.RMW):
            return self._atomic(i, pc, nxt)
        elif cls == isa.Cls.BLK:
            return self._block(op, pc, nxt, i.k)
        elif cls == isa.Cls.CONV:
            v = self._pop()
            r = (v & M32,                       # i32.wrap_i64
                 _sx(v, 32) & M64,              # i64.extend_i32_s
                 v & M32,                       # i64.extend_i32_u
                 _sx(v, 8) & M32, _sx(v, 16) & M32,
                 _sx(v, 8) & M64, _sx(v, 16) & M64, _sx(v, 32) & M64)[op]
            self._push(r)
        elif cls in (isa.Cls.FLT, isa.Cls.FCV):          # D-064: the core's float unit
            if not self.float_unit:
                self.pc = pc
                self._trap(Trap.ILLEGAL_OP)
            key = isa.FLT_KEY[info.name]
            n = flt.OPS[key][0]
            b = self._pop() if n == 2 else None
            a = self._pop()
            try:
                r = flt.execute(key, [a, b] if n == 2 else [a])
            except flt.FloatTrap as e:
                self.pc = pc
                self._trap(FLOAT_TRAPS[e.kind])
            self._push(r)
        elif cls == isa.Cls.CTRL:
            return self._ctrl(i, pc, nxt)
        else:
            self._trap(Trap.ILLEGAL_OP)
        self.pc = nxt
        return False

    def _atomic_ea(self, addr: int, offset: int, size: int) -> int:
        """Alignment first, then bounds (the reference interpreter's order)."""
        ea = (addr & M32) + offset
        if ea % size:
            self._trap(Trap.UNALIGNED_ATOMIC)
        if ea + size > len(self.mem):
            self._trap(Trap.OOB_MEMORY)
        return ea

    # Called by notify: (ea, count) -> how many waiters it woke. Set by the scheduler
    # that runs the threads (wpu.threads); alone, a context has nobody to wake.
    notifier: Callable[[int, int], int] | None = None

    def _atomic(self, i: isa.Insn, pc: int, nxt: int) -> bool:
        op = i.info.op
        size, wide = 1 << (op & 3), (op >> 2) & 1
        smask = (1 << 8 * size) - 1
        kind = op >> 3
        if i.info.cls == isa.Cls.RMW:
            v = self._pop()
            ea = self._atomic_ea(self._pop(), i.b, size)
            old = int.from_bytes(self.mem[ea:ea + size], "little")
            new = (old + v, old - v, old & v, old | v, old ^ v, v)[kind] & smask
            self._store(ea, size, new)
            self._push(old)
            if new == old:
                self._unchanged()
        elif kind == isa.ATOM_LOAD:
            ea = self._atomic_ea(self._pop(), i.b, size)
            self._push(int.from_bytes(self.mem[ea:ea + size], "little"))
        elif kind == isa.ATOM_STORE:
            v = self._pop()
            ea = self._atomic_ea(self._pop(), i.b, size)
            self._store(ea, size, v & smask)
        elif kind == isa.ATOM_CMPXCHG:
            rep = self._pop()
            exp = self._pop()
            ea = self._atomic_ea(self._pop(), i.b, size)
            old = int.from_bytes(self.mem[ea:ea + size], "little")
            if old == exp & smask:
                self._store(ea, size, rep & smask)
            self._push(old)
            if old != exp & smask or rep & smask == old:
                self._unchanged()
        elif kind == isa.ATOM_WAIT:
            timeout = _sx(self._pop() & M64, 64)
            exp = self._pop() & smask
            ea = self._atomic_ea(self._pop(), i.b, size)
            if int.from_bytes(self.mem[ea:ea + size], "little") != exp:
                self._push(1)                               # "not-equal"
            elif timeout == 0:
                self._push(2)                               # "timed-out"
            else:
                self._push(0)                               # "ok", once woken
                self.pc = nxt
                return "wait", ea, timeout
        elif kind == isa.ATOM_NOTIFY:
            count = self._pop() & M32
            ea = self._atomic_ea(self._pop(), i.b, 4)
            self._push(self.notifier(ea, count) & M32 if self.notifier else 0)
        elif kind == isa.ATOM_FENCE:
            pass                                            # one core: already ordered
        else:
            self._trap(Trap.ILLEGAL_OP)
        self.pc = nxt
        return False

    # LENT_COPY: window k that this call's caller lends, as (its memory, start, end); set by
    # who runs both programs. `lent_whole`: the retired counts at which the manager did
    # what was left of a copy, in one instruction (the caller did not wait in the core)
    lender: Callable[[int], tuple[bytearray, int, int]] | None = None
    lent_whole: frozenset | set = frozenset()

    def _block(self, op: int, pc: int, nxt: int, k: int) -> bool:
        """One piece of a memory.copy (0), memory.fill (1) or copy from the caller's
        window k (2), at most a line of the destination (VERSION 15, D-106). Everything that is left is checked first, so the
        first piece traps before anything is written. A copy to a higher address goes
        from the end down; then only the length changes."""
        n, s, d = self._pop() & M32, self._pop() & M32, self._pop() & M32
        copy, src, at, end = op != 1, self.mem, 0, len(self.mem)
        if op == 2:
            src, at, end = self.lender(k) if self.lender and k < 2 else (b"", 0, 0)
        if d + n > len(self.mem) or copy and at + s + n > end:
            self._trap(Trap.OOB_MEMORY)
        if op == 2 and self.retired in self.lent_whole:
            self.mem[d:d + n] = src[at + s:at + s + n]
        elif n:
            line = isa.BLK_LINE
            down = op == 0 and d > s
            m = min(n, (d + n - 1) % line + 1 if down else line - d % line)
            to, fro = (d + n - m, s + n - m) if down else (d, s)
            self.mem[to:to + m] = src[at + fro:at + fro + m] if copy else bytes([s & 0xFF]) * m
            if self.trace or self.sign:
                self._last_store = (to, 0, 0)        # the commit log: where, no value
            n -= m
            if n:
                if not down:
                    d, s = d + m, s + m if copy else s
                for v in (d, s, n):
                    self._push(v)
                nxt = pc
        self.pc = nxt
        return False

    def _unchanged(self):
        """D-081: the atomic left memory as it was (a failed compare-exchange, musl's
        spin hint): with `yield_unchanged` the slice ends after it (fuel 0 next)."""
        if self.yield_unchanged and self.fuel is not None:
            self.fuel = 1                   # _run takes one for this instruction

    def _store(self, ea: int, size: int, v: int):
        self.mem[ea:ea + size] = v.to_bytes(size, "little")
        if self.trace or self.sign:
            self._last_store = (ea, size, v)

    def _alu(self, name: str, a: int, b: int, bits: int, mask: int) -> int:
        if name == "ADD":
            return a + b
        if name == "SUB":
            return a - b
        if name == "MUL":
            return a * b
        if name in ("DIV_S", "DIV_U", "REM_S", "REM_U"):
            if b == 0:
                self._trap(Trap.DIV_ZERO)
            if name.endswith("_U"):
                return a // b if name == "DIV_U" else a % b
            sa, sb = _sx(a, bits), _sx(b, bits)
            if name == "DIV_S":
                if sa == -(1 << (bits - 1)) and sb == -1:
                    self._trap(Trap.INT_OVERFLOW)
                q = abs(sa) // abs(sb)
                return q if (sa < 0) == (sb < 0) else -q
            r = abs(sa) % abs(sb)                # remainder takes the dividend's sign
            return -r if sa < 0 else r
        if name == "AND":
            return a & b
        if name == "OR":
            return a | b
        if name == "XOR":
            return a ^ b
        k = b % bits
        if name == "SHL":
            return a << k
        if name == "SHR_S":
            return _sx(a, bits) >> k
        if name == "SHR_U":
            return a >> k
        if name == "ROTL":
            return (a << k) | (a >> (bits - k)) if k else a
        if name == "ROTR":
            return (a >> k) | (a << (bits - k)) if k else a
        raise AssertionError(name)

    def _ctrl(self, i: isa.Insn, pc: int, nxt: int) -> bool:
        n = i.info.name
        if n == "NOP":
            pass
        elif n == "UNREACHABLE":
            self._trap(Trap.BAD_CONVERSION if i.b == 1 else Trap.UNREACHABLE)
        elif n == "BR":
            nxt = self._branch(i.k, i.a, i.b)
        elif n == "BR_IF":
            if self._pop() & M32:
                nxt = self._branch(i.k, i.a, i.b)
        elif n == "BR_UNLESS":
            if not self._pop() & M32:
                nxt = self._branch(i.k, i.a, i.b)
        elif n == "BR_TABLE":
            idx = min(self._pop() & M32, i.b)
            ent_pc = pc + 8 + 8 * idx
            if ent_pc + 8 > len(self.code):
                self._trap(Trap.CODE_OOB)
            w0 = int.from_bytes(self.code[ent_pc:ent_pc + 4], "little")
            tgt = int.from_bytes(self.code[ent_pc + 4:ent_pc + 8], "little")
            nxt = self._branch((w0 >> 12) & 0xF, (w0 >> 16) & 0xFFFF, tgt)
        elif n == "RETURN":
            k = i.k
            self._need(k)
            for j in range(k):
                self.stack[self.fp + j] = self.stack[self.sp - k + j]
            self.sp = self.fp + k
            ret, self.fp, self.nloc = self.cstack.pop()
            if ret == HOST_RETURN:
                self.pc = pc
                return True
            nxt = ret
        elif n == "CALL":
            self.pc = pc
            self._call(i.b, nxt)
            return False
        elif n in ("CALL_INDIRECT", "RETURN_CALL_INDIRECT"):
            idx = self._pop() & M32
            if idx >= len(self.table):
                self._trap(Trap.INDIRECT_OOB)
            ent_pc, tid = self.table[idx]
            if ent_pc == NULL_PC:
                self._trap(Trap.INDIRECT_NULL)
            if tid != i.b:
                self._trap(Trap.INDIRECT_TYPE)
            self.pc = pc
            if n == "CALL_INDIRECT":
                self._call(ent_pc, nxt)
            else:
                self._tail(i.k, ent_pc)
            return False
        elif n == "RETURN_CALL":
            self.pc = pc
            self._tail(i.k, i.b)
            return False
        elif n == "HOSTCALL":
            b, granted = i.b, lambda b: b in self.imports and self.import_cap >> b & 1
            more = b == MORE_IMPORT and any(b <= k and granted(k) for k in self.imports)
            if not (b in self.internal or b < MORE_IMPORT and granted(b) or more):
                self._trap(Trap.IMPORT_DENIED)
            self._need(i.a)
            args = self.stack[self.sp - i.a:self.sp]
            self.sp -= i.a
            if more:                             # import n, the last argument
                b = args.pop() & M32
                if b < MORE_IMPORT or not granted(b):
                    self._trap(Trap.IMPORT_DENIED)
            f = self.internal[b] if not more and b in self.internal else self.imports[b]
            rtypes = self._import_results.get(b, ()) if f is not self.internal.get(FLOAT_IMPORT) else (I64,)
            self._hc_extra = max(i.a, i.k)       # a nested call's arguments go above (D-095)
            left = b, list(args), rtypes
            try:
                out = f(list(args))
            except flt.FloatTrap as e:
                self._trap(FLOAT_TRAPS[e.kind])
            except bulk.BulkTrap as e:
                self._trap(Trap[e.kind])
            except Parked:
                self._left, self.pc = left, nxt
                raise
            if i.b == BULK_IMPORT:                # its results are 64-bit slots
                results = [v & 0xFFFF_FFFF_FFFF_FFFF for v in out]
            else:
                results = [v & vmask(t) for v, t in zip(out, rtypes)]
            if len(results) != i.k:
                raise RuntimeError(f"host function {b} returned {len(results)} values, "
                                   f"expected {i.k}")
            if i.b != BULK_IMPORT:           # deterministic: replay executes it again
                self.host_log.append(HostEvent(self.retired, "call", b, list(args), results))
            for v in results:
                self._push(v)
        elif n == "ENTER":
            self._trap(Trap.ILLEGAL_OP)          # only valid as a call target
        elif n == "BRK":
            if not self.debug:
                self._trap(Trap.ILLEGAL_OP)      # debugging is a capability (D-018)
            raise Halted(pc)
        elif n == "DROP":
            self._pop()
        elif n == "SELECT":
            c = self._pop() & M32
            v2 = self._pop()
            v1 = self._pop()
            self._push(v1 if c else v2)
        elif n == "MEMORY_SIZE":
            self._push(len(self.mem) // PAGE)
        elif n == "MEMORY_GROW":
            delta = self._pop() & M32
            old = len(self.mem) // PAGE
            if self.grown_from is not None:
                r, self.grown_from = self.grown_from, None
            elif old + delta <= self.mem_max_pages:
                self.mem.extend(bytes(delta * PAGE))
                r = old
            else:
                r = M32
            self.host_log.append(HostEvent(self.retired, "grow", 0, [delta], [r]))
            self._push(r)
        else:
            self._trap(Trap.ILLEGAL_OP)
        self.pc = nxt
        return False


ALU_NAMES = isa.ALU_OPS
FLOAT_TRAPS = {"nan": Trap.BAD_CONVERSION, "overflow": Trap.INT_OVERFLOW}
