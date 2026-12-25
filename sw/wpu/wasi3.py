"""WASI 0.3 in the manager (R3 step C): the async canonical ABI and the host functions.

A WASI 0.3 program starts operations and waits for them: an import lowered `async`
returns at once, a stream or future is read and written through its two ends, and
`waitable-set.wait` blocks until one of a set has an event. `Async` is the
specification's state machine (component-model, CanonicalABI.md) for one program: ends,
waitable sets and subtasks are handles in its table.

A call of an export is a `Task`. A function lifted async with a callback runs in pieces:
it returns to say what it waits for, and its callback is called with the event. Any
other function that waits does so in the middle of a host call; the program is then left
there (`Parked`), and whoever called it goes on. At most one task of a program is left
like that, and others wait to be started (`exclusive`), so a program needs one stack.

Nothing sleeps in a host call: `Sched.turn`, with no program running, moves what the
host can move, and goes on with one task whose event has come, or sleeps until the next
timer. If nothing can ever come, it traps.

The host's side of a stream is a `Source` (the program reads: stdin) or a `Sink` (it
writes: stdout).

The host functions (`P3`) take and return component values, lifted and lowered by
their type (canon.py), unlike 0.2's, whose lowering is written out.
"""

from __future__ import annotations

import dataclasses
import math
import time
from dataclasses import dataclass
from typing import Callable

from . import canon
from .bulk import Parked
from .canon import M32, AbiTrap
from .wasi import ProcExit

BLOCKED = M32
COMPLETED, DROPPED, CANCELLED = 0, 1, 2           # what became of a copy
MAX_LENGTH = (1 << 28) - 1
# events
E_NONE, E_SUBTASK, E_STREAM_READ, E_STREAM_WRITE, E_FUTURE_READ, E_FUTURE_WRITE, E_CANCELLED = range(7)
IDLE, COPYING, CANCELLING, DONE = range(4)        # an end's state
STARTING, STARTED, RETURNED, CANCELLED_BEFORE_STARTED, CANCELLED_BEFORE_RETURNED = range(5)     # a subtask's


class Waitable:
    def __init__(self):
        self.event: Callable[[], tuple[int, int, int]] | None = None
        self.at = 0                           # when it happened
        self.set: WaitableSet | None = None

    def join(self, s: WaitableSet | None) -> None:
        if self.set is not None:
            self.set.elems.remove(self)
        self.set = s
        if s is not None:
            s.elems.append(self)

    def take(self) -> tuple[int, int, int]:
        e, self.event = self.event, None
        return e()


class WaitableSet:
    def __init__(self):
        self.elems: list[Waitable] = []
        self.waiting = 0                      # tasks that wait for it

    def first(self) -> Waitable | None:
        """The one whose event happened first, however late anybody looks: what comes
        first must not depend on how busy the core is."""
        return min((w for w in self.elems if w.event is not None), key=lambda w: w.at, default=None)

    def since(self) -> int | None:
        w = self.first()
        return None if w is None else w.at

    def take(self) -> tuple[int, int, int] | None:
        w = self.first()
        if w is None:
            return None
        self.elems.remove(w)                  # (the next one first, next time)
        self.elems.append(w)
        return w.take()


class Subtask(Waitable):
    """An async call that had not returned at once, in the caller's table: a host
    function's, or another program's. `cancel` asks the other side to stop."""

    def __init__(self, cancel: Callable[[], None]):
        super().__init__()
        self.cancel = cancel
        self.state, self.delivered, self.cancelled, self.handle = STARTING, False, False, 0
        self.over: Callable[[], None] = lambda: None      # when its end is delivered
        self.flat: list[int] = []                 # the results of an import not lowered async

    @property
    def resolved(self) -> bool:
        return self.state >= RETURNED

    def now(self, state: int, at: int | None = None) -> None:
        self.state = state
        self.at = time.monotonic_ns() if at is None else at
        if self.handle:
            self.event = self._event

    def _event(self) -> tuple[int, int, int]:
        if self.resolved:
            self.deliver()
        return E_SUBTASK, self.handle, self.state

    def deliver(self) -> None:
        self.delivered = True
        self.over()


