"""Threads on the reference model (R2, D-074..D-077).

A program built for wasm32-wasip1-threads runs as several model contexts that share
one linear memory, the way the WPU runs it as several hardware contexts:

- `wasi.thread-spawn(start_arg)` instantiates the module again on the same memory
  and calls `wasi_thread_start(tid, start_arg)` in the new context;
- a scheduler runs the threads round-robin, QUANTUM instructions each (the core's
  scheduler does the same; the managers set QUANTUM 256);
- `memory.atomic.wait` blocks a thread (model.Waiting); `memory.atomic.notify` wakes
  waiters on the same address, oldest first;
- `proc_exit` or a trap in any thread ends the program; a thread ends when
  `wasi_thread_start` returns.

The interleaving is deterministic: the same program and inputs give the same switch
points, so runs repeat exactly. The RTL lockstep (D-078) replaces this policy with the
switch points the simulation logged.
"""

from __future__ import annotations

import collections
import time
from dataclasses import dataclass, field

from .image import Image
from .model import Context, Preempted, TrapError, Waiting
from .wasi import ModelMemory, ProcExit, Wasi, _grants

SPAWN = "wasi.thread-spawn"
QUANTUM = 256
MAX_THREADS = 32
TIMED_OUT = 2


class Deadlock(Exception):
    """Every thread waits, with no timeout: nothing can ever wake one."""


@dataclass
class Thread:
    tid: int
    ctx: Context
    waiting: int | None = None          # the address it waits on
    deadline: int | None = None         # time.monotonic_ns() at which its wait times out
    seq: int = 0                        # when it started waiting (oldest woken first)
    retired_at_switch: list[int] = field(default_factory=list)


class Threads:
    """One threaded program on the model."""

    def __init__(self, img: Image, wasi: Wasi, max_pages: int = 256, quantum: int = QUANTUM,
                 max_threads: int = MAX_THREADS, trace_switches: bool = False, **ctx_kw):
        self.img, self.wasi, self.quantum = img, wasi, quantum
        self.max_threads, self.max_pages, self.ctx_kw = max_threads, max_pages, ctx_kw
        self.by = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
        self.hosts = {self.by[k]: f for k, f in _grants(img, wasi).items()}
        if SPAWN in self.by:
            self.hosts[self.by[SPAWN]] = self._spawn
        self.threads: dict[int, Thread] = {}
        self.ready: collections.deque[int] = collections.deque()
        self.next_tid = 1
        self.wait_seq = 0
        self.switches = 0
        self.max_live = 1
        self.waits = self.notifies = self.woken = self.timeouts = 0
        self.log: list[tuple[int, int]] | None = [] if trace_switches else None
        main = self._context(None)
        wasi.bind(ModelMemory(main))
        self.memory = main.mem
        self.threads[0] = Thread(0, main)

    def _context(self, memory: bytearray | None) -> Context:
        c = Context(self.img, imports=self.hosts, max_pages=self.max_pages, memory=memory,
                    **self.ctx_kw)
        c.notifier = self._notify
        c.fuel_yield = True
        return c

    # -------------------------------------------------------------- host functions
    def _spawn(self, args: list[int]) -> list[int]:
        if len(self.threads) >= self.max_threads:
            return [(-1) & 0xFFFF_FFFF]           # wasi-libc: pthread_create fails (EAGAIN)
        tid = self.next_tid
        self.next_tid += 1
        ctx = self._context(self.memory)          # a new instance on the same memory
        ctx.prepare(self.img.export("wasi_thread_start").index, [tid, args[0] & 0xFFFF_FFFF])
        self.threads[tid] = Thread(tid, ctx)
        self.ready.append(tid)
        self.max_live = max(self.max_live, len(self.threads))
        return [tid]

    def _notify(self, ea: int, count: int) -> int:
        self.notifies += 1
        waiters = sorted((t for t in self.threads.values() if t.waiting == ea),
                         key=lambda t: t.seq)[:count]
        for t in waiters:                         # result 0 is already on its stack
            t.waiting = t.deadline = None
            self.ready.append(t.tid)
        self.woken += len(waiters)
        return len(waiters)

    # --------------------------------------------------------------------- running
    def run(self) -> int:
        """Run `_start` and every thread it spawns; returns the exit status."""
        main = self.threads[0].ctx
        main.prepare(self.img.export("_start").index, [])
        self.ready.append(0)
        try:
            while True:
                tid = self._next()
                if tid is None:
                    return 0
                if self._slice(tid):              # the main thread's _start returned
                    return 0
        except ProcExit as e:
            return e.code

    def _next(self) -> int | None:
        while True:
            self._timeouts()
            while self.ready:
                tid = self.ready.popleft()
                if tid in self.threads and self.threads[tid].waiting is None:
                    return tid
            if not self.threads:
                return None
            deadlines = [t.deadline for t in self.threads.values() if t.deadline is not None]
            if not deadlines:
                raise Deadlock(f"{len(self.threads)} threads wait and none can be woken")
            time.sleep(max(0, min(deadlines) - time.monotonic_ns()) / 1e9)

    def _timeouts(self):
        now = time.monotonic_ns()
        for t in self.threads.values():
            if t.deadline is not None and t.deadline <= now:
                t.ctx.stack[t.ctx.sp - 1] = TIMED_OUT
                self.timeouts += 1
                t.waiting = t.deadline = None
                self.ready.append(t.tid)

    def _slice(self, tid: int) -> bool:
        t = self.threads[tid]
        c = t.ctx
        c.fuel = self.quantum
        self.switches += 1
        if self.log is not None:
            self.log.append((tid, c.retired))
        try:
            c.resume()
        except Preempted:
            self.ready.append(tid)
            return False
        except Waiting as w:
            self.waits += 1
            t.waiting = w.ea
            t.seq = self.wait_seq
            self.wait_seq += 1
            t.deadline = time.monotonic_ns() + w.timeout if w.timeout > 0 else None
            return False
        except TrapError as e:
            e.tid = tid
            raise
        # the call returned: the main thread's _start, or a thread's wasi_thread_start
        del self.threads[tid]
        return tid == 0


def run_threads(module: bytes | Image, wasi: Wasi, **kw) -> tuple[int, Threads]:
    """Run a wasip1(-threads) command on the model; returns (exit status, the runner)."""
    from .convert import convert
    img = convert(bytes(module)) if isinstance(module, (bytes, bytearray)) else module
    th = Threads(img, wasi, **kw)
    return th.run(), th
