#!/usr/bin/env python3
"""What do threads across two cores gain, and which kind of coherence do they need?
(docs/r4.md §9)

  tools/bench/spread_model.py [NAME ...] [--jobs N] [--miss N]

The reference model runs a threaded program instruction by instruction on one or two cores, the
one whose clock is behind next, and counts cycles: a cost for each kind of instruction, a
direct-mapped cache for each core, a lock for the atomics of a program on both cores, contexts
that are swapped when there are more threads than contexts. It is an estimate: no pipeline, no write
buffer that fills up, no slots. Only the time in which the program has more than one thread counts."""
import argparse
import collections
import multiprocessing
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sw"))
from wpu import isa  # noqa: E402
from wpu.convert import convert  # noqa: E402
from wpu.model import TrapError  # noqa: E402
from wpu.threads import Threads  # noqa: E402
from wpu.wasi import ProcExit, Wasi  # noqa: E402

BASE, ATOMIC, SWITCH, HOST = 1.15, 8, 10, 1500      # cycles; a host call takes 15 us
PHASE, HOLD, SEEN = 0.5, 6, 4                       # update: a write's wait, an atomic's before and after
LOAD_CTX = 2500                                     # a context loaded or saved: 25 us
SLICE = 10_000_000                                  # 100 ms: then a thread gives its context up
PROGRAMS = {                                         # small: the model runs 0.1 million instructions a second
    "pthreads 4": ("pthreads", ["4", "1000"]),
    "heavy 4": ("lockbench", ["heavy", "4", "1000"]),
    "light 4": ("lockbench", ["light", "4", "16000"]),
    "pingpong 2": ("lockbench", ["pingpong", "2", "400"]),
    "pingpong 4": ("lockbench", ["pingpong", "4", "200"]),
    "rayon sum 4": ("rayonbench", ["sum", "4", "8000"]),
    "rayon sort 4": ("rayonbench", ["sort", "4", "1000"]),
    "rwlock 4": ("rayonbench", ["rw", "4", "800"]),
    "spinlock 4": ("rayonbench", ["spin", "4", "800"]),
    "cas 4": ("rayonbench", ["cas", "4", "2000"]),
}
# name: cores, contexts of each, cache lines of each, coherence, cycles until a write is done.
# snoop: a core drops the lines the other one writes; update: it takes the new bytes over (r4.md
# §9: every write waits for its core's cycle of two, an atomic for the other core to see it, a miss for
# the other core's writes on their way to DDR); flush: an atomic read empties the core's own cache; uncached
SETUPS = {
    "1 core": (1, 8, 1024, None, 0),
    "snoop": (2, 2, 512, "snoop", 40),
    "snoop, 10": (2, 2, 512, "snoop", 10),
    "update": (2, 2, 512, "update", 40),
    "update, 4 ctx": (2, 4, 512, "update", 40),
    "flush": (2, 2, 512, "flush", 40),
    "uncached": (2, 2, 512, "uncached", 40),
}


class Core:
    def __init__(self, ctxs: int, lines: int):
        self.t, self.ctxs, self.lines = 0.0, ctxs, lines
        self.tags = [-1] * lines
        self.held: dict[int, float] = {}            # thread: since when it has a context
        self.ready: collections.deque[int] = collections.deque()
        self.cur, self.left, self.last_store = None, 0, 0.0


