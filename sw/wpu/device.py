"""Manager side of the WPU over its host port (M3; contexts and isolation in M4).

`Wpu` is the chip: identity, pool sizes, the scheduler, breakpoints and watchpoints,
and the allocator that gives each context its own region of every pool. `Device` is
one hardware context: load a module, call, serve host calls, debug. Both drive
rtl/core/wpu_core.sv through a `Transport` of 32-bit reads and writes at host-port
addresses. On the board the transport is the PYNQ MMIO window of the AXI-Lite shell
(`MMIOTransport`); in simulation, the tests drive the same core through cocotb
(tests/common/simcore.py, tests/rtl/test_shell.py). The code here is synchronous and
runs unchanged on both (Python >= 3.10, no dependencies beyond wpu itself).

Several contexts run at once: give each its own thread (`run_parallel`). A `Device`
touches only its own registers and regions, so the threads need no locks.

Also here:
- `replay()`: run a recorded model context (tests/common/record.py) on the model and
  a device call by call. Each call's outcome, the retired count, the commit signature
  (SIG: a hash of the whole commit log, debugging.md), the globals, the memory size
  and at the end all of linear memory must match.
- `Session`: debugging a call. Step, run to an instruction, checkpoint, and reverse
  step: restore the nearest checkpoint and re-execute to the target with the host
  calls answered from the host-call log (D-017, D-019, D-020).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import threading
import time
from typing import Callable
from dataclasses import dataclass, field

from . import bulk, flt
from .bulk import Parked
from .image import (BULK_IMPORT, BULK_NAME, FLOAT_IMPORT, FLOAT_MODULE, FLOAT_NAME, I64, MORE_IMPORT, Image, Import,
                    uses_internal, vmask)
from .isa import Trap
from .model import FLOAT_TRAPS, PAGE, Context, Halted, Preempted, TrapError

M32, M64 = (1 << 32) - 1, (1 << 64) - 1

# regions (address bits [27:24]); pool addresses are physical
REG, CODE, STACK, CSTACK, GLOBALS, TABLE, MEM = (0x0 << 24, 0x1 << 24, 0x2 << 24,
                                                 0x3 << 24, 0x4 << 24, 0x5 << 24, 0x8 << 24)
# global registers (rtl/core/wpu_core.sv, docs/core.md)
G = dict(ID=0x000, VERSION=0x004, NCTX=0x008, BUILD=0x00C, CODE_MAX=0x010, STACK_MAX=0x014,
         CSTACK_MAX=0x018, GLOBALS_MAX=0x01C, TABLE_MAX=0x020, MEM_MAX=0x024, CYC_LO=0x028,
         CYC_HI=0x02C, QUANTUM=0x030, CUR=0x034, STATES0=0x038, STATES1=0x03C,
         FENCE=0x040, SWITCHES=0x044, FILL_BUSY=0x048, NDBG=0x04C, DDR_BASE=0x050,
         DDR_SIZE=0x054, MCACHE=0x058, MEM_WIN=0x05C,
         ICACHE=0x060, IC_FILLS=0x064, IRQ_EN=0x068, IRQ_PEND=0x06C, CODE_OFF=0x070,
         PORT_BASE=0x074, SWAIT=0x078, NKW=0x07C, KW=0x080,
         SLOTS=0x0C0, SLOT_LEN=0x0C4, SLOT_PAD=0x0C8, SCHED_N=0x0CC, SCHED0=0x0D0,
         SCHED1=0x0D4, SLOT_AT_LO=0x0D8, SLOT_AT_HI=0x0DC, SLOT_LATE=0x0E0, SW_MAX=0x0E4,
         PORT_DOM=0x0E8, ENGINE=0x0EC, CALLS=0x0F0, FEATURES=0x0F4, XLINK=0x0F8)
# SLOTS... (VERSION 11, D-089): SLOTS [0] on, read [1] a domain runs, [7:4] the slot's
# domain, [11:8] its index; SLOT_LEN and SLOT_PAD in cycles; SCHED_N slots a round and
# SCHED0/1 their domains, 4 bits each; SLOT_AT the cycle the slot's grid started;
# SLOT_LATE slots the pad did not hold; SW_MAX the longest switch (cycles)
BP, WP = 0x100, 0x180           # + 16*i: breakpoint / watchpoint registers
# KW + 4*i: the notify filter's kept-wait address i < NKW (VERSION 10): bit 0 valid, the
# rest a physical address in the window (as WAIT_PA)
# per-context registers: 0x1000 + 0x100*c + offset
CTX_REGS = 0x1000
R = dict(CTX=0x00, STATE=0x08, TRAP=0x0C, TRAP_PC=0x10, CMD=0x14, CTRL=0x18, ENTRY=0x1C,
         PC=0x20, FP=0x24, NLOC=0x28, SP=0x2C, CSP=0x30, RET_LO=0x34, RET_HI=0x38,
         FUEL_LO=0x3C, FUEL_HI=0x40, CODE_LEN=0x44, STACK_LIM=0x48, CSTACK_LIM=0x4C,
         N_GLOBALS=0x50, TABLE_LEN=0x54, MEM=0x58, CAP_LO=0x60, CAP_HI=0x64, HC_KIND=0x68,
         HC_IDX=0x6C, HC_NARGS=0x70, HC_NRES=0x74, CYC_LO=0x90, CYC_HI=0x94,
         FILL_ADDR=0x98, FILL_LEN=0x9C, SIG_LO=0xA0, SIG_HI=0xA4, STOP_LO=0xA8,
         STOP_HI=0xAC, CODE_BASE=0xC0, STACK_BASE=0xC4, CSTACK_BASE=0xC8,
         GLOBALS_BASE=0xCC, TABLE_BASE=0xD0, MEM_BASE=0xD4, DEBUG=0xD8, DBG=0xDC, GEN=0xE0,
         WAIT_PA=0xB0, WAIT_INFO=0xB4, HC=0xB8, GROW=0xBC, DOM=0xE4, FILL_LEFT=0xE8, IMG=0xEC,
         GATES=0xF0, LINK=0xF4, GROUP=0xF8)
CMD_INVOKE, CMD_RESUME, CMD_HALT, CMD_FILL, CMD_WAKE, CMD_PARK = 1, 2, 3, 4, 5, 6
CMD_SAVE, CMD_LOAD = 7, 8                # the save engine (VERSION 12, D-093)
# calls the core makes itself (VERSION 13, D-105): a context's GATES gates follow its table,
# one an import from import 0 on; an OPEN context may be entered through one that names
# its tag (LINK [31:16]). LINK reads [0] open, [1] entered and not returned, [11:8] by whom
CMD_OPEN = 9
S_READY, S_RUNNING, S_DONE, S_TRAPPED, S_HOSTCALL, S_HALTED, S_PREEMPTED, S_WAITING, S_CALLING = range(9)
STATE_NAMES = ("READY", "RUNNING", "DONE", "TRAPPED", "HOSTCALL", "HALTED", "PREEMPTED",
               "WAITING", "CALLING")
# HC_KIND (R2: the rest of a notify; VERSION 15: the rest of a LENT_COPY)
HC_IMPORT, HC_GROW, HC_NOTIFY, HC_LENT = 0, 1, 2, 3
CTRL_STEP, CTRL_FUEL, CTRL_STOP, CTRL_YIELD = 1, 2, 4, 8
DBG_NAMES = {1: "BRK", 2: "STEP", 3: "STOP", 4: "HALT", 5: "BREAKPOINT", 6: "WATCHPOINT",
             7: "ENTRY"}
CORE_ID = 0x57505531
VERSION = 16
IC_SPREAD = 64 << 10      # carve(): spread code bases over an instruction cache this size

CAPS = ("CODE_MAX", "STACK_MAX", "CSTACK_MAX", "GLOBALS_MAX", "TABLE_MAX", "MEM_MAX")
# pool -> (region address, bytes per unit, base register, limit register)
POOLS = {"CODE_MAX": (CODE, 1, "CODE_BASE", "CODE_LEN"),
         "STACK_MAX": (STACK, 8, "STACK_BASE", "STACK_LIM"),
         "CSTACK_MAX": (CSTACK, 8, "CSTACK_BASE", "CSTACK_LIM"),
         "GLOBALS_MAX": (GLOBALS, 8, "GLOBALS_BASE", "N_GLOBALS"),
         "TABLE_MAX": (TABLE, 8, "TABLE_BASE", "TABLE_LEN"),
         "MEM_MAX": (MEM, 1, "MEM_BASE", "MEM")}


class ReplayEnd(Exception):
    """The recorded run stopped here (the original host function raised)."""


class HostAbort(Exception):
    """The host could not complete a host call (wrong result count, log exhausted)."""


class NestedTrap(Exception):
    """A function the manager called in a context in a host call stopped otherwise
    than DONE (D-095); the context keeps that state."""

    def __init__(self, state: int):
        super().__init__(f"nested call ended in state {state}")
        self.state = state


class Mismatch(AssertionError):
    pass


@dataclass(frozen=True)
class Outcome:
    kind: str                      # ok, trap, halted, preempted, aborted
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

    def write_bytes(self, addr: int, data: bytes) -> None:
        """Write bytes into the host port's linear-memory region (from 0x800_0000):
        whole words as words, the rest with byte enables, so no other byte of a word
        is rewritten (another thread may store it, R2)."""
        n, i = len(data), 0
        while i < n:
            a = addr + i
            k = min(4 - (a & 3), n - i)              # bytes of this word
            if k == 4:
                self.write(a, int.from_bytes(data[i:i + 4], "little"))
            else:
                sh = a & 3
                v = int.from_bytes(data[i:i + k], "little") << 8 * sh
                self.write_be(a & ~3, v, ((1 << k) - 1) << sh)
            i += k

    def write_be(self, addr: int, value: int, be: int) -> None:
        """One word write with byte enables (linear memory only)."""
        raise NotImplementedError

    def ddr_window(self, win: int) -> tuple[int, int]:
        """(physical base, bytes) of DDR the WPU may use for linear memory, at most
        `win` bytes (the core's window). There is no default: physical address 0 is
        the Linux kernel on the board."""
        raise NotImplementedError("this transport has no DDR window for linear memory")

    def live(self, ctx: int) -> bool:
        """The core's o_run bit: RUNNING, WAITING for a notify the core delivers (a wait
        without a timeout), or CALLING another context. A context that is not live waits for the host."""
        base = REG | CTX_REGS | ctx << 8
        st = self.read(base | R["STATE"])
        return st in (S_RUNNING, S_CALLING) or (st == S_WAITING and not self.read(base | R["WAIT_INFO"]) & 1)

    def wait_stop(self, ctx: int, timeout_s: float) -> bool:
        """Wait until context `ctx` is not live (see `live`); False on timeout."""
        end = time.monotonic() + timeout_s
        while self.live(ctx):
            if time.monotonic() > end:
                return False
        return True

    def wait_any(self, mask: int, timeout_s: float) -> int:
        """Wait until a context in `mask` is not live; returns those that are not
        (0 on timeout). Level, not edge: a context the host has not served stays in."""
        end = time.monotonic() + timeout_s
        while True:
            down = sum(1 << c for c in range(mask.bit_length())
                       if mask >> c & 1 and not self.live(c))
            if down or time.monotonic() > end:
                return down

    def now(self) -> float:
        """Seconds, for the manager's deadlines (a simulation gives its own time)."""
        return time.monotonic()