@dataclass(eq=False)
class Wait:
    """What a task waits for: `ready` gives something but None once it has come, and
    `then` takes that. `due`: a time it may come at. `cancellable`: a request to cancel
    the task ends the wait. `since`: when it came, if not at `due`, nor when the wait
    began (`began`)."""
    ready: Callable[[], object]
    then: Callable[[object], object]
    due: int | None = None
    cancellable: bool = False
    since: Callable[[], int | None] | None = None
    began: int = dataclasses.field(default_factory=lambda: time.monotonic_ns())

    def came(self) -> float:
        """When what it waits for came: whoever waited for the first goes on first."""
        if self.since is not None:
            t = self.since()
            return math.inf if t is None else t
        return self.began if self.due is None else self.due


class Task:
    """A call of an export. `returns` takes its result (None, None: cancelled)."""

    def __init__(self, inst: Async, t: canon.Func, returns: Callable[[object, bool], None],
                 callback: str | None = None, post: str | None = None):
        self.inst, self.t, self.returns, self.callback, self.post = inst, t, returns, callback, post
        self.storage: list[int] = []              # of the task (context.get), between callbacks
        self.returned = self.over = False
        self.cancel = 0                           # 1: asked to, 2: and told so
        self.wait: Wait | None = None

    # ------------------------------------------------------------------ its course
    def begin(self, name: str, args: Callable[[], list[int]]) -> None:
        """Start it, now or when the program lets it in."""
        a = self.inst

        def start(_=None):
            if self.t.async_:
                a.exclusive = self
            core = args()
            self.run(lambda: a.side.call(name, core))
        if self.t.async_ and (a.pressure or a.exclusive or a.entering):
            a.entering += 1

            def enter(_):
                a.entering -= 1
                start()
            self.sleep(Wait(lambda: None if a.pressure or a.exclusive else True, enter))
        else:
            start()

    def sleep(self, w: Wait) -> None:
        self.wait = w
        self.inst.sched.waiting.append(self)

    def go(self) -> bool:
        """Go on, if what it waits for has come."""
        w = self.wait
        v = w.ready()
        if v is None:
            return False
        self.inst.sched.waiting.remove(self)
        self.wait = None
        w.then(v)
        return True

    def run(self, f: Callable[[], list[int]]) -> None:
        """A piece of it: until it ends, or waits in a host call."""
        a = self.inst
        was, a.task = a.task, self
        try:
            got = f()
        except Parked as p:
            w = p.wait
            self.sleep(Wait(w.ready, lambda v: self.run(lambda: a.side.answer(w.then(v))), w.due, w.cancellable,
                            w.since, w.began))
            return
        finally:
            a.task = was
        if self.callback is None:
            self.result(canon.lift_result(self.t, a.side, got))
            if self.post is not None:
                a.side.call(self.post, got)
            self.end()
        else:
            self.next(*got)

    def next(self, code: int, *storage: int) -> None:
        """What `start` or the callback returned."""
        a, self.storage = self.inst, list(storage)
        k, s = code & 0xF, None
        if k > 2:
            raise AbiTrap(f"callback code {k}")
        if k == 0:
            if not self.returned:
                raise AbiTrap("a task that ended without a result")
            self.end()
            return
        a.exclusive = None
        if k == 2:
            s = a.w.get((code & M32) >> 4, "set")
            s.waiting += 1

        def back(e):
            if s is not None:
                s.waiting -= 1
            a.exclusive = self
            self.run(lambda: a.side.call(self.callback, [*e, *self.storage]))

        def ready():
            if a.exclusive is not None:
                return None
            return self.told() or (s.take() if s is not None else (E_NONE, 0, 0))
        self.sleep(Wait(ready, back, cancellable=True, since=None if s is None else s.since))

    def came(self) -> float:
        return 0 if self.cancel == 1 and self.wait.cancellable else self.wait.came()

    def told(self):
        """The event of a cancel it has not been told of."""
        if self.cancel != 1:
            return None
        self.cancel = 2
        return E_CANCELLED, 0, 0

    def result(self, v, cancelled: bool = False) -> None:
        if self.returned:
            raise AbiTrap("a task that returns twice")
        if self in self.inst.w.lent.values():
            raise AbiTrap("a borrowed handle kept past its call")
        self.returned = True
        if self.inst.sched.main is self:
            self.inst.sched.main = None
        self.returns(v, cancelled)

    def end(self) -> None:
        self.over = True
        if self.inst.exclusive is self:
            self.inst.exclusive = None

    def ask_cancel(self) -> None:
        self.cancel = 1
        if self.wait is not None and self.wait.cancellable:
            self.go()