class Spread(Threads):
    def __init__(self, img, wasi, cores, ctxs, lines, how, drain, miss, **kw):
        self.cores = [Core(ctxs, lines) for _ in range(cores)]
        self.how, self.miss, self.drain = how, miss, drain
        self.home: dict[int, int] = {}
        self.lock_free = 0.0
        self.began = self.ended = None              # the other threads: the first one's start, the last one's work
        self.n = collections.Counter()
        super().__init__(img, wasi, **kw)

    def _context(self, memory):
        c = super()._context(memory)
        c.fuel = None

        def note(f):
            def ea(addr, off, size):
                at = f(addr, off, size)
                self.touched = (at, size)
                return at
            return ea
        c._mem_ea, c._atomic_ea = note(c._mem_ea), note(c._atomic_ea)
        c._unchanged = lambda: setattr(self, "unchanged", True)
        return c

    def _place(self, tid):
        n = [sum(h == k for t, h in self.home.items() if t in self.threads) for k in range(len(self.cores))]
        self.home[tid] = k = n.index(min(n))
        return self.cores[k]

    def _spawn(self, args):
        r = super()._spawn(args)
        self.ready.clear()
        if r[0] in self.threads:
            k = self._place(r[0])
            self.began = self.began or self.now.t
            k.ready.append(r[0])
            k.t = max(k.t, self.now.t) if len(k.ready) == 1 and k.cur is None else k.t
        return r

    def _notify(self, ea, count):
        self.notifies += 1
        w = sorted((t for t in self.threads.values() if t.waiting == ea), key=lambda t: t.seq)[:count]
        for t in w:
            t.waiting = None
            k = self.cores[self.home[t.tid]]
            if k.cur is None and not k.ready:
                k.t = max(k.t, self.now.t)
            k.ready.append(t.tid)
        self.woken += len(w)
        return len(w)

    def _read(self, k, ea, size):
        """The cycles a read waits."""
        c = 0
        for line in range(ea >> 6, (ea + size - 1 >> 6) + 1):
            if self.how == "uncached":
                c += self.miss
                self.n["misses"] += 1
            elif k.tags[line % k.lines] != line:
                k.tags[line % k.lines] = line
                c += self.miss
                self.n["misses"] += 1
                if self.how == "update":            # the other core's writes first
                    c += max([0] + [min(self.drain, o.last_store + self.drain - k.t) for o in self.cores if o is not k])
        return c

    def _wrote(self, k, ea, size):
        k.t += PHASE * (self.how == "update")
        k.last_store = k.t
        if self.how == "snoop":
            for o in self.cores:
                for line in range(ea >> 6, (ea + size - 1 >> 6) + 1):
                    if o is not k and o.tags[line % o.lines] == line:
                        o.tags[line % o.lines] = -1
                        self.n["dropped"] += 1

    def _pick(self, k):
        """The core's next thread; loads a context if it has none."""
        for i in range(len(k.ready)):
            tid = k.ready[i]
            if tid not in self.threads:
                continue
            if tid not in k.held:
                if len(k.held) >= k.ctxs:
                    out = [t for t in k.held if t not in self.threads or self.threads[t].waiting is not None]
                    out = out or [t for t, since in k.held.items() if k.t - since > SLICE]
                    if not out:
                        continue
                    if out[0] in self.threads:
                        k.t += LOAD_CTX
                    del k.held[out[0]]
                k.t += LOAD_CTX
                k.held[tid] = k.t
                self.n["loads"] += 1
            del k.ready[i]
            k.t += SWITCH
            k.cur, k.left = tid, self.quantum
            return True
        return False

    def run(self):
        main = self.threads[0].ctx
        main.prepare(self.img.export("_start").index, [])
        self._place(0).ready.append(0)
        try:
            while True:
                ks = [k for k in self.cores if k.cur is not None or k.ready]
                if not ks:
                    raise RuntimeError("deadlock")
                k = min(ks, key=lambda k: k.t)
                if k.cur is None and not self._pick(k):
                    k.t = min([o.t for o in ks if o is not k] + [k.t + 1000]) + 1000
                    continue
                if self._step(k):
                    return 0
        except ProcExit as e:
            return e.code

    def _step(self, k):
        self.now = k
        th = self.threads[k.cur]
        c = th.ctx
        pc = c.pc
        i = c._decode(pc)
        cls, op = i.info.cls, i.info.op
        self.touched, self.unchanged = None, False
        hosts = len(c.host_log)
        old = None
        if cls == isa.Cls.BLK:
            n, s, d = (c.stack[c.sp - j] & 0xFFFFFFFF for j in (1, 2, 3))
            old = n, s, d
        notified = self.notifies
        done = c._exec(i, pc)
        c.retired += 1
        k.t += BASE
        self.n["insns"] += 1
        spread = len(self.cores) > 1
        if len(c.host_log) != hosts:
            k.t += HOST
        if cls == isa.Cls.LOAD:
            k.t += self._read(k, *self.touched)
        elif cls == isa.Cls.STORE:
            self._wrote(k, *self.touched)
        elif cls == isa.Cls.BLK and old[0]:
            n, s, d = old
            m = min(n, 64)
            k.t += m / 4 * (1 if op == 1 else 2)
            if op == 0:
                k.t += self._read(k, s, m)
            self._wrote(k, d, m)
        elif cls in (isa.Cls.ATOM, isa.Cls.RMW):
            kind = None if cls == isa.Cls.RMW else op >> 3
            self.n["atomics"] += 1
            k.t += ATOMIC
            load = kind == isa.ATOM_LOAD
            if self.how == "flush" and kind not in (isa.ATOM_STORE, isa.ATOM_NOTIFY, isa.ATOM_FENCE):
                k.tags = [-1] * k.lines
            if spread and not load:                 # its writes in DDR; alone; its own write in DDR
                if self.how == "update":
                    k.t = max(k.t, self.lock_free) + HOLD
                else:
                    k.t = max(k.t, k.last_store + self.drain, self.lock_free) + 4
            if self.touched and kind not in (isa.ATOM_STORE, isa.ATOM_NOTIFY):
                k.t += self._read(k, *self.touched)
            if kind in (None, isa.ATOM_STORE, isa.ATOM_CMPXCHG) and not self.unchanged:
                self._wrote(k, *self.touched)
                if self.how == "update":
                    k.t += SEEN
                elif spread:
                    k.t += self.drain
                    k.last_store = 0
            if notified != self.notifies:
                k.t += 10 * spread
            if spread and not load:
                self.lock_free = k.t
        if k.cur != 0:
            self.ended = k.t
        k.left -= 1
        if done:
            if isinstance(done, tuple):
                self.waits += 1
                th.waiting, th.seq = done[1], self.wait_seq
                self.wait_seq += 1
            else:
                tid = th.tid
                del self.threads[tid]
                k.held.pop(tid, None)
                if tid == 0:
                    return True
            k.cur = None
        elif k.left <= 0 or self.unchanged:
            if k.ready:
                k.ready.append(k.cur)
                k.cur = None
            else:
                k.left = self.quantum
        return False


