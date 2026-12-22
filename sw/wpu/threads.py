"""Threads on the reference model (R2, D-074..D-077).

A program built for wasm32-wasip1-threads runs as several model contexts that share
one linear memory, the way the WPU runs it as several hardware contexts:

- `wasi.thread-spawn(start_arg)` instantiates the module again on the same memory
  and calls `wasi_thread_start(tid, start_arg)` in the new context;
- a scheduler runs the threads round-robin, QUANTUM instructions each (the core's
  scheduler does the same; the managers set QUANTUM 1,024), and, as the core does
  (D-081), a slice ends early after an atomic read-modify-write or compare-exchange
  that leaves memory unchanged (a failed compare-exchange, musl's spin hint);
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
QUANTUM = 1024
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
        c.yield_unchanged = True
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


# ------------------------------------------------------------------ on the device
@dataclass
class Spawn:
    """One thread-spawn the manager served (the replay follows these)."""
    parent: int                 # the context that called thread-spawn
    ctx: int | None             # the new thread's context (None: the spawn failed)
    tid: int
    arg: int


class DeviceThreads:
    """One threaded program on the WPU (R2, D-077), served by this manager.

    The main thread is a `Program`. thread-spawn loads the module again in a free
    context on the same code and memory regions (`Program(mem_of=...)`), runs its start
    function and starts `wasi_thread_start(tid, arg)`; the spawning thread waits in
    its host call meanwhile, the others run on. One loop then serves every thread
    that stops (the core's o_run falls):
    - host calls (WASI, thread-spawn), as `Device._hostcall`;
    - memory.grow: the new pages are zeroed, then one GROW gives every thread the
      new size at once (VERSION 10, D-080) while the others run on;
    - the rest of a notify (HC_NOTIFY: timed waiters on the address, or SWAIT):
      timed waiters on the address wake, oldest first, up to the count left; the
      result is the total woken;
    - a timed wait: kept with its deadline; at the deadline its result becomes 2
      (timed out) and CMD_WAKE runs it again (a notify wakes it with 0);
    - proc_exit, a trap, or the main thread's return end the program.
    Waits without a timeout and their notifies stay in the core. `spawns` and `wakes`
    record what the manager decided, for the model's replay (`Replay`)."""

    def __init__(self, wpu, module, wasi: Wasi, max_pages: int = 256, stack_slots: int = 2048,
                 call_depth: int = 128, max_threads: int = MAX_THREADS, debug: bool = True,
                 poll_s: float = 0.001):
        from .convert import convert
        from .device import Program
        from .wasi import DeviceMemory
        img = convert(bytes(module)) if isinstance(module, (bytes, bytearray)) else module
        self.wpu, self.t, self.img, self.wasi = wpu, wpu.t, img, wasi
        self.kw = dict(max_pages=max_pages, stack_slots=stack_slots, call_depth=call_depth,
                       debug=debug)
        self.max_threads, self.poll_s = max_threads, poll_s
        self.hosts = dict(_grants(img, wasi))
        if any(f"{im.module}.{im.name}" == SPAWN for im in img.imports):
            self.hosts[SPAWN] = self._spawn
        self.spawns: list[Spawn] = []
        self.wakes: list[tuple[int, int, int | None]] = []   # (context, result, notifier)
        self.threads: dict = {}                               # context -> Program
        self.timed: dict[int, tuple[float, int, int]] = {}    # context -> (deadline, order, pa)
        self.next_tid = 1
        self.wait_seq = 0
        self.cur: int | None = None
        self.exit_code: int | None = None
        self.trap: TrapError | None = None
        self.max_live = 1
        self.grows = self.timeouts = self.host_notifies = 0
        self.main = Program(wpu, img, imports=self.hosts, **self.kw)   # runs the start function
        wasi.bind(DeviceMemory(self.main.dev))
        self.threads[self.main.dev.index] = self.main

    # -------------------------------------------------------------- host functions
    def _spawn(self, args: list[int]) -> list[int]:
        from .device import Program
        arg = args[0] & 0xFFFF_FFFF
        dev = next((d for d in self.wpu.contexts if not d.allocated), None)
        if len(self.threads) >= self.max_threads or dev is None:
            self.spawns.append(Spawn(self.cur, None, -1, arg))
            return [0xFFFF_FFFF]                  # wasi-libc: pthread_create fails (EAGAIN)
        tid = self.next_tid
        self.next_tid += 1
        try:
            p = Program(self.wpu, self.img, imports=self.hosts, ctx=dev.index,
                        mem_of=self.main, **self.kw)
        except MemoryError:
            dev.release()
            self.spawns.append(Spawn(self.cur, None, -1, arg))
            return [0xFFFF_FFFF]
        p.start("wasi_thread_start", tid, arg)
        self.threads[dev.index] = p
        self.spawns.append(Spawn(self.cur, dev.index, tid, arg))
        self.max_live = max(self.max_live, len(self.threads))
        return [tid]

    # --------------------------------------------------------------------- running
    def run(self, budget_s: float = 30.0) -> int:
        """Run `_start` and every thread it spawns; returns the exit status (raises
        TrapError for a trap, Deadlock if every thread waits for ever). `budget_s` is
        in the transport's time (simulated seconds in a simulation)."""
        from .device import Mismatch
        end = self.t.now() + budget_s
        self.main.start("_start")
        try:
            while self.exit_code is None and self.trap is None:
                if self.t.now() > end:
                    raise Mismatch(f"threads still running after {budget_s} s")
                self._step()
        finally:
            self._end()
        if self.trap is not None:
            raise self.trap
        return self.exit_code

    def _step(self) -> None:
        live = sum(1 << c for c in self.threads if c not in self.timed)
        now = self.t.now()
        wait = min((d for d, _, _ in self.timed.values()), default=now + self.poll_s) - now
        down = self.t.wait_any(live, max(0.0, min(wait, self.poll_s)))
        self._timeouts()
        if not down:
            self._deadlock()
            return
        for c in range(down.bit_length()):
            if down >> c & 1 and self.exit_code is None and self.trap is None:
                self._serve(c)

    def _deadlock(self) -> None:
        """Every thread WAITING without a timeout at one instant: nobody is left to
        notify. The states come from one read (STATES0 holds eight contexts): read
        one by one, a thread can be woken after its read and the waker wait before
        its own. A second look with no instruction retired in between covers the
        two registers of more than eight contexts."""
        from .device import S_WAITING
        if self.timed:
            return

        def waiting() -> bool:
            st = self.wpu.states()
            return all(st[c] == S_WAITING for c in self.threads)

        if not waiting():
            return
        r0 = [p.dev.retired for p in self.threads.values()]
        if waiting() and r0 == [p.dev.retired for p in self.threads.values()]:
            raise Deadlock(f"{len(self.threads)} threads wait and none can be woken")

    def _serve(self, c: int) -> None:
        from .device import (CMD_RESUME, HC_GROW, HC_NOTIFY, S_DONE, S_HALTED, S_HOSTCALL,
                             S_TRAPPED, S_WAITING, STATE_NAMES, Mismatch)
        p = self.threads[c]
        d = p.dev
        st = d.stop_state
        if st == S_HOSTCALL:
            kind = d.reg("HC_KIND")
            if kind == HC_NOTIFY:
                self._notify(d)
                d.command(CMD_RESUME)
            elif kind == HC_GROW:
                self._grow(d)
            else:
                self.cur = c
                try:
                    ok = d._hostcall()
                except ProcExit as e:
                    self.exit_code = e.code
                    return
                if ok:
                    d.command(CMD_RESUME)
                else:
                    self._trapped(p)
        elif st == S_WAITING:                   # a timed wait: its deadline is ours
            sp = d.reg("SP")
            timeout = d.rd64(d.STACK, sp + 1)
            self.timed[c] = (self.t.now() + timeout / 1e9, self.wait_seq, d.reg("WAIT_PA"))
            self.wait_seq += 1
        elif st == S_HALTED:                    # halted while it waited (memory.grow)
            d.command(CMD_RESUME)
        elif st == S_DONE:
            if p is self.main:                  # _start returned
                self.exit_code = 0
            else:                               # wasi_thread_start returned
                del self.threads[c]
                p.close()
        elif st == S_TRAPPED:
            self._trapped(p)
        else:
            raise Mismatch(f"thread on context {c}: unexpected state {STATE_NAMES[st]}")

    def _trapped(self, p) -> None:
        from .isa import Trap
        d = p.dev
        e = TrapError(Trap(d.reg("TRAP")), d.reg("TRAP_PC"), d.retired,
                      p.image.pcmap.get(d.reg("TRAP_PC")))
        e.ctx = d.index
        self.trap = e

    def _wake(self, c: int, result: int, notifier: int | None) -> None:
        from .device import CMD_WAKE
        d = self.threads[c].dev
        if result:
            d.wr64(d.STACK, d.reg("SP") - 1, result)
        d.command(CMD_WAKE)
        del self.timed[c]
        self.wakes.append((c, result, notifier))

    def _timeouts(self) -> None:
        now = self.t.now()
        for c in sorted(self.timed, key=lambda c: self.timed[c][1]):
            if self.timed[c][0] <= now:
                self.timeouts += 1
                self._wake(c, TIMED_OUT, None)

    def _notify(self, d) -> None:
        """The rest of a notify: the core woke `wkn` waiters and left the timed ones."""
        sp = d.reg("SP")
        count = d.rd64(d.STACK, sp + 1) & 0xFFFF_FFFF
        woken = d.reg("WAIT_INFO") >> 8 & 31
        pa = d.reg("WAIT_PA")
        n = 0
        for c in sorted((c for c in self.timed if self.timed[c][2] == pa),
                        key=lambda c: self.timed[c][1]):
            if woken + n >= count:
                break
            self._wake(c, 0, d.index)
            n += 1
        d.wr64(d.STACK, sp, woken + n)
        self.host_notifies += 1

    def _halt(self, d) -> bool:
        """Halt a running thread; True if it halted (it may stop on its own first)."""
        from .device import CMD_HALT, S_HALTED, S_RUNNING
        if d.state != S_RUNNING:
            return False
        d.set("CMD", CMD_HALT)
        while (st := d.state) == S_RUNNING:
            pass
        return st == S_HALTED

    def _grow(self, d) -> None:
        """memory.grow in one thread (VERSION 10, D-080): `_hostcall` raises the
        grower's MEM and zeroes the new pages; then one GROW gives the size to every
        context on the program's memory, the running ones too, and the grow retires.
        Other threads may use the new pages before it retires: the commit log has a
        GROW line where the core took the write, and the replay grows the model's
        memory there."""
        from .device import CMD_RESUME
        mem = d.reg("MEM")
        if d._hostcall():
            new = d.reg("MEM")
            if new != mem:
                d.set("GROW", new)
                self.grows += 1
        d.command(CMD_RESUME)

    def _end(self) -> None:
        """Stop every thread; free all but the main one (`close` frees it)."""
        for c, p in list(self.threads.items()):
            self._halt(p.dev)
            if p is not self.main:
                p.close()
                del self.threads[c]
        self.main.dev.make_ready()

    def close(self) -> None:
        self.main.close()


def run_threads_device(wpu, module, wasi: Wasi, **kw) -> tuple[int, DeviceThreads]:
    """Run a wasip1(-threads) command on the WPU; returns (exit status, the runner),
    whose main program stays loaded until `runner.close()`."""
    th = DeviceThreads(wpu, module, wasi, **kw)
    return th.run(), th


# ------------------------------------------------------------- lockstep (D-078)
@dataclass
class _MThread:
    tid: int
    ctx: Context
    calls: collections.deque           # (wasm function index, args) still to run
    in_call: bool = False
    waiting: int | None = None
    timed: bool = False
    seq: int = 0
    ended: bool = False


class Replay:
    """The model runs the interleaving the core ran, and every instruction must match.

    `feed` takes the core's commit log of a `DeviceThreads` run, in the order the core
    wrote it: `@<ctx> <retired> <pc> ...` lines, `@<ctx> WAKE <notifier>|host`, and
    `@<ctx> GROW <bytes>` (a grow by region: the shared memory grows there, and that
    context's memory.grow, when it retires, returns the size before it).
    Each run of one context's lines runs that thread on the model for as many
    instructions (its calls in turn: the start function, then `_start` or
    `wasi_thread_start`). The model's threads share one memory and their own WASI
    state (same configuration as the device's); thread-spawn returns the ids the
    manager gave (`spawns`), and a thread is created on the model when its first line
    or its spawn comes, whichever is first. A WAKE line wakes the thread on the model
    after checking that it waits: a core wake must be of a waiter without a timeout,
    the oldest on its address; a host wake is a timeout (result 2) or a notify the
    manager finished (`wakes`). The notifier's result is the number of wakes it
    made, each on its address."""

    def __init__(self, run: DeviceThreads, wasi: Wasi):
        img = run.img
        self.img, self.limits = img, run.main.limits
        by = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
        self.hosts = {by[k]: f for k, f in _grants(img, wasi).items()}
        if SPAWN in by:
            self.hosts[by[SPAWN]] = self._spawn
        self.on_ctx: dict[int, collections.deque] = {}
        self.by_parent: dict[int, collections.deque] = {}
        for s in run.spawns:
            self.by_parent.setdefault(s.parent, collections.deque()).append(s)
            if s.ctx is not None:
                self.on_ctx.setdefault(s.ctx, collections.deque()).append(s)
        self.made: set[int] = set()
        self.wakes = collections.deque(run.wakes)
        self.woke: dict[int, list[int]] = {}
        self.models: dict[int, _MThread] = {}
        self.seq = 0
        self.cur: int | None = None
        self.lines = self.groups = 0
        main = self._context(None)
        wasi.bind(ModelMemory(main))
        self.memory = main.mem
        calls = [(img.start, [])] if img.start is not None else []
        calls.append((img.export("_start").index, []))
        self.models[run.main.dev.index] = _MThread(0, main, collections.deque(calls))

    def _context(self, memory: bytearray | None) -> Context:
        import dataclasses
        c = Context(dataclasses.replace(self.img, start=None), imports=self.hosts,
                    memory=memory, fuel_yield=True, **self.limits)
        c.notifier = self._notify
        return c

    def _make(self, s: Spawn) -> _MThread:
        from .device import Mismatch
        q = self.on_ctx.get(s.ctx)
        if not q or q[0] is not s:
            raise Mismatch(f"thread {s.tid}: context {s.ctx} runs another thread first")
        old = self.models.get(s.ctx)
        if old is not None and not old.ended:
            raise Mismatch(f"thread {s.tid} on context {s.ctx}, where thread {old.tid} runs")
        q.popleft()
        self.made.add(id(s))
        calls = [(self.img.start, [])] if self.img.start is not None else []
        calls.append((self.img.export("wasi_thread_start").index, [s.tid, s.arg]))
        t = _MThread(s.tid, self._context(self.memory), collections.deque(calls))
        self.models[s.ctx] = t
        return t

    def _thread(self, c: int) -> _MThread:
        from .device import Mismatch
        t = self.models.get(c)
        if t is None or t.ended:
            q = self.on_ctx.get(c)
            if not q:
                raise Mismatch(f"lines of context {c}, which runs no thread")
            t = self._make(q[0])
        return t

    # -------------------------------------------------------------- host functions
    def _spawn(self, args: list[int]) -> list[int]:
        from .device import Mismatch
        q = self.by_parent.get(self.cur)
        if not q:
            raise Mismatch(f"context {self.cur} spawned a thread the manager did not")
        s = q.popleft()
        if s.arg != args[0] & 0xFFFF_FFFF:
            raise Mismatch(f"thread-spawn({args[0]}): the manager spawned with {s.arg}")
        if s.ctx is not None and id(s) not in self.made:
            self._make(s)
        return [s.tid & 0xFFFF_FFFF]

    def _notify(self, ea: int, count: int) -> int:
        from .device import Mismatch
        got = self.woke.pop(self.cur, [])
        if len(got) > count or any(a != ea for a in got):
            raise Mismatch(f"context {self.cur}: notify({ea:#x}, {count}) woke waiters on "
                           f"{[hex(a) for a in got]}")
        return len(got)

    # ---------------------------------------------------------------------- replay
    EVENTS = ("WAKE", "GROW", "PARK")

    def feed(self, lines: list[str]) -> None:
        i, n = 0, len(lines)
        while i < n:
            head, _, rest = lines[i].partition(" ")
            c = int(head[1:])
            ev = rest.split(" ", 1)[0]
            if ev in self.EVENTS:
                if ev == "WAKE":
                    self._wake(c, rest.split()[1])
                elif ev == "GROW":
                    self._grow(c, int(rest.split()[1]))
                i += 1
                continue
            j = i + 1
            while j < n and lines[j].startswith(head + " ") and \
                    lines[j].split(" ", 2)[1] not in self.EVENTS:
                j += 1
            self._run(c, lines[i:j])
            i = j

    def _grow(self, c: int, size: int) -> None:
        from .device import Mismatch
        from .model import PAGE
        t = self.models.get(c)
        if t is None or size % PAGE:
            raise Mismatch(f"GROW of context {c} to {size} bytes, memory {len(self.memory)}")
        if size > len(self.memory):                 # (a GROW never shrinks)
            t.ctx.grown_from = len(self.memory) // PAGE
            self.memory.extend(bytes(size - len(self.memory)))

    def finish(self) -> None:
        from .device import Mismatch
        if self.wakes:
            raise Mismatch(f"the manager woke {list(self.wakes)}, which the log does not show")
        left = {c: list(q) for c, q in self.on_ctx.items() if q}
        if left:
            raise Mismatch(f"spawned threads that never ran: {left}")

    def _run(self, c: int, group: list[str]) -> None:
        from .device import Mismatch, compare_traces
        t = self._thread(c)
        got: list[str] = []
        t.ctx.trace = got.append
        self.cur = c
        need = len(group)
        while len(got) < need:
            if t.waiting is not None:
                raise Mismatch(f"context {c} (thread {t.tid}) ran while it waits")
            if not t.in_call:
                if not t.calls:
                    break
                idx, args = t.calls.popleft()
                t.ctx.prepare(idx, args)
                t.in_call = True
            t.ctx.fuel = need - len(got)
            try:
                t.ctx.resume()
                t.in_call = False
                t.ended = not t.calls
            except Preempted:
                pass
            except Waiting as w:
                t.waiting, t.timed, t.seq = w.ea, w.timeout > 0, self.seq
                self.seq += 1
                break
            except TrapError:
                t.ended = True
                break
        t.ctx.trace = None
        self.lines += need
        self.groups += 1
        compare_traces(got, group, f"context {c} (thread {t.tid}), lines "
                                   f"{self.lines - need}..")

    def _wake(self, w: int, who: str) -> None:
        from .device import Mismatch
        t = self.models.get(w)
        if t is None or t.waiting is None:
            raise Mismatch(f"WAKE of context {w}, which does not wait")
        if who == "host":
            if not self.wakes:
                raise Mismatch(f"the core shows a host wake of context {w}; the manager made none")
            c, res, notifier = self.wakes.popleft()
            if c != w:
                raise Mismatch(f"host wake of context {w}; the manager woke {c}")
            if res == TIMED_OUT:
                if not t.timed:
                    raise Mismatch(f"context {w}: a wait without a timeout timed out")
                t.ctx.stack[t.ctx.sp - 1] = TIMED_OUT
            else:
                self.woke.setdefault(notifier, []).append(t.waiting)
        else:
            if t.timed:
                raise Mismatch(f"the core woke context {w}, whose wait has a timeout")
            older = [c for c, u in self.models.items() if u is not t and
                     u.waiting == t.waiting and not u.timed and u.seq < t.seq]
            if older:
                raise Mismatch(f"the core woke context {w} before older waiters {older}")
            self.woke.setdefault(int(who), []).append(t.waiting)
        t.waiting = None