class Sched:
    """All the programs' tasks that wait."""

    def __init__(self, parts: list[Async]):
        self.parts, self.waiting = parts, []
        self.main: Task | None = None             # run's, if a signal can cancel it and none has
        for p in parts:
            p.sched = self

    def step(self) -> None:
        for p in self.parts:
            p.step()

    def turn(self) -> None:
        """With no program running: one task goes on, or time passes. A signal cancels
        the program's own task, if that can be told (D-102)."""
        t = self.main
        if t is not None and t.inst.w.signal():
            self.main, t.cancel = None, 1
            if t.wait is not None and t.wait.cancellable and t.go():
                return
        self.step()
        if any(t.go() for t in sorted(self.waiting, key=Task.came)):
            return
        times = [r.due for p in self.parts for _, r, _ in p.pending] + \
            [t.wait.due for t in self.waiting if t.wait.due is not None]
        if self.main is not None and self.main.wait.cancellable:
            times.append(time.monotonic_ns() + 10_000_000)     # (a signal may come)
        if not times:                             # (the model's stdin is all there)
            raise AbiTrap("a wait that nothing can end")
        time.sleep(max(0, min(times) - time.monotonic_ns()) / 1e9)


class Buffer:
    """Elements in a program's memory, to be written or read."""

    def __init__(self, side: canon.Side, t, ptr: int, n: int):
        if n > MAX_LENGTH:
            raise AbiTrap(f"a buffer of {n} elements")
        if t is not None:
            canon._area(side, ptr, n * canon.size(t), canon.align(t), "a buffer")
        self.side, self.t, self.ptr, self.n, self.done = side, t, ptr, n, 0

    @property
    def remain(self) -> int:
        return self.n - self.done

    def _next(self, k: int) -> int:
        p = self.ptr + self.done * canon.size(self.t)
        self.done += k
        return p

    def read(self, k: int):
        """k elements: bytes for u8, else a list."""
        p = self._next(k)
        return [None] * k if self.t is None else canon._lift_list(self.side, ("list", self.t), p, k)

    def write(self, vs) -> None:
        p = self._next(len(vs))
        if isinstance(vs, bytes):
            self.side.mem.write(p, vs)
        elif self.t is not None:
            for i, v in enumerate(vs):
                canon.store(self.side, self.t, v, p + i * canon.size(self.t))