def one(job):
    name, setup, miss = job
    prog, args = PROGRAMS[name]
    out = bytearray()
    w = Wasi(args=[prog, *args], stdout=out.extend, stderr=lambda b: None)
    img = convert((ROOT / "build/board/wasi" / f"{prog}.wasm").read_bytes())
    s = Spread(img, w, *SETUPS[setup], miss, max_pages=4096)
    try:
        code = s.run()
    except (TrapError, RuntimeError) as e:
        return name, setup, None, str(e), s.n
    return name, setup, s.ended - s.began, (code, bytes(out)), s.n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*", default=list(PROGRAMS))
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--miss", type=int, default=50, help="cycles of a cache miss (0.5 us on the board)")
    ap.add_argument("--all", action="store_true", help="also without a cache for the shared memory")
    a = ap.parse_args()
    setups = [s for s in SETUPS if a.all or s != "uncached"]
    jobs = [(n, s, a.miss) for n in a.names for s in setups]
    with multiprocessing.Pool(a.jobs) as pool:
        res = {}
        for name, setup, t, out, n in pool.imap(one, jobs):
            res[name, setup] = t, out, n
            if setup == setups[-1]:
                t1, o1, n1 = res[name, "1 core"]
                if t1 is None:
                    print(f"{name}: {o1}")
                    continue
                line = f"{name:13} {n1['insns'] / 1e6:5.2f} M, {1000 * n1['atomics'] / n1['insns']:6.2f} atomics a 1,000 | {t1 / 1e5:7.1f} ms |"
                for s in setups[1:]:
                    t, o, _ = res[name, s]
                    line += f" {s} " + (f"x{t1 / t:4.2f}" if t else f"({o})") + ("" if o == o1 else "!")
                sn = res[name, "snoop"][2]
                print(line + f" | snoop: {sn['misses']} misses, {sn['dropped']} lines dropped, {sn['loads']} loads", flush=True)


if __name__ == "__main__":
    main()