class MMIOTransport(Transport):
    """The AXI-Lite window on the board, through a PYNQ MMIO object (or any object
    with a uint32 numpy `array` over the window). Element-wise accesses only: bulk
    numpy copies may use wide or unaligned loads, which fault on device memory."""

    def __init__(self, mmio, ddr=None):
        self.a = mmio.array
        self.ddr = ddr          # a PYNQ buffer (pynq.allocate) for linear memory

    def ddr_window(self, win: int) -> tuple[int, int]:
        if self.ddr is None:
            raise RuntimeError("MMIOTransport needs a DDR buffer (pynq.allocate) for memory")
        return int(self.ddr.physical_address), min(win, self.ddr.nbytes) & ~63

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

    def write_be(self, addr: int, value: int, be: int) -> None:
        # byte stores: the shell passes their WSTRB on for linear memory
        b8 = self.a.view("uint8")
        for k in range(4):
            if be >> k & 1:
                b8[addr + k] = value >> 8 * k & 0xFF


def pynq_transport(phys_addr: int, addr_range: int, mem_bytes: int = 64 << 20):
    """The board's transport: the AXI-Lite window of the WPU, plus a contiguous DDR
    buffer (PYNQ CMA) that becomes the linear-memory window (R1). Keep the returned
    transport alive while the WPU runs: it owns the buffer."""
    import numpy as np
    from pynq import MMIO, allocate
    ddr = allocate(shape=(mem_bytes,), dtype=np.uint8)
    return MMIOTransport(MMIO(phys_addr, addr_range), ddr=ddr)