class End(Waitable):
    """One end of a stream or future. `other`: the other end, or the host's `Source`
    or `Sink`; None once that is dropped."""

    def __init__(self, t, readable: bool):
        super().__init__()
        self.t, self.readable = t, readable       # t: ("stream" | "future", element)
        self.state, self.other, self.buffer, self.handle = IDLE, None, None, 0

    @property
    def code(self) -> int:
        return (E_STREAM_READ if self.t[0] == "stream" else E_FUTURE_READ) + (not self.readable)

    def notify(self, n: int = 0) -> None:
        """The copy got n elements far: an event, whose value is settled when taken."""
        def event():
            self.buffer = None
            if self.t[0] == "future":
                r = COMPLETED if n else DROPPED if self.other is None else CANCELLED
                self.state = IDLE if r == CANCELLED else DONE
                return self.code, self.handle, r
            if self.other is None:
                r, self.state = DROPPED, DONE
            else:
                r, self.state = CANCELLED if self.state == CANCELLING else COMPLETED, IDLE
            return self.code, self.handle, r | n << 4
        self.event, self.at = event, time.monotonic_ns()

    def copy(self, b: Buffer) -> None:
        self.state, o = COPYING, self.other
        if o is None:                             # (the event came when it was dropped)
            if self.event is None:
                self.notify()
        elif not isinstance(o, End):
            self.buffer = b
            o.step(self)
        elif o.buffer is None:
            self.buffer = b
        else:
            # (between two ends of one component only numbers may go: the specification)
            if b.side is o.buffer.side and self.t[1] is not None and self.t[1] not in canon.INTS:
                raise AbiTrap("a stream of other than numbers, read and written by one component")
            k = min(b.remain, o.buffer.remain)
            if k:
                if self.readable:
                    b.write(o.buffer.read(k))
                else:
                    o.buffer.write(b.read(k))
                self.notify(b.done)
                o.notify(o.buffer.done)
                if not o.buffer.remain:
                    o.buffer = None
            elif b.remain or self.readable and not o.buffer.remain:
                o.notify()
                o.buffer, self.buffer = None, b
            else:
                self.notify()

    def cancel(self) -> None:
        self.state = CANCELLING
        if self.event is None:
            self.notify()

    def drop(self) -> None:
        o, self.other = self.other, None
        if isinstance(o, End):
            o.other = None
            if o.state != DONE and o.event is None:
                o.notify()
        elif o is not None:
            o.closed()
        self.join(None)


class Source:
    """The host writes: `read(n)` gives up to n elements, none at the end, or None: not
    yet. For a future, its value once."""

    def __init__(self, read: Callable[[int], object]):
        self.read, self.end, self.over = read, None, False

    def step(self, e: End) -> None:
        if e.buffer is None or e.event is not None:
            return
        if not e.buffer.remain:                   # (a read of nothing: is it ready?)
            return e.notify()
        # (one element of a future, once)
        vs = self.read(e.buffer.remain)
        if vs is None:
            return None
        if len(vs):
            e.buffer.write(vs)
            return e.notify(e.buffer.done)
        e.other, self.over = None, True
        return e.notify()

    def closed(self) -> None:
        self.over = True


class Sink:
    """The host reads: `write(elements)` takes them; `close()` when the writer is gone."""

    def __init__(self, write: Callable[[object], None], close: Callable[[], None]):
        self.write, self.close = write, close

    def step(self, e: End) -> None:
        if e.buffer is None or e.event is not None:
            return
        if e.buffer.remain:
            self.write(e.buffer.read(e.buffer.remain))
        e.notify(e.buffer.done)

    def closed(self) -> None:
        self.close()


class Promise:
    """A future's value, given later."""

    def __init__(self, v=None):
        self.v = None if v is None else [v]

    def set(self, v) -> None:
        self.v = [v]

    def read(self, _n: int):
        v = self.v
        return v


