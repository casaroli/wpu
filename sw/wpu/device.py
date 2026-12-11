"""Manager side of a WPU core v0 context over its host port (M3).

`Device` drives rtl/core/wpu_core.sv through a `Transport`: 32-bit reads and writes
at host-port addresses. On the board the transport is the PYNQ MMIO window of the
AXI-Lite shell (`MMIOTransport`); in simulation, tests/rtl/test_shell.py drives the
same shell through a cocotb AXI-Lite master. The code here is synchronous and runs
unchanged on both (Python >= 3.10, no dependencies beyond wpu itself).

Also here:
- `replay()`: run a recorded model context (tests/common/record.py) on the model and
  the device call by call. Each call's outcome, the retired count, the commit
  signature (SIG: a hash of the whole commit log, debugging.md), the globals, the
  memory size and at the end all of linear memory must match.
- `Session`: debugging a call. Step, run to an instruction, checkpoint, and reverse
  step: restore the nearest checkpoint and re-execute to the target with the host
  calls answered from the host-call log (D-017, D-019, D-020).
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass, field

from .image import I32, Image, Import
from .isa import Trap
from .model import PAGE, Context, Halted, TrapError

M32, M64 = (1 << 32) - 1, (1 << 64) - 1

# regions and registers (rtl/core/wpu_core.sv, docs/core.md)
REG, CODE, STACK, CSTACK, GLOBALS, TABLE, MEM = (0x00 << 24, 0x01 << 24, 0x02 << 24,
                                                 0x03 << 24, 0x04 << 24, 0x05 << 24, 0x08 << 24)
R = dict(ID=0x000, VERSION=0x004, STATE=0x008, TRAP=0x00C, TRAP_PC=0x010, CMD=0x014,
         CTRL=0x018, ENTRY=0x01C, PC=0x020, FP=0x024, NLOC=0x028, SP=0x02C, CSP=0x030,
         RET_LO=0x034, RET_HI=0x038, FUEL_LO=0x03C, FUEL_HI=0x040, CODE_LEN=0x044,
         STACK_LIM=0x048, CSTACK_LIM=0x04C, N_GLOBALS=0x050, TABLE_LEN=0x054, MEM=0x058,
         CAP_LO=0x060, CAP_HI=0x064, HC_KIND=0x068, HC_IDX=0x06C, HC_NARGS=0x070,
         HC_NRES=0x074, CODE_MAX=0x078, STACK_MAX=0x07C, CSTACK_MAX=0x080,
         GLOBALS_MAX=0x084, TABLE_MAX=0x088, MEM_MAX=0x08C, CYC_LO=0x090, CYC_HI=0x094,
         FILL_ADDR=0x098, FILL_LEN=0x09C, SIG_LO=0x0A0, SIG_HI=0x0A4, STOP_LO=0x0A8,
         STOP_HI=0x0AC, BUILD=0x0B0)
CMD_INVOKE, CMD_RESUME, CMD_HALT, CMD_FILL = 1, 2, 3, 4
S_READY, S_RUNNING, S_DONE, S_TRAPPED, S_HOSTCALL, S_HALTED = range(6)
CTRL_STEP, CTRL_FUEL, CTRL_STOP = 1, 2, 4
CORE_ID = 0x57505531
CAPS = ("CODE_MAX", "STACK_MAX", "CSTACK_MAX", "GLOBALS_MAX", "TABLE_MAX", "MEM_MAX")


class ReplayEnd(Exception):
    """The recorded run stopped here (the original host function raised)."""


class HostAbort(Exception):
    """The host could not complete a host call (wrong result count, log exhausted)."""


class Mismatch(AssertionError):
    pass


@dataclass(frozen=True)
class Outcome:
    kind: str                      # ok, trap, halted, aborted
    values: tuple = ()
    trap: int = 0
    pc: int = 0
    retired: int = 0

    def __str__(self):
        if self.kind == "ok":
            return f"ok {[hex(v) for v in self.values]}"
        if self.kind == "trap":
            return f"trap {Trap(self.trap).name} pc={self.pc:#x} retired={self.retired}"
        return f"{self.kind} pc={self.pc:#x}"


# ------------------------------------------------------------------------ transports
class Transport:
    """32-bit accesses at host-port addresses. Subclasses may speed up the block ops."""

    def read(self, addr: int) -> int:
        raise NotImplementedError

    def write(self, addr: int, value: int) -> None:
        raise NotImplementedError

    def read_block(self, addr: int, n: int) -> list[int]:
        return [self.read(addr + 4 * i) for i in range(n)]

    def write_block(self, addr: int, words) -> None:
        for i, w in enumerate(words):
            self.write(addr + 4 * i, w)

    def wait_stop(self, timeout_s: float) -> bool:
        """Wait until the context is not RUNNING; False on timeout."""
        end = time.monotonic() + timeout_s
        while self.read(REG | R["STATE"]) == S_RUNNING:
            if time.monotonic() > end:
                return False
        return True


class MMIOTransport(Transport):
    """The AXI-Lite window on the board, through a PYNQ MMIO object (or any object
    with a uint32 numpy `array` over the window). Element-wise accesses only: bulk
    numpy copies may use wide or unaligned loads, which fault on device memory."""

    def __init__(self, mmio):
        self.a = mmio.array

    def read(self, addr: int) -> int:
        return int(self.a[addr >> 2])

    def write(self, addr: int, value: int) -> None:
        self.a[addr >> 2] = value & M32

    def read_block(self, addr: int, n: int) -> list[int]:
        a, b = self.a, addr >> 2
        return [int(a[i]) for i in range(b, b + n)]

    def write_block(self, addr: int, words) -> None:
        a, b = self.a, addr >> 2
        for i, w in enumerate(words):
            a[b + i] = w


# ------------------------------------------------------------------------ device
@dataclass
class HostEvent:
    retired: int                   # RETIRED when the core stopped for the host call
    kind: int                      # 0 import, 1 memory.grow
    index: int
    args: tuple
    results: tuple


@dataclass
class Snapshot:
    """The whole architectural state of the context (taken while not running)."""
    regs: dict
    stack: list
    cstack: list
    globals: list
    mem: list
    retired: int
    log_len: int                   # host-call log length at the time

    @property
    def state(self) -> int:
        return self.regs["STATE"]


class Device:
    """One WPU context: the manager's view (load, call, host calls, debug)."""

    # registers a snapshot saves and restores (order matters: STATE last)
    SNAP_REGS = ("CTRL", "ENTRY", "PC", "FP", "NLOC", "SP", "CSP", "RET_LO", "RET_HI",
                 "FUEL_LO", "FUEL_HI", "CODE_LEN", "STACK_LIM", "CSTACK_LIM", "N_GLOBALS",
                 "TABLE_LEN", "MEM", "CAP_LO", "CAP_HI", "SIG_LO", "SIG_HI", "STOP_LO",
                 "STOP_HI", "TRAP", "TRAP_PC", "STATE")

    def __init__(self, t: Transport, clock_hz: float = 100e6):
        self.t = t
        self.clock_hz = clock_hz
        self.mem_high = 0           # highest linear-memory byte ever made accessible
        self.mem_max_pages = 0
        self.imports: dict = {}
        self.result_types: dict = {}
        self.log: list[HostEvent] = []      # every host-call response, in order
        self.replay_log: dict[int, HostEvent] | None = None   # answers when re-executing
        self.caps = {k: self.reg(k) for k in CAPS}

    # ------------------------------------------------------------ register access
    def rd(self, addr: int) -> int:
        return self.t.read(addr)

    def wr(self, addr: int, v: int) -> None:
        self.t.write(addr, v & M32)

    def reg(self, name: str) -> int:
        return self.t.read(REG | R[name])

    def set(self, name: str, v: int) -> None:
        self.t.write(REG | R[name], v & M32)

    def reg64(self, name: str) -> int:
        return self.reg(name + "_LO") | self.reg(name + "_HI") << 32

    def set64(self, name: str, v: int) -> None:
        self.set(name + "_LO", v & M32)
        self.set(name + "_HI", (v >> 32) & M32)

    def rd64(self, base: int, i: int) -> int:
        lo, hi = self.t.read_block(base + 8 * i, 2)
        return lo | hi << 32

    def wr64(self, base: int, i: int, v: int) -> None:
        self.t.write_block(base + 8 * i, (v & M32, (v >> 32) & M32))

    def rd64_block(self, base: int, n: int) -> list[int]:
        w = self.t.read_block(base, 2 * n)
        return [w[2 * i] | w[2 * i + 1] << 32 for i in range(n)]

    def wr64_block(self, base: int, values) -> None:
        words = []
        for v in values:
            words += (v & M32, (v >> 32) & M32)
        self.t.write_block(base, words)

    def fill_zero(self, addr: int, n: int) -> None:
        if n > 0:
            self.set("FILL_ADDR", addr)
            self.set("FILL_LEN", n)
            self.set("CMD", CMD_FILL)

    def info(self) -> dict:
        d = {k: self.reg(k) for k in ("ID", "VERSION", "BUILD")}
        d.update(self.caps)
        return d

    @property
    def state(self) -> int:
        return self.reg("STATE")

    @property
    def retired(self) -> int:
        return self.reg64("RET")

    @property
    def cycles(self) -> int:
        lo = self.reg("CYC_LO")
        return lo | self.reg("CYC_HI") << 32       # may tear across a carry; good enough

    # ------------------------------------------------------------ loading
    def load(self, ctx: Context, import_cap: int, imports: dict) -> None:
        """Load an instantiated model context's state (the manager's job)."""
        img = ctx.image
        code = bytes(img.code) + b"\0" * (-len(img.code) % 4)
        if self.state == S_RUNNING:
            self.set("CMD", CMD_HALT)
            self.t.wait_stop(1.0)
        self.set("STATE", S_READY)
        self.t.write_block(CODE, [int.from_bytes(code[i:i + 4], "little")
                                  for i in range(0, len(code), 4)])
        self.set("CODE_LEN", len(img.code))
        self.wr64_block(GLOBALS, [g & M64 for g in ctx.globals])
        self.set("N_GLOBALS", len(ctx.globals))
        self.wr64_block(TABLE, [(pc & M32) | (tid & 0xFFFF) << 32 for pc, tid in ctx.table])
        self.set("TABLE_LEN", len(ctx.table))
        n = len(ctx.mem)
        self.fill_zero(0, min(self.mem_high, n) if self.mem_high else n)
        mem = bytes(ctx.mem)
        for i in range(0, n, 4):
            w = int.from_bytes(mem[i:i + 4], "little")
            if w:
                self.wr(MEM + i, w)
        self.set("MEM", n)
        self.mem_high = max(self.mem_high, n)
        self.mem_max_pages = ctx.mem_max_pages
        self.set("STACK_LIM", ctx.stack_slots)
        self.set("CSTACK_LIM", ctx.call_depth)
        cap = import_cap & sum(1 << k for k in imports if k < 64)
        self.set64("CAP", cap)
        self.set64("RET", ctx.retired)
        self.imports = imports
        self.result_types = {im.wasm_index: img.types[im.type_id].results
                             for im in img.imports}
        self.log = []
        self.replay_log = None

    # ------------------------------------------------------------ calls
    def prepare(self, entry: int, args, ptypes, fuel: int | None, ctrl: int = 0) -> None:
        """Set up an INVOKE: arguments in stack slots 0.., an empty frame, SIG = 0."""
        self.wr64_block(STACK, [a & (M32 if t == I32 else M64) for a, t in zip(args, ptypes)])
        self.set("SP", len(args))
        self.set("FP", 0)
        self.set("NLOC", 0)
        self.set("CSP", 0)
        self.set64("SIG", 0)
        self.set("CTRL", ctrl | (CTRL_FUEL if fuel is not None else 0))
        if fuel is not None:
            self.set64("FUEL", fuel)
        self.set("ENTRY", entry)

    def run(self, cmd: int, budget: int, step_through: bool = False) -> int:
        """Send INVOKE or RESUME; serve host calls until DONE, TRAPPED or HALTED.
        `budget` is in cycles. Returns the state; raises HostAbort/ReplayEnd."""
        timeout = max(2.0, 20 * budget / self.clock_hz)
        self.set("CMD", cmd)
        while True:
            if not self.t.wait_stop(timeout):
                self.set("CMD", CMD_HALT)
                self.t.wait_stop(1.0)
                raise Mismatch(f"device still running after {budget} cycles "
                               f"(pc {self.reg('PC'):#x}, retired {self.retired})")
            st = self.state
            if st == S_HOSTCALL:
                self._hostcall()
                self.set("CMD", CMD_RESUME)
                continue
            if st == S_HALTED and step_through:
                self.set("CMD", CMD_RESUME)
                continue
            return st

    def outcome(self, st: int, rtypes) -> Outcome:
        if st == S_DONE:
            vals = self.rd64_block(STACK, len(rtypes))
            return Outcome("ok", tuple(v & (M32 if t == I32 else M64)
                                       for v, t in zip(vals, rtypes)))
        if st == S_TRAPPED:
            return Outcome("trap", trap=self.reg("TRAP"), pc=self.reg("TRAP_PC"),
                           retired=self.retired)
        if st == S_HALTED:
            return Outcome("halted", pc=self.reg("PC"))
        raise Mismatch(f"unexpected device state {st}")

    def call(self, entry: int, args, ptypes, rtypes, fuel: int | None = None,
             budget: int = 1 << 32, step: bool = False) -> Outcome:
        self.prepare(entry, args, ptypes, fuel, CTRL_STEP if step else 0)
        try:
            st = self.run(CMD_INVOKE, budget, step_through=step)
        except (ReplayEnd, HostAbort):
            return Outcome("aborted")
        return self.outcome(st, rtypes)

    def _hostcall(self) -> None:
        sp = self.reg("SP")
        ret = self.retired
        logged = self.replay_log.get(ret) if self.replay_log is not None else None
        if self.reg("HC_KIND") == 1:                             # memory.grow
            delta = self.rd(STACK + 8 * sp)
            mem = self.reg("MEM")
            pages = mem // PAGE
            if pages + delta <= self.mem_max_pages:              # the manager's policy
                new = mem + delta * PAGE
                self.fill_zero(mem, min(new, self.mem_high) - mem)
                self.set("MEM", new)
                self.mem_high = max(self.mem_high, new)
                r = pages
            else:
                r = M32
            self.wr64(STACK, sp, r)
            if logged is None:
                self.log.append(HostEvent(ret, 1, 0, (delta,), (r,)))
            elif (logged.kind, logged.args, logged.results) != (1, (delta,), (r,)):
                raise Mismatch(f"re-execution: memory.grow({delta}) = {r} at {ret}, "
                               f"the log has {logged}")
            return
        idx = self.reg("HC_IDX")
        nargs, nres = self.reg("HC_NARGS"), self.reg("HC_NRES")
        args = tuple(self.rd64_block(STACK + 8 * sp, nargs))
        if logged is not None:                   # re-execution: answer from the log
            if (logged.kind, logged.index, logged.args) != (0, idx, args):
                raise Mismatch(f"re-execution made host call {idx}{args} at {ret}, "
                               f"the log has {logged.index}{logged.args}")
            self.wr64_block(STACK + 8 * sp, logged.results)
            return
        if idx not in self.imports:
            raise Mismatch(f"device made host call {idx}, which the manager did not grant")
        rtypes = self.result_types.get(idx, ())
        res = [v & (M32 if t == I32 else M64)
               for v, t in zip(self.imports[idx](list(args)), rtypes)]
        if len(res) != nres:
            raise HostAbort(f"host function {idx} returned {len(res)} values, expected {nres}")
        self.wr64_block(STACK + 8 * sp, res)
        self.log.append(HostEvent(ret, 0, idx, args, tuple(res)))

    # ------------------------------------------------------------ checkpoints
    def snapshot(self) -> Snapshot:
        st = self.state
        if st in (S_RUNNING, S_HOSTCALL):
            raise RuntimeError("snapshot needs a stopped context (READY/DONE/TRAPPED/HALTED)")
        regs = {k: self.reg(k) for k in self.SNAP_REGS}
        mem = self.t.read_block(MEM, regs["MEM"] // 4)
        return Snapshot(regs, self.rd64_block(STACK, regs["SP"]),
                        self.rd64_block(CSTACK, regs["CSP"]),
                        self.rd64_block(GLOBALS, regs["N_GLOBALS"]), mem,
                        regs["RET_LO"] | regs["RET_HI"] << 32, len(self.log))

    def restore(self, s: Snapshot) -> None:
        if self.state == S_RUNNING:
            raise RuntimeError("restore needs a stopped context")
        self.set("STATE", S_READY)
        for k in self.SNAP_REGS[:-3]:                # TRAP/TRAP_PC are read-only
            self.set(k, s.regs[k])
        self.wr64_block(STACK, s.stack)
        self.wr64_block(CSTACK, s.cstack)
        self.wr64_block(GLOBALS, s.globals)
        self.t.write_block(MEM, s.mem)
        self.mem_high = max(self.mem_high, s.regs["MEM"])
        if s.state == S_HALTED:
            self.set("STATE", S_HALTED)


# ------------------------------------------------------------------------ debugging
class Session:
    """Debug one call on a loaded device: step, run to, checkpoints, reverse step.

    Every stop is an instruction boundary, numbered by RETIRED. Checkpoints are full
    snapshots. Going back restores the nearest earlier checkpoint and re-executes up
    to the target with STOP; host calls on the way are answered from the log, so the
    re-execution is exact (record/replay, D-019/D-020)."""

    def __init__(self, dev: Device, entry: int, args, ptypes, fuel: int | None = None,
                 checkpoint_every: int = 1000, budget: int = 1 << 40):
        self.dev = dev
        self.every = checkpoint_every
        self.budget = budget
        dev.prepare(entry, args, ptypes, fuel, CTRL_STEP)
        st = dev.run(CMD_INVOKE, budget)     # halts at the entry, before any instruction
        self.checkpoints: dict[int, Snapshot] = {}
        self.state = st
        if st == S_HALTED:
            self.checkpoint()
        self.start = dev.retired

    @property
    def retired(self) -> int:
        return self.dev.retired

    @property
    def pc(self) -> int:
        return self.dev.reg("PC")

    def checkpoint(self) -> Snapshot:
        s = self.dev.snapshot()
        self.checkpoints[s.retired] = s
        return s

    def _go(self, ctrl: int, stop: int | None = None) -> int:
        d = self.dev
        if self.state != S_HALTED:
            raise RuntimeError("the call has finished")
        if stop is not None:
            d.set64("STOP", stop)
        fuel = d.reg("CTRL") & CTRL_FUEL
        d.set("CTRL", ctrl | fuel | (CTRL_STOP if stop is not None else 0))
        d.replay_log = {e.retired: e for e in d.log}
        self.state = d.run(CMD_RESUME, self.budget)
        d.set("CTRL", fuel)
        return self.state

    def step(self, n: int = 1) -> int:
        """Execute n instructions (stops early at the end of the call or a trap)."""
        st = self._go(0, self.retired + n)
        if st == S_HALTED and self.every and self.retired - max(self.checkpoints) >= self.every:
            self.checkpoint()
        return st

    def cont(self) -> int:
        """Run until the call returns, traps, or hits BRK."""
        return self._go(0)

    def goto(self, n: int) -> int:
        """Stop with exactly n instructions retired (n >= the start of the session)."""
        if n < self.start:
            raise ValueError(f"before the start of the session ({self.start})")
        cur = self.retired if self.state == S_HALTED else None
        if cur is not None and n >= cur:
            return self.step(n - cur) if n > cur else self.state
        base = max(r for r in self.checkpoints if r <= n)
        self.dev.restore(self.checkpoints[base])
        self.state = S_HALTED
        if n == base:
            return self.state
        return self.step(n - base)

    def reverse_step(self, n: int = 1) -> int:
        return self.goto(max(self.start, self.retired - n))


# ------------------------------------------------------------------------ replay
def replay_hosts(rec, keys):
    """Host functions that return the recorded results, in order."""
    events = iter([e for e in rec.host_log if e.kind == "call"])

    def make(k):
        def f(args):
            e = next(events, None)
            if e is None:
                raise ReplayEnd()
            if e.index != k or list(e.args) != list(args):
                raise Mismatch(f"host call {k}{tuple(args)} but the log has "
                               f"{e.index}{tuple(e.args)}")
            return list(e.results)
        return f
    return {k: make(k) for k in keys}


def model_outcome(ctx: Context, fn) -> Outcome:
    try:
        return Outcome("ok", tuple(fn()))
    except TrapError as t:
        return Outcome("trap", trap=int(t.code), pc=t.pc & M32, retired=t.retired)
    except Halted as h:
        return Outcome("halted", pc=h.args[0])
    except (ReplayEnd, RuntimeError):            # the host gave up (as Device.call does)
        return Outcome("aborted")


@dataclass
class ReplayStats:
    jobs: int = 0
    calls: int = 0
    retired: int = 0
    cycles: int = 0
    clamped: int = 0               # contexts run with smaller limits than recorded
    skipped: dict = field(default_factory=dict)

    def skip(self, why):
        self.skipped[why] = self.skipped.get(why, 0) + 1


def board_limits(rec, img: Image, caps: dict):
    """The recorded configuration, clamped to the device. None + reason if the image
    itself does not fit (code, table, globals, initial memory)."""
    if len(img.code) > caps["CODE_MAX"]:
        return None, "code too large for the device"
    if (img.table_size or 0) > caps["TABLE_MAX"]:
        return None, "table too large"
    if len(img.globals) > caps["GLOBALS_MAX"]:
        return None, "too many globals"
    pages = caps["MEM_MAX"] // PAGE
    if img.memory is not None and img.memory[0] > pages:
        return None, "initial memory too large"
    lim = (min(rec.stack_slots, caps["STACK_MAX"]), min(rec.call_depth, caps["CSTACK_MAX"]),
           min(rec.max_pages, pages))
    return lim, None


def replay(dev: Device, rec, stats: ReplayStats, check_memory: bool = True) -> None:
    """Run one recorded context on the model and the device, call by call.

    The configuration is the recorded one clamped to the device's capacities, on both
    sides. Raises Mismatch on the first difference."""
    img = Image.from_bytes(rec.image)
    lim, why = board_limits(rec, img, dev.caps)
    if lim is None:
        stats.skip(why)
        return
    stack_slots, call_depth, max_pages = lim
    start = img.start
    img0 = dataclasses.replace(img, start=None)
    try:
        ctx = Context(img0, imports=replay_hosts(rec, rec.import_keys),
                      import_cap=rec.import_cap, stack_slots=stack_slots,
                      call_depth=call_depth, max_pages=max_pages, sign=True)
    except (TrapError, ValueError):
        stats.skip("instantiation fails in the manager")
        return
    calls = list(rec.calls)
    if start is not None and (not calls or calls[0].wasm_index != start):
        stats.skip("start call missing from record")
        return
    dev.load(ctx, rec.import_cap, replay_hosts(rec, rec.import_keys))
    stats.jobs += 1
    stats.clamped += lim != (rec.stack_slots, rec.call_depth, rec.max_pages)
    for n, c in enumerate(calls):
        f = img.func_by_wasm_index(c.wasm_index)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        ft = img.types[f.type_id]
        if len(c.args) != len(ft.params):
            continue                                    # the model rejected it (ValueError)
        what = f"{rec.name} call {n} func {c.wasm_index}{tuple(c.args)}"
        before = ctx.retired
        ctx.fuel = c.fuel
        ctx.signature = 0
        mo = model_outcome(ctx, lambda: ctx.call_index(c.wasm_index, c.args))
        budget = 400 * (ctx.retired - before + 10) + 4 * stack_slots
        cyc0 = dev.cycles
        ro = dev.call(entry, c.args, ft.params, ft.results, c.fuel, budget)
        stats.cycles += dev.cycles - cyc0
        if str(mo) != str(ro):
            raise Mismatch(f"{what}: model {mo}, device {ro}")
        stats.calls += 1
        stats.retired += ctx.retired - before
        if mo.kind == "aborted":
            return                                      # the host stopped this run
        sig = dev.reg64("SIG")
        if sig != ctx.signature:
            raise Mismatch(f"{what}: commit signature model {ctx.signature:#018x}, "
                           f"device {sig:#018x} (the commit logs differ)")
        if dev.retired != ctx.retired:
            raise Mismatch(f"{what}: retired model {ctx.retired}, device {dev.retired}")
        if dev.reg("MEM") != len(ctx.mem):
            raise Mismatch(f"{what}: memory size model {len(ctx.mem)}, device {dev.reg('MEM')}")
        for i, (g, rg) in enumerate(zip(ctx.globals, dev.rd64_block(GLOBALS, len(ctx.globals)))):
            if rg != g & M64:
                raise Mismatch(f"{what}: global {i} model {g:#x}, device {rg:#x}")
        if mo.kind == "halted":
            return
    if check_memory:
        compare_memory(dev, ctx, rec.name)


def compare_memory(dev: Device, ctx: Context, what: str) -> None:
    mem = bytes(ctx.mem)
    words = dev.t.read_block(MEM, len(mem) // 4)
    for i, w in enumerate(words):
        m = int.from_bytes(mem[4 * i:4 * i + 4], "little")
        if w != m:
            raise Mismatch(f"{what}: memory word {4 * i:#x} model {m:#x}, device {w:#x}")


# ------------------------------------------------------------------------ convenience
class Program:
    """A Wasm module instantiated on the device (for scripts and notebooks).

    `imports` maps "module.name" (or the import's function index) to a Python
    function taking a list of ints and returning a list of ints. The manager
    instantiates (data, element segments, globals) with the model's code, loads the
    result, and runs the start function on the device."""

    def __init__(self, dev: Device, module, imports: dict | None = None,
                 stack_slots: int | None = None, call_depth: int | None = None,
                 max_pages: int | None = None):
        if isinstance(module, (bytes, bytearray)):
            from .convert import convert
            module = convert(bytes(module))
        img: Image = module
        by_name = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
        self.host = {by_name.get(k, k): f for k, f in (imports or {}).items()}
        caps = dev.caps
        ctx = Context(dataclasses.replace(img, start=None), imports=self.host,
                      stack_slots=min(stack_slots or caps["STACK_MAX"], caps["STACK_MAX"]),
                      call_depth=min(call_depth or caps["CSTACK_MAX"], caps["CSTACK_MAX"]),
                      max_pages=min(max_pages or 65536, caps["MEM_MAX"] // PAGE))
        self.dev, self.image = dev, img
        dev.load(ctx, ctx.import_cap, self.host)
        if img.start is not None:
            self.call_index(img.start, [])

    def _func(self, name_or_index):
        idx = (self.image.export(name_or_index).index if isinstance(name_or_index, str)
               else name_or_index)
        f = self.image.func_by_wasm_index(idx)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        return entry, self.image.types[f.type_id]

    def call_index(self, idx, args, fuel: int | None = None) -> Outcome:
        entry, ft = self._func(idx)
        return self.dev.call(entry, list(args), ft.params, ft.results, fuel)

    def invoke(self, name: str, *args, fuel: int | None = None) -> list[int]:
        """Call an export; returns its results or raises TrapError."""
        o = self.call_index(name, args, fuel)
        if o.kind == "ok":
            return list(o.values)
        if o.kind == "trap":
            raise TrapError(Trap(o.trap), o.pc, o.retired, self.image.pcmap.get(o.pc))
        raise RuntimeError(f"{name}: {o}")

    def debug(self, name: str, *args, fuel: int | None = None,
              checkpoint_every: int = 1000) -> Session:
        """Start a debug session halted at the entry of export `name`."""
        entry, ft = self._func(name)
        return Session(self.dev, entry, list(args), ft.params, fuel, checkpoint_every)

    def memory_read(self, addr: int, n: int) -> bytes:
        a0 = addr & ~3
        words = self.dev.t.read_block(MEM + a0, (addr + n - a0 + 3) // 4)
        raw = b"".join(w.to_bytes(4, "little") for w in words)
        return raw[addr - a0:addr - a0 + n]