# ------------------------------------------------------------------------ chip
class Pool:
    """First-fit allocator over one pool (units: bytes or slots)."""

    def __init__(self, size: int, align: int = 1):
        self.size, self.align = size, align
        self.used: dict[int, int] = {}          # base -> size

    def alloc(self, n: int) -> int | None:
        n = max(n, 0)
        pos = 0
        for b in sorted(self.used):
            if b - pos >= n:
                return self._take(pos, n)
            pos = -(-(b + self.used[b]) // self.align) * self.align
        return self._take(pos, n) if self.size - pos >= n else None

    def _take(self, b: int, n: int) -> int:
        if n:
            self.used[b] = n
        return b

    def free(self, b: int) -> None:
        self.used.pop(b, None)

    @property
    def free_units(self) -> int:
        return self.size - sum(self.used.values())


class Wpu:
    """The whole WPU: pools, contexts, scheduler and hardware debug units."""

    def __init__(self, t: Transport, clock_hz: float = 100e6):
        self.t = t
        self.clock_hz = clock_hz
        # the core's slots off (VERSION 11): a native daemon that died may have left
        # them on, and then only its schedule's domains would run
        self.gset("SLOTS", 0)
        # linear memory: point the DDR window at this manager's buffer. Another manager
        # (the native one, an earlier process) may have left it on a buffer that went
        # back to the kernel; then drop the cache's lines of the old buffer too.
        try:
            base, size = t.ddr_window(self.g("MEM_WIN"))
        except (NotImplementedError, RuntimeError):
            base = None
        if base is not None and (self.g("DDR_BASE"), self.g("DDR_SIZE")) != (base, size):
            self.gset("DDR_BASE", base)
            self.gset("DDR_SIZE", size)
            self.gset("MCACHE", 1)
        self.caps = {k: self.g(k) for k in CAPS}
        self.nctx = self.g("NCTX")
        nd = self.g("NDBG")
        self.nbp, self.nwp = nd & 0xFFFF, nd >> 16
        self.pools = {k: Pool(v, 4 if k in ("CODE_MAX", "MEM_MAX") else 1)
                      for k, v in self.caps.items()}
        # code regions shared by contexts running the same code: key -> [base, users,
        # written]
        self.shared_code: dict[bytes, list] = {}
        self.contexts = [Device(self, c) for c in range(self.nctx)]
        self._swait = threading.Lock()

    @contextlib.contextmanager
    def held(self, lock: threading.Lock):
        """`lock`, held across port accesses by several manager threads. Taken by
        trying, with a port read between tries, never by blocking: under cocotb a
        thread blocked outside the port stalls the simulation, and with it the
        holder's own port accesses (a deadlock)."""
        while not lock.acquire(blocking=False):
            self.g("FILL_BUSY")
        try:
            yield
        finally:
            lock.release()

    def park(self, dev: "Device") -> None:
        """PARK a waiting context whose program ends. The core parks only a wait whose
        notifies reach the host (VERSION 10), so its SWAIT bit is set meanwhile."""
        with self.held(self._swait):
            sw = self.g("SWAIT")
            self.gset("SWAIT", sw | 1 << dev.index)
            dev.command(CMD_PARK)
            self.gset("SWAIT", sw)

    def g(self, name: str) -> int:
        return self.t.read(REG | G[name])

    def gset(self, name: str, v: int) -> None:
        self.t.write(REG | G[name], v & M32)

    def fill_wait(self) -> None:
        """Until the fill engine is idle (FILL_BUSY 0)."""
        while self.g("FILL_BUSY") != 0:
            pass

    def info(self) -> dict:
        d = {k: self.g(k) for k in ("ID", "VERSION", "BUILD", "NCTX")}
        d.update(self.caps)
        return d

    @property
    def cycles(self) -> int:
        lo = self.g("CYC_LO")
        return lo | self.g("CYC_HI") << 32

    def states(self) -> list[int]:
        s = self.g("STATES0") | (self.g("STATES1") << 32 if self.nctx > 8 else 0)
        return [(s >> (4 * c)) & 0xF for c in range(self.nctx)]

    def free_context(self) -> Device:
        for d in self.contexts:
            if not d.allocated:
                return d
        raise RuntimeError("no free hardware context")

    def carve(self, n: int | None = None, **limit) -> list[Device]:
        """Split every pool equally between the first n contexts (default: all).
        Keyword limits (e.g. STACK_MAX=2048) cap a context's share of that pool."""
        n = n or self.nctx
        out = []
        share = {k: min(limit.get(k, 1 << 62), self.caps[k] // n) for k in CAPS}
        # code shares a multiple of the instruction cache (64 KiB) apart would put every
        # context's code on the same cache lines: shorten them so the bases spread over it
        if n > 1 and share["CODE_MAX"] > IC_SPREAD:
            share["CODE_MAX"] -= (-(-IC_SPREAD // n) + 3) & ~3
        for d in self.contexts[:n]:
            d.allocate(dict(share))
            out.append(d)
        return out

    # ------------------------------------------------------------ debug units
    def set_breakpoint(self, i: int, ctx: int | None, pc: int = 0) -> None:
        """Hardware breakpoint i: stop context ctx before the instruction at pc
        (None disables it). Acts only on contexts with the debug capability."""
        self.t.write(REG | BP + 16 * i + 4, pc & M32)
        self.t.write(REG | BP + 16 * i, 0 if ctx is None else 1 | ctx << 8)

    def set_watchpoint(self, i: int, ctx: int | None, lo: int = 0, hi: int = 0,
                       loads: bool = True, stores: bool = True) -> None:
        """Hardware watchpoint i: stop context ctx after a load/store that touches
        linear-memory bytes [lo, hi] (inclusive; None disables it)."""
        self.t.write(REG | WP + 16 * i + 4, lo & M32)
        self.t.write(REG | WP + 16 * i + 8, hi & M32)
        mode = 0 if ctx is None else (int(loads) | int(stores) << 1)
        self.t.write(REG | WP + 16 * i, mode | (ctx or 0) << 8)


def run_parallel(fns) -> list:
    """Run callables in threads (one per context); return their results in order.
    Exceptions are re-raised in the caller."""
    out: list = [None] * len(fns)
    err: list = [None] * len(fns)

    def run(i, f):
        try:
            out[i] = f()
        except BaseException as e:          # noqa: BLE001 - re-raised below
            err[i] = e
    ts = [threading.Thread(target=run, args=(i, f)) for i, f in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    for e in err:
        if e is not None:
            raise e
    return out


# ------------------------------------------------------------------------ context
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
    table: list = field(default_factory=list)      # table.set/grow/fill/init/copy change it
    bulk: object = None            # the bulk import's dropped segments (bulk.Bulk.state)

    @property
    def state(self) -> int:
        return self.regs["STATE"]


TABLE_GROW_MAX = 1024     # entries a growable table reserves at most (the on-chip table)


def table_reserve(img: Image) -> int:
    """Table entries to reserve for img: its size, or its declared maximum when it
    may grow (table.grow, D-068), up to TABLE_GROW_MAX. An unbounded table cannot
    grow on the device: table.grow answers -1, which Wasm allows."""
    n = img.table_size or 0
    if img.table_max is not None and uses_internal(img, BULK_NAME):
        n = max(n, min(img.table_max, TABLE_GROW_MAX))
    return n


class DeviceTable(bulk.Table):
    """Table 0 of a device context, for the bulk import: its TABLE region (64-bit
    entries) and TABLE_LEN, which table.grow raises inside the region (D-068)."""

    def __init__(self, dev: "Device"):
        self.dev = dev

    def size(self) -> int:
        return self.dev.reg("TABLE_LEN")

    def limit(self) -> int:
        return self.dev.table_limit

    def read(self, i: int, n: int) -> list[int]:
        return self.dev.rd64_block(self.dev.TABLE + 8 * i, n)

    def write(self, i: int, vals: list[int]) -> None:
        self.dev.wr64_block(self.dev.TABLE + 8 * i, vals)

    def resize(self, n: int) -> None:
        self.dev.set("TABLE_LEN", n)


class Device:
    """One hardware context: the manager's view (load, call, host calls, debug).

    Its regions are allocated from the WPU's pools (`allocate`, `Wpu.carve`); `caps`
    are the region sizes, and the pool windows (CODE, STACK, ... MEM) point at the
    region, so offset 0 is the context's first byte / slot."""

    # registers a snapshot saves and restores (order matters: STATE last)
    SNAP_REGS = ("CTRL", "ENTRY", "PC", "FP", "NLOC", "SP", "CSP", "RET_LO", "RET_HI",
                 "FUEL_LO", "FUEL_HI", "MEM", "SIG_LO", "SIG_HI", "STOP_LO", "STOP_HI",
                 "TABLE_LEN", "TRAP", "TRAP_PC", "STATE")

    def __init__(self, wpu: Wpu, index: int):
        self.wpu, self.t, self.index = wpu, wpu.t, index
        self.clock_hz = wpu.clock_hz
        self.rbase = REG | CTX_REGS | index << 8
        self.allocated = False
        self.code_key: bytes | None = None
        # [contexts using this context's linear memory, the most MEM was ever set to]:
        # one list object for a program and its threads, which share the region (R2,
        # D-077); a release zeroes up to that size (memory only grows, and above it
        # the program never wrote)
        self.mem_users: list[int] = [0, 0]
        self.bases: dict[str, int] = {}
        self.caps = {k: 0 for k in CAPS}
        self.CODE, self.STACK, self.CSTACK = CODE, STACK, CSTACK
        self.GLOBALS, self.TABLE, self.MEM = GLOBALS, TABLE, MEM
        self.mem_max_pages = 0
        self.gen = 0
        self.debug = True
        self.imports: dict = {}
        self.internal: dict = {}                 # the manager's own, by host-call index
        self.result_types: dict = {}
        self.log: list[HostEvent] = []      # every host-call response, in order
        self.replay_log: dict[int, HostEvent] | None = None   # answers when re-executing
        # who runs this program for another: window k its caller lends, as (read(address,
        # n) of the caller's memory, start, end); and the retired counts at which the
        # manager did what was left of a LENT_COPY (Context.lender, lent_whole)
        self.lender: Callable | None = None
        self.lent: list[int] = []

    # ------------------------------------------------------------ regions
    def allocate(self, sizes: dict, code_key: bytes | None = None,
                 mem_of: Device | None = None) -> None:
        """Give this context a region of each pool (sizes keyed like CAPS). With
        `code_key` (a hash of the image's code) contexts running the same code share
        one code region: the core never writes code, and each context's descriptor
        still bounds its own fetches. With `mem_of` (a thread, R2) the context uses
        that context's linear-memory region."""
        self.release()
        got = {}
        shared = self.wpu.shared_code.get(code_key) if code_key is not None else None
        if mem_of is not None:
            sizes = {**sizes, "MEM_MAX": mem_of.caps["MEM_MAX"]}

        def borrowed(k):
            return (k == "CODE_MAX" and shared is not None) or (k == "MEM_MAX" and mem_of)
        for k in CAPS:
            if k == "CODE_MAX" and shared is not None:
                got[k] = shared[0]
                continue
            if k == "MEM_MAX" and mem_of is not None:
                got[k] = mem_of.bases[k]
                continue
            b = self.wpu.pools[k].alloc(sizes.get(k, 0))
            if b is None:
                for kk, bb in got.items():
                    if not borrowed(kk):
                        self.wpu.pools[kk].free(bb)
                raise MemoryError(f"context {self.index}: no room for {sizes[k]} in {k}")
            got[k] = b
        if code_key is not None:
            if shared is None:
                shared = self.wpu.shared_code[code_key] = [got["CODE_MAX"], 0, False]
            shared[1] += 1
        self.mem_users = mem_of.mem_users if mem_of is not None else [0, 0]
        self.mem_users[0] += 1
        self.code_key = code_key
        self.bases, self.caps, self.allocated = got, {k: sizes.get(k, 0) for k in CAPS}, True
        self.make_ready()
        for k, (addr, unit, breg, _) in POOLS.items():
            self.set(breg, got[k])              # also clears the region's limit
            setattr(self, {CODE: "CODE", STACK: "STACK", CSTACK: "CSTACK", GLOBALS: "GLOBALS",
                           TABLE: "TABLE", MEM: "MEM"}[addr], addr + unit * got[k])

    def make_ready(self) -> None:
        """Stop the context and make it READY: HALT if it runs; PARK if it waits
        (since VERSION 10 only PARK, WAKE or a notify end a wait; a notify may come
        first, and then it runs again)."""
        while (st := self.state) in (S_RUNNING, S_WAITING, S_CALLING):
            if st == S_CALLING:
                self.set("CMD", CMD_HALT)       # its call is the host's now: HOSTCALL
            elif st == S_RUNNING:
                self.set("CMD", CMD_HALT)
                end = time.monotonic() + 1.0
                while self.state == S_RUNNING:
                    if time.monotonic() > end:
                        raise RuntimeError(f"context {self.index}: HALT did not stop it")
            else:
                self.wpu.park(self)
        self.set("STATE", S_READY)

    def release(self) -> None:
        """Clear the context and return its regions (memory zeroed first, unless
        another context, a thread of the same program, still uses it)."""
        if not self.allocated:
            return
        self.make_ready()
        self.mem_users[0] -= 1
        last = self.mem_users[0] == 0
        used = min(self.mem_users[1], self.caps["MEM_MAX"])
        self.mem_users = [0, 0]
        if last:
            self.set("MEM", used)
            self.fill_zero(0, used)
        for k, (_, _, breg, _) in POOLS.items():
            self.set(breg, self.bases[k])       # limits back to 0
            if k == "MEM_MAX" and not last:
                continue
            if k == "CODE_MAX" and self.code_key is not None:
                sh = self.wpu.shared_code[self.code_key]
                sh[1] -= 1
                if sh[1] == 0:                  # its last user: the region goes back
                    del self.wpu.shared_code[self.code_key]
                    self.wpu.pools[k].free(self.bases[k])
                continue
            self.wpu.pools[k].free(self.bases[k])
        self.set64("CAP", 0)
        self.set("DEBUG", 0)
        self.allocated = False
        self.caps = {k: 0 for k in CAPS}

    # ------------------------------------------------------------ register access
    def rd(self, addr: int) -> int:
        return self.t.read(addr)

    def wr(self, addr: int, v: int) -> None:
        self.t.write(addr, v & M32)

    def reg(self, name: str) -> int:
        return self.t.read(self.rbase | R[name])

    def set(self, name: str, v: int) -> None:
        if name == "MEM":
            self.mem_users[1] = max(self.mem_users[1], v & M32)
        self.t.write(self.rbase | R[name], v & M32)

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
        """Zero n bytes of this context's memory from addr (within MEM), and return
        when done. Since VERSION 11 each context has a fill of its own, and nothing
        waits for it: the core only keeps contexts of the region out of the core
        meanwhile, a host access to memory may come between its words, and a FILL
        while the context's own runs is ignored; so the manager waits for its
        FILL_LEFT before and after (with slots on, a fill runs only in its domain's
        slots)."""
        if n > 0:
            while self.reg("FILL_LEFT") != 0:
                pass
            self.set("FILL_ADDR", addr)
            self.set("FILL_LEN", n)
            self.set("CMD", CMD_FILL)
            while self.reg("FILL_LEFT") != 0:
                pass

    def info(self) -> dict:
        d = self.wpu.info()
        d["CTX"] = self.index
        d.update(self.caps)
        return d

    @property
    def state(self) -> int:
        return self.reg("STATE")

    @property
    def stop_state(self) -> int:
        """STATE, as a manager acts on it: a HALT that found its host call answered but
        its results not yet pushed leaves it in HOSTCALL with DBG HALT (VERSION 11; a
        host call proper has DBG 0): that is HALTED (RESUME pushes the results)."""
        st = self.state
        if st == S_HOSTCALL and self.reg("DBG") & 15 == 4:
            return S_HALTED
        return st

    @property
    def retired(self) -> int:
        return self.reg64("RET")

    @property
    def cycles(self) -> int:
        """Cycles this context has spent in the core."""
        lo = self.reg("CYC_LO")
        return lo | self.reg("CYC_HI") << 32       # may tear across a carry; good enough

    # ------------------------------------------------------------ loading
    def load(self, ctx: Context, import_cap: int, imports: dict, debug: bool = True,
             mem_bytes: int | None = None) -> None:
        """Load an instantiated model context's state (the manager's job). With
        `mem_bytes` the linear memory is shared and already set up (a thread, R2):
        the context gets that size and the memory is left as it is."""
        img = ctx.image
        code = bytes(img.code) + b"\0" * (-len(img.code) % 4)
        need = {"CODE_MAX": len(code), "STACK_MAX": ctx.stack_slots,
                "CSTACK_MAX": ctx.call_depth, "GLOBALS_MAX": len(ctx.globals),
                "TABLE_MAX": len(ctx.table), "MEM_MAX": len(ctx.mem)}
        if not self.allocated:
            self.allocate(need)
        for k, n in need.items():
            if n > self.caps[k]:
                raise MemoryError(f"context {self.index}: {k} needs {n}, region {self.caps[k]}")
        self.make_ready()
        sh = self.wpu.shared_code.get(self.code_key) if self.code_key is not None else None
        if sh is None or not sh[2]:             # shared code is written once
            self.t.write_block(self.CODE, [int.from_bytes(code[i:i + 4], "little")
                                           for i in range(0, len(code), 4)])
            if sh is not None:
                sh[2] = True
        self.set("CODE_LEN", len(img.code))
        self.wr64_block(self.GLOBALS, [g & M64 for g in ctx.globals])
        self.set("N_GLOBALS", len(ctx.globals))
        self.wr64_block(self.TABLE, [(pc & M32) | (tid & 0xFFFF) << 32 for pc, tid in ctx.table])
        self.set("TABLE_LEN", len(ctx.table))
        if mem_bytes is not None:
            self.set("MEM", mem_bytes)
        else:
            n = len(ctx.mem)
            self.set("MEM", n)
            self.fill_zero(0, n)              # the region may hold an earlier tenant's data
            mem = bytes(ctx.mem)
            for i in range(0, n, 4):
                w = int.from_bytes(mem[i:i + 4], "little")
                if w:
                    self.wr(self.MEM + i, w)
        self.mem_max_pages = min(ctx.mem_max_pages, self.caps["MEM_MAX"] // PAGE)
        self.set("STACK_LIM", ctx.stack_slots)
        self.set("CSTACK_LIM", ctx.call_depth)
        self.internal = {}
        if uses_internal(img, FLOAT_NAME):
            self.internal[FLOAT_IMPORT] = flt.host
        if uses_internal(img, BULK_NAME):               # memory.init, tables (D-068)
            from .wasi import DeviceMemory
            self.table_limit = min(ctx.table_limit, self.caps["TABLE_MAX"])
            self.internal[BULK_IMPORT] = bulk.Bulk(img.segs, DeviceMemory(self), img.esegs, DeviceTable(self))
        self.granted = {k for k in imports if import_cap >> k & 1}
        # (the imports from MORE_IMPORT on share its bit)
        self.set64("CAP", sum(1 << k for k in {min(k, MORE_IMPORT) for k in self.granted} | set(self.internal)))
        self.set("DEBUG", int(debug))
        self.debug = debug
        self.set64("RET", ctx.retired)
        self.imports = imports
        self.result_types = {im.wasm_index: img.types[im.type_id].results
                             for im in img.imports if im.module != FLOAT_MODULE}
        self.log = []
        self.replay_log = None

    # ------------------------------------------------------------ calls
    def prepare(self, entry: int, args, ptypes, fuel: int | None, ctrl: int = 0) -> None:
        """Set up an INVOKE: arguments in stack slots 0.., an empty frame, SIG = 0."""
        self.wr64_block(self.STACK, [a & vmask(t)
                                     for a, t in zip(args, ptypes)])
        self.set("SP", len(args))
        self.set("FP", 0)
        self.set("NLOC", 0)
        self.set("CSP", 0)
        self.set64("SIG", 0)
        self.set("CTRL", ctrl | (CTRL_FUEL if fuel is not None else 0))
        if fuel is not None:
            self.set64("FUEL", fuel)
        self.set("ENTRY", entry)

    def command(self, cmd: int) -> None:
        if cmd == CMD_INVOKE:
            self.set("CMD", CMD_INVOKE)
            self.gen = self.reg("GEN")
        else:
            self.set("CMD", cmd | self.gen << 16)

    def run(self, cmd: int, budget: int, step_through: bool = False,
            max_retired: int | None = None) -> int:
        """Send INVOKE or RESUME; serve host calls until DONE, TRAPPED, HALTED or
        PREEMPTED. `budget` is in cycles of this context. With `max_retired` (a
        replay: the model's count and a margin) a context that retires more is
        stopped at once: it has already gone its own way. Returns the state;
        raises HostAbort/ReplayEnd."""
        # other contexts share the core: allow for them in the timeout. (A context's
        # own cycles are no bound: it may stall behind another context's fill.)
        timeout = max(2.0, 20 * self.wpu.nctx * budget / self.clock_hz)
        part = timeout if max_retired is None else \
            min(timeout, max(1e-5, self.wpu.nctx * budget / self.clock_hz))
        r0 = self.retired
        self.command(cmd)
        while True:
            waited = 0.0
            while not self.t.wait_stop(self.index, part):
                waited += part
                past = max_retired is not None and self.retired - r0 > max_retired
                if past or waited >= timeout:
                    self.set("CMD", CMD_HALT)
                    self.t.wait_stop(self.index, 1.0)
                    why = (f"retired more than the model's {max_retired}" if past
                           else f"still running after {budget} cycles")
                    raise Mismatch(f"context {self.index} {why} (pc {self.reg('PC'):#x}, "
                                   f"retired {self.retired})")
            st = self.stop_state
            if st == S_HOSTCALL:
                if self._hostcall():
                    self.command(CMD_RESUME)
                    continue
                return self.state                # answered with a trap
            if st == S_HALTED and step_through:
                self.command(CMD_RESUME)
                continue
            return st

    def outcome(self, st: int, rtypes) -> Outcome:
        if st == S_DONE:
            vals = self.rd64_block(self.STACK, len(rtypes))
            return Outcome("ok", tuple(v & vmask(t)
                                       for v, t in zip(vals, rtypes)))
        if st == S_TRAPPED:
            return Outcome("trap", trap=self.reg("TRAP"), pc=self.reg("TRAP_PC"),
                           retired=self.retired)
        if st == S_HALTED:
            return Outcome("halted", pc=self.reg("PC"))
        if st == S_PREEMPTED:
            return Outcome("preempted", pc=self.reg("PC"))
        raise Mismatch(f"unexpected device state {st}")

    def call(self, entry: int, args, ptypes, rtypes, fuel: int | None = None,
             budget: int = 1 << 32, step: bool = False, ctrl: int = 0,
             max_retired: int | None = None) -> Outcome:
        self.prepare(entry, args, ptypes, fuel, ctrl | (CTRL_STEP if step else 0))
        try:
            st = self.run(CMD_INVOKE, budget, step_through=step, max_retired=max_retired)
        except (ReplayEnd, HostAbort):
            return Outcome("aborted")
        return self.outcome(st, rtypes)

    def _hostcall(self) -> bool:
        """Serve the host call. False: the manager answered it with a trap."""
        hc = self.reg("HC")              # SP, counts, index and kind in one read (R2)
        sp = hc >> 16 if hc >> 16 != 0xFFFF else self.reg("SP")
        ret = self.retired
        logged = self.replay_log.get(ret) if self.replay_log is not None else None
        if hc & 3 == HC_GROW:                                    # memory.grow
            delta = self.rd(self.STACK + 8 * sp)
            mem = self.reg("MEM")
            pages = mem // PAGE
            if pages + delta <= self.mem_max_pages:              # the manager's policy
                new = mem + delta * PAGE
                self.set("MEM", new)
                self.fill_zero(mem, new - mem)
                r = pages
            else:
                r = M32
            self.wr64(self.STACK, sp, r)
            if logged is None:
                self.log.append(HostEvent(ret, 1, 0, (delta,), (r,)))
            elif (logged.kind, logged.args, logged.results) != (1, (delta,), (r,)):
                raise Mismatch(f"re-execution: memory.grow({delta}) = {r} at {ret}, "
                               f"the log has {logged}")
            return True
        idx, nres, nargs = hc >> 2 & 63, hc >> 8 & 15, hc >> 12 & 15
        if hc & 3 == HC_LENT:
            # the rest of a copy from the caller's window idx; without a caller: empty
            d, s, n = (v & M32 for v in self.rd64_block(self.STACK + 8 * sp, 3))
            read, at, end = self.lender(idx) if self.lender and idx < 2 else (None, 0, 0)
            if d + n > self.reg("MEM") or at + s + n > end:
                self.host_trap(Trap.OOB_MEMORY)
                return False
            if n:
                self.t.write_bytes(self.MEM + d, read(at + s, n))
            self.lent.append(ret)
            return True
        if nargs == 15:
            nargs = self.reg("HC_NARGS")
        args = tuple(self.rd64_block(self.STACK + 8 * sp, nargs))
        if idx == BULK_IMPORT:
            # deterministic, from the image: executed again on replay, never logged
            try:
                out = self.internal[idx](list(args))
            except bulk.BulkTrap as e:
                self.host_trap(Trap[e.kind])
                return False
            if len(out) != nres:
                raise HostAbort(f"bulk op returned {len(out)} values, expected {nres}")
            self.wr64_block(self.STACK + 8 * sp, out)
            return True
        f, rtypes = self.internal.get(idx), (I64,)
        if idx == MORE_IMPORT:                   # import n, the last argument
            idx, args = args[-1] & M32, args[:-1]
            if idx < MORE_IMPORT or idx not in self.granted:
                self.host_trap(Trap.IMPORT_DENIED)
                return False
        if logged is not None:                   # re-execution: answer from the log
            if (logged.kind, logged.index, logged.args) != (0, idx, args):
                raise Mismatch(f"re-execution made host call {idx}{args} at {ret}, "
                               f"the log has {logged.index}{logged.args}")
            self.wr64_block(self.STACK + 8 * sp, logged.results)
            return True
        if f is None:
            if idx not in self.granted:
                raise Mismatch(f"device made host call {idx}, which the manager did not grant")
            f, rtypes = self.imports[idx], self.result_types.get(idx, ())
        try:
            out = f(list(args))
        except flt.FloatTrap as e:
            self.host_trap(FLOAT_TRAPS[e.kind])
            return False
        except bulk.BulkTrap as e:              # the canonical ABI's traps (R3)
            self.host_trap(Trap[e.kind])
            return False
        except NestedTrap:                     # the program trapped in a nested call
            return False
        except Parked:
            self._left = idx, args, rtypes
            raise
        res = [v & vmask(t) for v, t in zip(out, rtypes)]
        if len(res) != nres:
            raise HostAbort(f"host function {idx} returned {len(res)} values, expected {nres}")
        self.wr64_block(self.STACK + 8 * sp, res)
        self.log.append(HostEvent(ret, 0, idx, args, tuple(res)))
        return True

    def answer(self, results, rtypes, budget: int = 1 << 32) -> Outcome:
        """Answer the host call the context was left in (its host function raised, R3
        step C4: wasi3.Parked), and go on with the call."""
        hc = self.reg("HC")
        sp = hc >> 16 if hc >> 16 != 0xFFFF else self.reg("SP")
        idx, args, rts = self._left
        res = [v & vmask(t) for v, t in zip(results, rts)]
        self.wr64_block(self.STACK + 8 * sp, res)
        self.log.append(HostEvent(self.retired, 0, idx, args, tuple(res)))
        return self.outcome(self.run(CMD_RESUME, budget), rtypes)

    def call_nested(self, entry: int, args, ptypes, rtypes, budget: int = 1 << 32) -> list[int]:
        """Run a function in this context while it is stopped in a host call (D-095):
        a frame above the call's, its arguments above the call's own; then the host
        call as it was (PC, SP, FP, NLOC, CSP, HC_*, STATE = HOSTCALL), ready for its
        results and RESUME. Raises NestedTrap if the function traps (the context is
        then TRAPPED: the program's trap)."""
        hc = self.reg("HC")
        keep = {r: self.reg(r) for r in ("PC", "SP", "FP", "NLOC", "CSP",
                                         "HC_KIND", "HC_IDX", "HC_NARGS", "HC_NRES")}
        sp = hc >> 16 if hc >> 16 != 0xFFFF else keep["SP"]
        base = sp + max(keep["HC_NARGS"], keep["HC_NRES"])
        if base + len(args) > self.reg("STACK_LIM"):
            self.host_trap(Trap.STACK_OVERFLOW)      # (the port does not check the region)
            raise NestedTrap(S_TRAPPED)
        self.wr64_block(self.STACK + 8 * base, [a & vmask(t) for a, t in zip(args, ptypes)])
        self.set("SP", base + len(args))
        self.set("ENTRY", entry)
        st = self.run(CMD_INVOKE, budget)
        if st != S_DONE:
            raise NestedTrap(st)
        out = [v & vmask(t) for v, t in zip(self.rd64_block(self.STACK + 8 * base, len(rtypes)),
                                            rtypes)]
        for r, v in keep.items():
            self.set(r, v)
        self.set("STATE", S_HOSTCALL)
        return out

    def host_trap(self, code: int) -> None:
        """End the stopped context with a trap the manager decided (TRAP_PC = PC)."""
        self.set("TRAP", int(code))
        self.set("STATE", S_TRAPPED)

    # ------------------------------------------------------------ checkpoints
    def snapshot(self) -> Snapshot:
        st = self.state
        if st in (S_RUNNING, S_HOSTCALL):
            raise RuntimeError("snapshot needs a stopped context (READY/DONE/TRAPPED/HALTED)")
        regs = {k: self.reg(k) for k in self.SNAP_REGS}
        mem = self.t.read_block(self.MEM, regs["MEM"] // 4)
        b = self.internal.get(BULK_IMPORT)
        return Snapshot(regs, self.rd64_block(self.STACK, regs["SP"]),
                        self.rd64_block(self.CSTACK, regs["CSP"]),
                        self.rd64_block(self.GLOBALS, self.reg("N_GLOBALS")), mem,
                        regs["RET_LO"] | regs["RET_HI"] << 32, len(self.log),
                        self.rd64_block(self.TABLE, regs["TABLE_LEN"]),
                        b.state() if b is not None else None)

    def restore(self, s: Snapshot) -> None:
        if self.state == S_RUNNING:
            raise RuntimeError("restore needs a stopped context")
        self.set("STATE", S_READY)
        for k in self.SNAP_REGS[:-3]:                # TRAP/TRAP_PC are read-only
            self.set(k, s.regs[k])
        self.wr64_block(self.STACK, s.stack)
        self.wr64_block(self.CSTACK, s.cstack)
        self.wr64_block(self.GLOBALS, s.globals)
        self.wr64_block(self.TABLE, s.table)
        if s.bulk is not None:
            self.internal[BULK_IMPORT].set_state(s.bulk)
        self.t.write_block(self.MEM, s.mem)
        if s.state == S_HALTED:
            self.set("STATE", S_HALTED)


# ------------------------------------------------------------------------ debugging
class Session:
    """Debug one call on a loaded device: step, run to, checkpoints, reverse step.

    Every stop is an instruction boundary, numbered by RETIRED. Checkpoints are full
    snapshots. Going back restores the nearest earlier checkpoint and re-executes up
    to the target with STOP; host calls on the way are answered from the log, so the
    re-execution is exact (record/replay, D-019/D-020). Needs the debug capability."""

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
        fuel = d.reg("CTRL") & (CTRL_FUEL | CTRL_YIELD)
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
        """Run until the call returns, traps, or hits BRK or a break/watchpoint."""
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
    except Preempted as p:
        return Outcome("preempted", pc=p.args[0])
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

    def add(self, o: ReplayStats) -> None:
        self.jobs += o.jobs
        self.calls += o.calls
        self.retired += o.retired
        self.cycles += o.cycles
        self.clamped += o.clamped
        for k, v in o.skipped.items():
            self.skipped[k] = self.skipped.get(k, 0) + v


def board_limits(rec, img: Image, caps: dict):
    """The recorded configuration, clamped to a context's regions. None + reason if
    the image itself does not fit (code, table, globals, initial memory)."""
    if -(-len(img.code) // 4) * 4 > caps["CODE_MAX"]:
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


def parse_trace(line: str):
    """Normalise one commit-log line (model or RTL) to comparable values."""
    t = line.split()
    if t[0].startswith("@"):                     # RTL: context number first
        t = t[1:]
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


def replay(dev: Device, rec, stats: ReplayStats, check_memory: bool | int = True,
           step: bool = False, hosts=None, trace=None) -> None:
    """Run one recorded context on the model and the device, call by call.

    The configuration is the recorded one clamped to the context's regions, on both
    sides. `hosts()` returns a fresh import dict (default: the recorded host log).
    `check_memory`: 0 no, 1 all of it, n > 1 one word in n of the pages that are zero.
    With `trace` (a function returning the device's new commit-log lines for this
    context, simulation only) every commit-log line is compared as well. Raises
    Mismatch on the first difference."""
    if hosts is None:
        hosts = lambda: replay_hosts(rec, rec.import_keys)  # noqa: E731
    img = Image.from_bytes(rec.image)
    lim, why = board_limits(rec, img, dev.caps)
    if lim is None:
        stats.skip(why)
        return
    stack_slots, call_depth, max_pages = lim
    start = img.start
    img0 = dataclasses.replace(img, start=None)
    lines: list[str] = []
    try:
        ctx = Context(img0, imports=hosts(), import_cap=rec.import_cap,
                      stack_slots=stack_slots, call_depth=call_depth, max_pages=max_pages,
                      sign=True, trace=lines.append if trace else None)
    except (TrapError, ValueError):
        stats.skip("instantiation fails in the manager")
        return
    calls = list(rec.calls)
    if start is not None and (not calls or calls[0].wasm_index != start):
        stats.skip("start call missing from record")
        return
    dev.load(ctx, rec.import_cap, hosts())
    if trace:
        trace()                                         # discard anything pending
    stats.jobs += 1
    stats.clamped += lim != (rec.stack_slots, rec.call_depth, rec.max_pages)
    for n, c in enumerate(calls):
        f = img.func_by_wasm_index(c.wasm_index)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        ft = img.types[f.type_id]
        if len(c.args) != len(ft.params):
            continue                                    # the model rejected it (ValueError)
        what = f"{rec.name} call {n} func {c.wasm_index}{tuple(c.args)} (ctx {dev.index})"
        before = ctx.retired
        lines.clear()
        ctx.fuel = c.fuel
        ctx.signature = 0
        mo = model_outcome(ctx, lambda: ctx.call_index(c.wasm_index, c.args))
        budget = 400 * (ctx.retired - before + 10) + 4 * stack_slots
        cyc0 = dev.cycles
        ro = dev.call(entry, c.args, ft.params, ft.results, c.fuel, budget, step=step,
                      max_retired=ctx.retired - before + 64)
        stats.cycles += dev.cycles - cyc0
        if trace:
            compare_traces(lines, trace(), what)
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
        for i, (g, rg) in enumerate(zip(ctx.globals,
                                        dev.rd64_block(dev.GLOBALS, len(ctx.globals)))):
            if rg != g & M64:
                raise Mismatch(f"{what}: global {i} model {g:#x}, device {rg:#x}")
        if mo.kind == "halted":
            return
    if check_memory:
        compare_memory(dev, ctx, rec.name, int(check_memory))


def compare_memory(dev: Device, ctx: Context, what: str, sparse: int = 1) -> None:
    """The device's linear memory equals the model's. With sparse > 1 only one word in
    `sparse` is read of the pages that are zero in the model (a port may be slow)."""
    mem = bytes(ctx.mem)
    for p in range(0, len(mem), PAGE):
        page = mem[p:p + PAGE]
        if sparse == 1 or any(page):
            at, words = range(p, p + PAGE, 4), dev.t.read_block(dev.MEM + p, PAGE // 4)
        else:
            at = range(p + p // PAGE % sparse * 4, p + PAGE, 4 * sparse)
            words = [dev.t.read(dev.MEM + a) for a in at]
        for a, w in zip(at, words):
            m = int.from_bytes(mem[a:a + 4], "little")
            if w != m:
                raise Mismatch(f"{what}: memory word {a:#x} model {m:#x}, device {w:#x}")


# ------------------------------------------------------------------------ convenience
class Program:
    """A Wasm module instantiated in a hardware context (for scripts and notebooks).

    `imports` maps "module.name" (or the import's function index) to a Python
    function taking a list of ints and returning a list of ints. Only the imports
    given here are granted (the capability bitmap); calling any other traps
    IMPORT_DENIED in hardware. The manager instantiates (data, element segments,
    globals) with the model's code, allocates the context's regions to fit, loads
    the result, and runs the start function on the device."""

    def __init__(self, wpu: Wpu, module, imports: dict | None = None,
                 stack_slots: int = 2048, call_depth: int = 128, max_pages: int = 1,
                 ctx: int | None = None, debug: bool = True, name: str = "",
                 share_code: bool = True, mem_of: Program | None = None, gates: int = 0):
        if isinstance(module, (bytes, bytearray)):
            from .convert import convert
            module = convert(bytes(module))
        img: Image = module
        self.name = name
        by_name = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
        self.host = {by_name.get(k, k): f for k, f in (imports or {}).items()}
        dev = wpu.contexts[ctx] if ctx is not None else wpu.free_context()
        pages = max(max_pages, img.memory[0] if img.memory else 0) if img.memory else 0
        table = table_reserve(img)
        dev.allocate({"CODE_MAX": -(-len(img.code) // 4) * 4, "STACK_MAX": stack_slots,
                      "CSTACK_MAX": call_depth, "GLOBALS_MAX": len(img.globals),
                      "TABLE_MAX": table + gates, "MEM_MAX": pages * PAGE},
                     code_key=hashlib.sha256(bytes(img.code)).digest() if share_code else None,
                     mem_of=mem_of.dev if mem_of is not None else None)
        mctx = Context(dataclasses.replace(img, start=None), imports=self.host,
                       stack_slots=stack_slots, call_depth=call_depth, max_pages=pages,
                       max_table=table)
        self.dev, self.wpu, self.image = dev, wpu, img
        self.limits = dict(stack_slots=stack_slots, call_depth=call_depth, max_pages=pages,
                           max_table=table)
        dev.load(mctx, mctx.import_cap, self.host, debug=debug,
                 mem_bytes=mem_of.dev.reg("MEM") if mem_of is not None else None)
        if img.start is not None:
            self.call_index(img.start, [])

    def close(self) -> None:
        """Free the context: memory zeroed, regions returned."""
        self.dev.release()

    def _func(self, name_or_index):
        idx = (self.image.export(name_or_index).index if isinstance(name_or_index, str)
               else name_or_index)
        f = self.image.func_by_wasm_index(idx)
        entry = f.stub_pc if isinstance(f, Import) else f.entry_pc
        return entry, self.image.types[f.type_id]

    def call_index(self, idx, args, fuel: int | None = None, ctrl: int = 0) -> Outcome:
        entry, ft = self._func(idx)
        return self.dev.call(entry, list(args), ft.params, ft.results, fuel, ctrl=ctrl)

    def start(self, name: str, *args, fuel: int | None = None, ctrl: int = 0) -> None:
        """Start a call without waiting (see `wait`); for running several at once."""
        entry, ft = self._func(name)
        self._rtypes = ft.results
        self.dev.prepare(entry, list(args), ft.params, fuel, ctrl)
        self.dev.command(CMD_INVOKE)

    def wait(self, budget: int = 1 << 40) -> Outcome:
        """Serve host calls until the call started with `start` stops."""
        st = self._wait(budget)
        return self.dev.outcome(st, self._rtypes)

    def _wait(self, budget: int) -> int:
        d = self.dev
        timeout = max(2.0, 20 * d.wpu.nctx * budget / d.clock_hz)
        while True:
            if not d.t.wait_stop(d.index, timeout):
                raise Mismatch(f"context {d.index} still running")
            st = d.stop_state
            if st != S_HOSTCALL:
                return st
            d._hostcall()
            d.command(CMD_RESUME)

    def call_nested(self, name: str, args) -> list[int]:
        """Call an export while the program is stopped in a host call (D-095)."""
        entry, ft = self._func(name)
        return self.dev.call_nested(entry, list(args), ft.params, ft.results)

    def invoke(self, name: str, *args, fuel: int | None = None) -> list[int]:
        """Call an export; returns its results or raises TrapError."""
        return self._ended(name, self.call_index(name, args, fuel))

    def _ended(self, name: str, o: Outcome) -> list[int]:
        if o.kind == "ok":
            return list(o.values)
        if o.kind == "trap":
            raise TrapError(Trap(o.trap), o.pc, o.retired, self.image.pcmap.get(o.pc))
        raise RuntimeError(f"{name}: {o}")

    def answer(self, name: str, results) -> list[int]:
        """Go on with the call of export `name`, left in a host call."""
        return self._ended(name, self.dev.answer(results, self._func(name)[1].results))

    def debug(self, name: str, *args, fuel: int | None = None,
              checkpoint_every: int = 1000) -> Session:
        """Start a debug session halted at the entry of export `name`."""
        entry, ft = self._func(name)
        return Session(self.dev, entry, list(args), ft.params, fuel, checkpoint_every)

    def memory_read(self, addr: int, n: int) -> bytes:
        a0 = addr & ~3
        words = self.dev.t.read_block(self.dev.MEM + a0, (addr + n - a0 + 3) // 4)
        raw = b"".join(w.to_bytes(4, "little") for w in words)
        return raw[addr - a0:addr - a0 + n]

    def memory_write(self, addr: int, data: bytes) -> None:
        """Write bytes into the program's linear memory (word-aligned addr)."""
        assert addr % 4 == 0
        data = bytes(data) + b"\0" * (-len(data) % 4)
        self.dev.t.write_block(self.dev.MEM + addr, [int.from_bytes(data[i:i + 4], "little")
                                                     for i in range(0, len(data), 4)])