class Async:
    """One program's async state: `side` is the program (compose.Part: memory, realloc,
    handles in `side.w`)."""

    def __init__(self, side):
        self.side, self.w = side, side.w
        # the host's functions that go on: the subtask, its result to come, how it is stored
        self.pending: list[tuple[Subtask, Later, Callable[[], None]]] = []
        self.sched: Sched | None = None
        self.task: Task | None = None             # the one that runs
        self.exclusive: Task | None = None        # the one in a call that may wait
        self.entering = self.pressure = 0

    # ------------------------------------------------------------------ ends
    def host_end(self, t, host) -> End:
        """The readable end of a stream or future the host writes."""
        e = End(t, True)
        e.other = host
        return e

    def add(self, e) -> int:
        e.handle = self.w.new("end" if isinstance(e, End) else "subtask", e)
        return e.handle

    def end(self, h: int, t, readable: bool) -> End:
        e = self.w.get(h, "end")
        if e.t != t or e.readable != readable:
            raise AbiTrap(f"handle {h} is another end than {t[0]}'s")
        return e

    def lift_end(self, h: int, t) -> End:
        """A readable end given away."""
        e = self.end(h, t, True)
        if e.state != IDLE or e.set is not None:
            raise AbiTrap(f"a {t[0]} given away while it is used")
        self.w.drop(h, "end")
        return e

    def waitable(self, h: int):
        e = self.w.handles[h] if 0 < h < len(self.w.handles) else None
        if e is None or e[0] not in ("end", "subtask"):
            raise AbiTrap(f"handle {h} is not a waitable")
        return e[1]

    # ------------------------------------------------------------------ progress
    def step(self) -> None:
        """What the host can do now: finished calls, data for waiting reads."""
        for p in [p for p in self.pending if p[1]()]:
            self.pending.remove(p)
            p[2]()
            p[0].now(RETURNED, p[1].due)
        for h in list(self.w.handles):
            if h is not None and h[0] == "end" and isinstance(h[1].other, (Source, Sink)):
                h[1].other.step(h[1])

    def park(self, ready: Callable[[], object], then: Callable[[object], list[int]], due: int | None = None,
             cancellable: bool = False, since: Callable[[], int | None] | None = None) -> list[int]:
        """A host call that waits: `then`'s results once `ready` gives something, now or
        after the program was left in the call."""
        t = self.task
        got = (lambda: t.told() or ready()) if cancellable and t is not None else ready
        self.sched.step()
        v = got()
        if v is not None:
            return then(v)
        if t is None or not t.t.async_:
            raise AbiTrap("a wait in a function that is not async")
        raise Parked(Wait(got, then, due, cancellable, since))

    # ------------------------------------------------------------------ calls
    def main(self, name: str, callback: str | None, async_: bool) -> int:
        """wasi:cli/run's run: its status."""
        out: list = []
        t = Task(self, canon.Func((), ("result", None, None), async_),
                 lambda v, cancelled: out.append(128 + self.w.signal() if cancelled else v[0]), callback)
        if callback is not None and self.w.signal is not None:
            self.sched.main = t
        t.begin(name, list)
        while not t.over:
            self.sched.turn()
        return out[0]

    def call(self, im, callee: Async, args: list[int]) -> list[int]:
        """An import that is another program's function (compose.Import)."""
        side, t = self.side, im.type
        args, at = canon.split(t, args, im.async_)
        sub = Subtask(lambda: None)
        lends: list[int] = []

        def start() -> list[int]:
            side.lending = lends
            if im.direct:                     # (it checks its values and copies its lists)
                side.lend(callee.side, im.lends, args)
                sub.now(STARTED)
                return args
            v = canon.lift_args(t, side, args, im.async_)
            callee.side.borrower = task
            core = canon.lower_args(t, callee.side, v)
            sub.now(STARTED)
            return core

        def returns(v, cancelled: bool) -> None:
            if not cancelled:
                sub.flat = canon.lower_result(t, side, v, at)
            sub.now(CANCELLED_BEFORE_RETURNED if cancelled else RETURNED)

        def cancel() -> None:
            if sub.state == STARTING:
                self.sched.waiting.remove(task)
                callee.entering -= 1
                sub.now(CANCELLED_BEFORE_STARTED)
            else:
                task.ask_cancel()
        sub.cancel, sub.over = cancel, lambda: side.lent_over(lends)
        task = Task(callee, t, returns, im.callback, im.post)
        task.begin(im.name, start)
        if im.async_:
            if sub.resolved:
                sub.deliver()
                return [sub.state]
            return [sub.state | self.add(sub) << 4]

        def done(_) -> list[int]:
            sub.deliver()
            return sub.flat
        return self.park(lambda: sub.resolved or None, done, since=lambda: sub.at if sub.resolved else None)

    # ------------------------------------------------------------------ imports
    def host(self, f: Callable, t: canon.Func, async_: bool) -> Callable[[list[int]], list[int]]:
        """An import of the host's function f, lowered `async` or not. An async function
        may return a `Later`."""
        side = self.side

        def call(args: list[int]) -> list[int]:
            args, at = canon.split(t, args, async_)
            side.lending = lends = []
            v = canon.lift_args(t, side, args, async_)
            if at is not None:
                canon._at(side, t.result, at)
            r = f(self, *v)
            side.lent_over(lends)
            if not isinstance(r, Later):
                out = canon.lower_result(t, side, r, at)
            elif not async_:
                return self.park(lambda: r() or None, lambda _: canon.lower_result(t, side, r.value(), at), r.due)
            elif r():
                canon.lower_result(t, side, r.value(), at)
            else:
                s = Subtask(lambda: None)

                def cancel() -> None:             # (the host's calls stop at once)
                    self.pending.remove(p)
                    s.now(CANCELLED_BEFORE_RETURNED)
                p = s, r, lambda: canon.lower_result(t, side, r.value(), at)
                s.state, s.cancel = STARTED, cancel
                self.pending.append(p)
                return [STARTED | self.add(s) << 4]
            return [RETURNED] if async_ else out
        return call

    def builtin(self, name: str, t, async_: bool) -> Callable[[list[int]], list[int]]:
        kind, _, op = name.partition(".")
        if kind in canon.ENDS:
            f = getattr(self, "_" + op.partition("-")[0])
            readable = op.endswith(("read", "readable"))
            return lambda a: f(t, readable, async_, *a)
        f = getattr(self, "_" + name.replace(".", "_").replace("-", "_"))
        if name == "task.return":
            return lambda a: f(t, a)
        flag = name in ("subtask.cancel", "waitable-set.wait", "waitable-set.poll", "thread.yield")
        return (lambda a: f(async_, *a)) if flag else lambda a: f(*a)

    def _new(self, t, _r, _a) -> list[int]:
        r, w = End(t, True), End(t, False)
        r.other, w.other = w, r
        return [self.add(r) | self.add(w) << 32]

    def _copy(self, t, readable, async_, h, ptr, n) -> list[int]:
        e = self.end(h & M32, t, readable)
        if e.state != IDLE or e.set is not None and not async_:
            raise AbiTrap(f"a {t[0]} used while it is busy")
        e.copy(Buffer(self.side, t[1], ptr & M32, n & M32))
        return self.settled(e, async_)

    def _read(self, t, _r, async_, h, ptr, n=1) -> list[int]:
        return self._copy(t, True, async_, h, ptr, n)

    def _write(self, t, _r, async_, h, ptr, n=1) -> list[int]:
        return self._copy(t, False, async_, h, ptr, n)

    def settled(self, e: Waitable, async_: bool) -> list[int]:
        if e.event is None and async_:
            return [BLOCKED]
        return self.park(lambda: e.event, lambda _: [e.take()[2]], since=lambda: e.at if e.event else None)

    def _cancel(self, t, readable, async_, h) -> list[int]:
        e = self.end(h & M32, t, readable)
        if e.state != COPYING or e.set is not None and not async_:
            raise AbiTrap("a cancel of no copy")
        e.cancel()
        return self.settled(e, async_)

    def _drop(self, t, readable, _a, h) -> list[int]:
        e = self.end(h & M32, t, readable)
        if e.state in (COPYING, CANCELLING) or t[0] == "future" and not readable and e.state != DONE:
            raise AbiTrap(f"a {t[0]}'s end dropped while it is used")
        self.w.drop(h & M32, "end")
        e.drop()
        return []

    def _waitable_set_new(self) -> list[int]:
        return [self.w.new("set", WaitableSet())]

    def _event(self, e, ptr: int) -> list[int]:
        canon._area(self.side, ptr, 8, 4, "an event")
        self.side.mem.write(ptr, e[1].to_bytes(4, "little") + e[2].to_bytes(4, "little"))
        return [e[0]]

    def _waitable_set_wait(self, cancellable, h, ptr) -> list[int]:
        s = self.w.get(h & M32, "set")
        s.waiting += 1

        def got(e):
            s.waiting -= 1
            return self._event(e, ptr & M32)
        return self.park(s.take, got, cancellable=cancellable, since=s.since)

    def _waitable_set_poll(self, cancellable, h, ptr) -> list[int]:
        s = self.w.get(h & M32, "set")
        self.sched.step()
        return self._event(cancellable and self.task.told() or s.take() or (E_NONE, 0, 0), ptr & M32)

    def _waitable_set_drop(self, h) -> list[int]:
        s = self.w.get(h & M32, "set")
        if s.elems or s.waiting:
            raise AbiTrap("a waitable set dropped while it is used")
        self.w.drop(h & M32, "set")
        return []

    def _waitable_join(self, h, s) -> list[int]:
        self.waitable(h & M32).join(self.w.get(s & M32, "set") if s & M32 else None)
        return []

    def _subtask_cancel(self, async_, h) -> list[int]:
        s = self.w.get(h & M32, "subtask")
        if s.delivered or s.cancelled or s.set is not None:
            raise AbiTrap("a cancel of a call that is over, cancelled or waited for")
        self.sched.step()
        if not s.resolved:
            s.cancelled = True
            s.cancel()
        if not s.resolved and async_:
            return [BLOCKED]
        return self.park(lambda: s.resolved or None, lambda _: [s.take()[2]],
                         since=lambda: s.at if s.resolved else None)

    def _subtask_drop(self, h) -> list[int]:
        s = self.w.get(h & M32, "subtask")
        if not s.delivered:
            raise AbiTrap("a call dropped before its end was seen")
        self.w.drop(h & M32, "subtask")
        s.join(None)
        return []

    def _task_return(self, t, args) -> list[int]:
        task = self.task
        if task.callback is None or t != task.t.result:
            raise AbiTrap("task.return of another task's result")
        fs = canon.flat(t)
        v = None if t is None else canon._lift_flat(self.side, t, iter(args)) if len(fs) <= canon.MAX_FLAT_PARAMS \
            else canon.load(self.side, t, canon._at(self.side, t, args[0] & M32))
        task.result(v)
        return []

    def _task_cancel(self) -> list[int]:
        if self.task.callback is None or self.task.cancel != 2:
            raise AbiTrap("a task cancelled that was not told to")
        self.task.result(None, True)
        return []

    def _thread_yield(self, cancellable) -> list[int]:
        t = self.task
        if t is None or not t.t.async_:           # (nobody else can go on)
            return [0]
        raise Parked(Wait(lambda: cancellable and t.told() or (E_NONE,), lambda e: [int(e[0] == E_CANCELLED)],
                          cancellable=cancellable))

    # one thread (`thread.new-indirect` is refused): no other to resume, or to resume it
    def _thread_index(self) -> list[int]:
        return [1]

    def _thread_suspend(self) -> list[int]:
        raise AbiTrap("the only thread suspended")

    def _thread_resume_later(self, h) -> list[int]:
        raise AbiTrap(f"no thread {h & M32} to resume")

    _thread_suspend_then_resume = _thread_yield_then_resume = _thread_resume_later

    def _backpressure_inc(self) -> list[int]:
        self.pressure += 1
        return []

    def _backpressure_dec(self) -> list[int]:
        self.pressure -= 1
        if self.pressure < 0:
            raise AbiTrap("backpressure below none")
        return []


