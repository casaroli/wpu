"""SimTransport: drives rtl/core/wpu_core.sv in a cocotb simulation, acting as the manager.

The same register protocol will run over AXI-Lite on the board (BoardTransport, M3).
Also the lockstep replayer: a recorded model context (tests/common/record.py) runs on
the reference model and on the RTL side by side; every retired instruction's commit-log
line, every call outcome and the context state must match exactly.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

from cocotb.triggers import ClockCycles, FallingEdge, First, Timer

from wpu import isa
from wpu.image import I32, Image, Import
from wpu.isa import Trap
from wpu.model import HOST_RETURN, PAGE, Context, Halted, TrapError

M32, M64 = (1 << 32) - 1, (1 << 64) - 1

# regions and registers (rtl/core/wpu_core.sv)
REG, CODE, STACK, CSTACK, GLOBALS, TABLE, MEM = (0x00 << 24, 0x01 << 24, 0x02 << 24,
                                                 0x03 << 24, 0x04 << 24, 0x05 << 24, 0x08 << 24)
R = dict(ID=0x000, VERSION=0x004, STATE=0x008, TRAP=0x00C, TRAP_PC=0x010, CMD=0x014,
         CTRL=0x018, ENTRY=0x01C, PC=0x020, FP=0x024, NLOC=0x028, SP=0x02C, CSP=0x030,
         RET_LO=0x034, RET_HI=0x038, FUEL_LO=0x03C, FUEL_HI=0x040, CODE_LEN=0x044,
         STACK_LIM=0x048, CSTACK_LIM=0x04C, N_GLOBALS=0x050, TABLE_LEN=0x054, MEM=0x058,
         CAP_LO=0x060, CAP_HI=0x064, HC_KIND=0x068, HC_IDX=0x06C, HC_NARGS=0x070,
         HC_NRES=0x074, CODE_MAX=0x078, STACK_MAX=0x07C, CSTACK_MAX=0x080,
         GLOBALS_MAX=0x084, TABLE_MAX=0x088, MEM_MAX=0x08C, CYC_LO=0x090, CYC_HI=0x094,
         FILL_ADDR=0x098, FILL_LEN=0x09C)
CMD_INVOKE, CMD_RESUME, CMD_HALT, CMD_FILL = 1, 2, 3, 4
S_READY, S_RUNNING, S_DONE, S_TRAPPED, S_HOSTCALL, S_HALTED = range(6)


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


class SimCore:
    """Host side of one WPU context in simulation (the manager role)."""

    def __init__(self, dut, trace_path: Path | None = None):
        self.dut = dut
        self.clk = dut.clk
        self.trace_f = open(trace_path) if trace_path else None
        self.mem_high = 0           # highest linear-memory byte ever made accessible
        self.mem_max_pages = 0
        self.imports = {}
        self.ops = 0

    # ---------------------------------------------------------------- host port
    async def _xfer(self, we: bool, addr: int, data: int = 0) -> int:
        d = self.dut
        await FallingEdge(self.clk)
        d.h_valid.value = 1
        d.h_we.value = int(we)
        d.h_addr.value = addr
        d.h_wdata.value = data & M32
        while True:
            await FallingEdge(self.clk)
            if d.h_ready.value:
                break
        d.h_valid.value = 0
        self.ops += 1
        return int(d.h_rdata.value)

    async def rd(self, addr: int) -> int:
        return await self._xfer(False, addr)

    async def wr(self, addr: int, data: int):
        await self._xfer(True, addr, data)

    async def reg(self, name: str) -> int:
        return await self.rd(REG | R[name])

    async def set(self, name: str, v: int):
        await self.wr(REG | R[name], v)

    async def rd64(self, base: int, i: int) -> int:
        lo = await self.rd(base + 8 * i)
        hi = await self.rd(base + 8 * i + 4)
        return lo | hi << 32

    async def wr64(self, base: int, i: int, v: int):
        await self.wr(base + 8 * i, v & M32)
        await self.wr(base + 8 * i + 4, (v >> 32) & M32)

    async def fill_zero(self, addr: int, n: int):
        if n > 0:
            await self.set("FILL_ADDR", addr)
            await self.set("FILL_LEN", n)
            await self.set("CMD", CMD_FILL)

    async def reset(self):
        d = self.dut
        d.h_valid.value = 0
        d.h_we.value = 0
        d.h_addr.value = 0
        d.h_wdata.value = 0
        d.rst_n.value = 0
        await ClockCycles(self.clk, 3)
        d.rst_n.value = 1
        await ClockCycles(self.clk, 2)

    async def caps(self) -> dict[str, int]:
        return {k: await self.reg(k) for k in
                ("CODE_MAX", "STACK_MAX", "CSTACK_MAX", "GLOBALS_MAX", "TABLE_MAX", "MEM_MAX")}

    # ---------------------------------------------------------------- loading
    async def load(self, ctx: Context, import_cap: int, imports: dict):
        """Load an instantiated model context's state (the manager's job)."""
        img = ctx.image
        code = bytes(img.code) + b"\0" * (-len(img.code) % 4)
        await self.set("STATE", S_READY)
        for i in range(0, len(code), 4):
            await self.wr(CODE + i, int.from_bytes(code[i:i + 4], "little"))
        await self.set("CODE_LEN", len(img.code))
        for i, g in enumerate(ctx.globals):
            await self.wr64(GLOBALS, i, g)
        await self.set("N_GLOBALS", len(ctx.globals))
        for i, (pc, tid) in enumerate(ctx.table):
            await self.wr64(TABLE, i, (pc & M32) | (tid & 0xFFFF) << 32)
        await self.set("TABLE_LEN", len(ctx.table))
        n = len(ctx.mem)
        await self.fill_zero(0, min(self.mem_high, n))
        mem = bytes(ctx.mem)
        for i in range(0, n, 4):
            w = int.from_bytes(mem[i:i + 4], "little")
            if w:
                await self.wr(MEM + i, w)
        await self.set("MEM", n)
        self.mem_high = max(self.mem_high, n)
        self.mem_max_pages = ctx.mem_max_pages
        await self.set("STACK_LIM", ctx.stack_slots)
        await self.set("CSTACK_LIM", ctx.call_depth)
        cap = import_cap & sum(1 << k for k in imports if k < 64)
        await self.set("CAP_LO", cap & M32)
        await self.set("CAP_HI", cap >> 32)
        await self.set("RET_LO", ctx.retired & M32)
        await self.set("RET_HI", ctx.retired >> 32)
        self.imports = imports
        self.result_types = {im.wasm_index: img.types[im.type_id].results for im in img.imports}

    # ---------------------------------------------------------------- calls
    async def wait_stop(self, budget: int):
        if self.dut.o_running.value:
            await First(FallingEdge(self.dut.o_running), Timer(10 * budget, unit="ns"))
            if self.dut.o_running.value:
                raise Mismatch(f"RTL still running after {budget} cycles")
        return await self.reg("STATE")

    async def call(self, entry: int, args: list[int], ptypes, rtypes, fuel: int | None,
                   budget: int, step: bool = False) -> Outcome:
        for i, (a, t) in enumerate(zip(args, ptypes)):
            await self.wr64(STACK, i, a & (M32 if t == I32 else M64))
        await self.set("SP", len(args))
        await self.set("FP", 0)
        await self.set("NLOC", 0)
        await self.set("CSP", 0)
        await self.set("CTRL", (int(fuel is not None) << 1) | int(step))
        if fuel is not None:
            await self.set("FUEL_LO", fuel & M32)
            await self.set("FUEL_HI", fuel >> 32)
        await self.set("ENTRY", entry)
        await self.set("CMD", CMD_INVOKE)
        while True:
            st = await self.wait_stop(budget)
            if st == S_DONE:
                vals = []
                for i, t in enumerate(rtypes):
                    vals.append(await self.rd64(STACK, i) & (M32 if t == I32 else M64))
                return Outcome("ok", tuple(vals))
            if st == S_TRAPPED:
                ret = await self.reg("RET_LO") | await self.reg("RET_HI") << 32
                return Outcome("trap", trap=await self.reg("TRAP"),
                               pc=await self.reg("TRAP_PC"), retired=ret)
            if st == S_HALTED:
                if step:
                    await self.set("CMD", CMD_RESUME)
                    continue
                return Outcome("halted", pc=await self.reg("PC"))
            if st == S_HOSTCALL:
                try:
                    await self._hostcall()
                except (ReplayEnd, HostAbort):
                    return Outcome("aborted")
                continue
            raise Mismatch(f"unexpected RTL state {st}")

    async def _hostcall(self):
        sp = await self.reg("SP")
        if await self.reg("HC_KIND") == 1:                       # memory.grow
            delta = await self.rd(STACK + 8 * sp)
            old = await self.reg("MEM")
            pages = old // PAGE
            if pages + delta <= self.mem_max_pages:
                new = old + delta * PAGE
                await self.fill_zero(old, min(new, self.mem_high) - old)
                await self.set("MEM", new)
                self.mem_high = max(self.mem_high, new)
                r = pages
            else:
                r = M32
            await self.wr64(STACK, sp, r)
        else:
            idx = await self.reg("HC_IDX")
            if idx not in self.imports:
                raise Mismatch(f"RTL made host call {idx}, which the manager did not grant")
            nargs = await self.reg("HC_NARGS")
            nres = await self.reg("HC_NRES")
            args = [await self.rd64(STACK, sp + i) for i in range(nargs)]
            rtypes = self.result_types.get(idx, ())
            res = [v & (M32 if t == I32 else M64)
                   for v, t in zip(self.imports[idx](list(args)), rtypes)]
            if len(res) != nres:
                raise HostAbort(f"host function {idx} returned {len(res)} values, expected {nres}")
            for j, v in enumerate(res):
                await self.wr64(STACK, sp + j, v)
        await self.set("CMD", CMD_RESUME)

    def trace_lines(self) -> list[str]:
        return self.trace_f.read().splitlines() if self.trace_f else []


# -------------------------------------------------------------------- lockstep replay
def parse_trace(line: str):
    """Normalise one commit-log line (model or RTL) to comparable values."""
    t = line.split()
    out = [int(t[0]), int(t[1], 16), t[2], int(t[3][3:])]
    tos = t[4][4:]
    out.append(None if tos == "-" else int(tos, 16))
    if len(t) > 5:
        addr, rest = t[5][2:].split("]/")
        size, val = rest.split("=")
        out += [int(addr, 16), int(size), int(val, 16)]
    return tuple(out)


def compare_traces(model_lines: list[str], rtl_lines: list[str], what: str):
    for i, (m, r) in enumerate(zip(model_lines, rtl_lines)):
        if parse_trace(m) != parse_trace(r):
            ctx = "\n".join(f"    model {a}" for a in model_lines[max(0, i - 4):i])
            raise Mismatch(f"{what}: commit log differs at line {i}:\n{ctx}\n"
                           f"  model: {m}\n  rtl:   {r}")
    if len(model_lines) != len(rtl_lines):
        n = min(len(model_lines), len(rtl_lines))
        extra = (model_lines if len(model_lines) > n else rtl_lines)[n:n + 3]
        raise Mismatch(f"{what}: commit log lengths differ: model {len(model_lines)}, "
                       f"rtl {len(rtl_lines)}; next: {extra}")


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


@dataclass
class ReplayStats:
    jobs: int = 0
    calls: int = 0
    retired: int = 0
    skipped: dict = dataclasses.field(default_factory=dict)

    def skip(self, why):
        self.skipped[why] = self.skipped.get(why, 0) + 1


def fits(rec, img: Image, caps: dict) -> str | None:
    if len(img.code) > caps["CODE_MAX"]:
        return "code too large for the RTL configuration"
    if (img.table_size or 0) > caps["TABLE_MAX"]:
        return "table too large"
    if len(img.globals) > caps["GLOBALS_MAX"]:
        return "too many globals"
    if rec.stack_slots > caps["STACK_MAX"] or rec.call_depth > caps["CSTACK_MAX"]:
        return "stack configuration too large"
    if img.memory is not None:
        mx = img.memory[1] if img.memory[1] is not None else 65536
        if min(mx, rec.max_pages) * PAGE > caps["MEM_MAX"]:
            return "memory too large"
    return None


def model_outcome(ctx: Context, fn) -> Outcome:
    try:
        return Outcome("ok", tuple(fn()))
    except TrapError as t:
        return Outcome("trap", trap=int(t.code), pc=t.pc & M32, retired=t.retired)
    except Halted as h:
        return Outcome("halted", pc=h.args[0])
    except (ReplayEnd, RuntimeError):            # the host gave up (as SimCore.call does)
        return Outcome("aborted")


async def replay(sim: SimCore, rec, caps: dict, stats: ReplayStats, step: bool = False,
                 hosts=None):
    """Run one recorded context on the model and the RTL in lockstep.

    hosts() returns a fresh import dict; by default the recorded host log is replayed."""
    if hosts is None:
        hosts = lambda: replay_hosts(rec, rec.import_keys)  # noqa: E731
    img = Image.from_bytes(rec.image)
    why = fits(rec, img, caps)
    if why:
        stats.skip(why)
        return
    start = img.start
    img0 = dataclasses.replace(img, start=None)
    m_hosts = hosts()
    lines: list[str] = []
    try:
        ctx = Context(img0, imports=m_hosts, import_cap=rec.import_cap,
                      stack_slots=rec.stack_slots, call_depth=rec.call_depth,
                      max_pages=rec.max_pages, trace=lines.append)
    except (TrapError, ValueError):
        stats.skip("instantiation fails in the manager")
        return
    await sim.load(ctx, rec.import_cap, hosts())
    sim.trace_lines()                                   # discard anything pending
    stats.jobs += 1
    calls = list(rec.calls)
    if start is not None and (not calls or calls[0].wasm_index != start):
        stats.skip("start call missing from record")
        return
    for n, c in enumerate(calls):
        f = img.func_by_wasm_index(c.wasm_index)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        ft = img.types[f.type_id]
        if len(c.args) != len(ft.params):
            continue                                    # the model rejected it (ValueError)
        what = f"{rec.name} call {n} func {c.wasm_index}{tuple(c.args)}"
        before = ctx.retired
        lines.clear()
        ctx.fuel = c.fuel
        mo = model_outcome(ctx, lambda: ctx.call_index(c.wasm_index, c.args))
        budget = 400 * (ctx.retired - before + 10) + 4 * rec.stack_slots
        ro = await sim.call(entry, c.args, ft.params, ft.results, c.fuel, budget, step=step)
        compare_traces(lines, sim.trace_lines(), what)
        if str(mo) != str(ro):
            raise Mismatch(f"{what}: model {mo}, rtl {ro}")
        stats.calls += 1
        stats.retired += ctx.retired - before
        if mo.kind == "aborted":
            return                                      # the host stopped this run
        rret = await sim.reg("RET_LO") | await sim.reg("RET_HI") << 32
        if rret != ctx.retired:
            raise Mismatch(f"{what}: retired model {ctx.retired}, rtl {rret}")
        if await sim.reg("MEM") != len(ctx.mem):
            raise Mismatch(f"{what}: memory size model {len(ctx.mem)}, rtl {await sim.reg('MEM')}")
        for i, g in enumerate(ctx.globals):
            rg = await sim.rd64(GLOBALS, i)
            if rg != g & M64:
                raise Mismatch(f"{what}: global {i} model {g:#x}, rtl {rg:#x}")
        if mo.kind == "halted":
            return


async def compare_memory(sim: SimCore, ctx: Context, what: str):
    """Read back all of linear memory (slow: use on small cases)."""
    mem = bytes(ctx.mem)
    for i in range(0, len(mem), 4):
        w = await sim.rd(MEM + i)
        if w != int.from_bytes(mem[i:i + 4], "little"):
            raise Mismatch(f"{what}: memory word {i:#x} model "
                           f"{int.from_bytes(mem[i:i + 4], 'little'):#x}, rtl {w:#x}")


__all__ = ["SimCore", "replay", "ReplayStats", "Mismatch", "compare_memory", "HOST_RETURN",
           "isa"]