class Later:
    """A host function's result at a time to come: `due` (monotonic ns)."""

    def __init__(self, due: int, value=None):
        self.due, self._v = due, value

    def __call__(self) -> bool:
        return time.monotonic_ns() >= self.due

    def value(self):
        return self._v


# ----------------------------------------------------------------- host functions
P3: dict[tuple[str, str], Callable] = {}
OK, ERR = (0, None), 1
NONE = (0, None)


def fn(iface: str, name: str):
    def deco(f):
        P3[(iface, name)] = f
        return f
    return deco


def grant(iface: str, name: str) -> Callable | None:
    i, _, ver = iface.partition("@")
    return P3.get((i, name)) if ver.startswith("0.3.") else None


RESULT = ("future", ("result", None, ("enum", ("io", "illegal-byte-sequence", "pipe"))))

fn("wasi:cli/environment", "get-arguments")(lambda a: list(a.w.args))
fn("wasi:cli/environment", "get-environment")(
    lambda a: [[k, v] for k, _, v in (x.partition(b"=") for x in a.w.env)])
fn("wasi:cli/environment", "get-initial-cwd")(lambda a: NONE)


@fn("wasi:cli/exit", "exit")
def _exit(a: Async, status):
    a.w.exit_code = int(status[0] != 0)
    raise ProcExit(a.w.exit_code)


@fn("wasi:cli/exit", "exit-with-code")
def _exit_with_code(a: Async, code):
    a.w.exit_code = code
    raise ProcExit(code)


@fn("wasi:cli/stdin", "read-via-stream")
def _stdin(a: Async):
    w = a.w
    end = Promise()

    def read(n: int) -> bytes:
        b = w.stdin[w.stdin_pos:w.stdin_pos + min(n, 1 << 20)]
        w.stdin_pos += len(b)
        if not b:
            end.set(OK)
        return b
    src = Source(read)
    src.closed = lambda: end.set(OK)
    return [a.host_end(("stream", "u8"), src), a.host_end(RESULT, Source(end.read))]


def _out(fd: int):
    def write(a: Async, data: End):
        end, o = Promise(), data.other
        sink = Sink(a.w.out[fd], lambda: end.set(OK))
        if isinstance(o, End):                    # the program writes: to the sink from now on
            o.other = sink
            sink.step(o)
        elif isinstance(o, Source):               # a stream of the host's own, passed on
            while len(b := o.read(1 << 16)):
                a.w.out[fd](b)
            end.set(OK)
        else:
            end.set(OK)
        return a.host_end(RESULT, Source(end.read))
    return write


fn("wasi:cli/stdout", "write-via-stream")(_out(1))
fn("wasi:cli/stderr", "write-via-stream")(_out(2))
for _w in ("stdin", "stdout", "stderr"):
    fn(f"wasi:cli/terminal-{_w}", f"get-terminal-{_w}")(lambda a: NONE)
for _w in ("input", "output"):
    fn(f"wasi:cli/terminal-{_w}", f"[resource-drop]terminal-{_w}")(
        lambda a, h, k=f"terminal-{_w}": a.w.drop(h, k))

fn("wasi:clocks/monotonic-clock", "now")(lambda a: time.monotonic_ns())
fn("wasi:clocks/monotonic-clock", "get-resolution")(lambda a: 1)
fn("wasi:clocks/monotonic-clock", "wait-until")(lambda a, t: Later(t))
fn("wasi:clocks/monotonic-clock", "wait-for")(lambda a, d: Later(time.monotonic_ns() + d))
fn("wasi:clocks/system-clock", "now")(lambda a: list(divmod(a.w.clock(), 1_000_000_000)))
fn("wasi:clocks/system-clock", "get-resolution")(lambda a: 1)
fn("wasi:random/random", "get-random-bytes")(lambda a, n: a.w.random(n))
fn("wasi:random/random", "get-random-u64")(lambda a: int.from_bytes(a.w.random(8), "little"))
fn("wasi:random/insecure", "get-insecure-random-bytes")(lambda a, n: a.w.random(n))
fn("wasi:random/insecure", "get-insecure-random-u64")(lambda a: int.from_bytes(a.w.random(8), "little"))
fn("wasi:random/insecure-seed", "get-insecure-seed")(
    lambda a: [int.from_bytes(a.w.random(8), "little") for _ in range(2)])
# (no file system in this manager, as for 0.2: no preopened directories)
fn("wasi:filesystem/preopens", "get-directories")(lambda a: [])
