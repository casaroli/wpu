"""Lock-holder preemption on one core (docs/r2.md §8, §9; D-081): a model experiment.
Patches wpu.model.Context (this process only; the model itself is unchanged) to
emulate candidate core rules, then runs threaded programs (make wasi-progs builds
them) and counts switches, waits and instructions.

  lock_holder.py              every rule on lockbench and the Rust threads program
  lock_holder.py candidate    today, rule 1 (agreed) and rule 1 + the candidate on every
                              threaded program; each the mean and standard deviation over
                              quanta 240..272, since one schedule can be off by 10 %
  lock_holder.py quantum      rule 1 alone with a quantum of 1024 and 4096 on the lock programs
  lock_holder.py rust         the Rust threads program (std's Mutex spins by loads), one and eight
                              workers: today, rule 1, the candidate, and a quantum of 1024

  defer: an atomic that writes nonzero over 0 (a lock taken) opens a section, one
         that writes 0 over nonzero (released) closes it; while a section is open
         the slice's end is put off, up to CAP instructions per slice. (Rejected: a
         counter that starts at 0 opens a section that never closes.)
  cas:   a successful compare-exchange from 0 to nonzero (how musl and Rust std take
         a lock; counters use fetch-add) opens a window of CAP instructions; a slice
         that ends inside it runs on to its end, or to an atomic store of 0 or an atomic
         read-modify-write of 0 over nonzero, and at most CAP instructions past the
         slice's end in all (a compare-exchange from 0
         after that does not extend it).
  debt:  with cas, the instructions a slice ran past its end are taken off the
         context's next slice, so a context's share of the core stays the quantum.
  yield: an atomic read-modify-write that leaves memory unchanged (musl's a_spin is
         cmpxchg 0->0 on a stack slot; a failed cmpxchg) ends the slice.
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sw"))
import wpu.model as M
from wpu import isa
from wpu.convert import convert
from wpu.threads import Threads
from wpu.wasi import Wasi

MODE = {"defer": False, "yield": False, "cap": 4096, "q": 256, "cas": False, "debt": False}
CTXS: list = []
CUR: list = [None]          # the context executing now


def sched_yield(self):
    # On the WPU sched_yield is a host call: the context is out of the core while the
    # daemon serves it and the others run. The model's WASI returns at once and the
    # thread keeps its slice, so here it ends the slice, as on the WPU.
    if CUR[0] is not None:
        CUR[0].yield_now = True
        CUR[0].host_yield = True
    return orig_sched_yield(self)

orig_atomic, orig_exec, orig_resume = M.Context._atomic, M.Context._exec, M.Context.resume
orig_sched_yield = Wasi.sched_yield


def atomic(self, i, pc, nxt):
    changed = []
    orig_store = M.Context._store

    def st(ea, size, v):
        old = int.from_bytes(self.mem[ea:ea + size], "little")
        changed.append((old, v & ((1 << 8 * size) - 1)))
        return orig_store(self, ea, size, v)
    self._store = st
    try:
        r = orig_atomic(self, i, pc, nxt)
    finally:
        del self._store
    rmw = i.info.cls == isa.Cls.RMW or (i.info.op >> 3) == isa.ATOM_CMPXCHG
    cas = i.info.cls != isa.Cls.RMW and (i.info.op >> 3) == isa.ATOM_CMPXCHG
    store = i.info.cls == isa.Cls.ATOM and (i.info.op >> 3) == isa.ATOM_STORE
    if MODE["cas"]:
        for old, new in changed:
            if cas and old == 0 and new != 0:          # a lock taken: compare-exchange from 0
                self.win = self.retired + MODE["cap"]   # for at most cap instructions
            elif new == 0 and (store or old != 0):
                # released: an atomic store of 0 (a store does not read the old value,
                # in the core either) or a read-modify-write that writes 0 over nonzero
                self.win = 0
    if MODE["defer"]:
        for old, new in changed:
            if old == 0 and new != 0:
                self.cs = getattr(self, "cs", 0) + 1
            elif old != 0 and new == 0:
                self.cs = max(0, getattr(self, "cs", 0) - 1)
    if MODE["yield"] and rmw and all(o == n for o, n in changed):
        self.yield_now = True              # no store (cmpxchg failed) or the same value
    return r


def exec_(self, insn, pc):
    if self.fuel == MODE["q"]:
        self.deferred = 0
        self.over = 0
        if MODE["debt"] and getattr(self, "debt", 0):
            self.fuel -= min(self.debt, MODE["q"] - 1)   # pay for the last slice's overrun
            self.debt = 0
    CUR[0] = self
    r = orig_exec(self, insn, pc)
    if getattr(self, "yield_now", False):
        self.yield_now = False
        if getattr(self, "host_yield", False):
            self.host_yield = False
        else:
            self.yields = getattr(self, "yields", 0) + 1
        if self.fuel is not None and self.fuel > 1:
            self.fuel = 1                   # _run takes it to 0: preempted before the next
    elif MODE["defer"] and getattr(self, "cs", 0) > 0 and self.fuel == 1:
        if getattr(self, "deferred", 0) < MODE["cap"]:
            self.fuel += 1
            self.deferred = getattr(self, "deferred", 0) + 1
    elif MODE["cas"] and self.fuel == 1 and self.retired < getattr(self, "win", 0) \
            and getattr(self, "over", 0) < MODE["cap"]:
        self.fuel += 1                                 # the slice ends after the window
        self.over = getattr(self, "over", 0) + 1       # at most cap past the slice's end
        self.debt = getattr(self, "debt", 0) + 1
    return r


def resume(self):
    if self not in CTXS:
        CTXS.append(self)
    self.yield_unchanged = False            # the model's own rule 1: MODE["yield"] decides
    return orig_resume(self)


M.Context._atomic, M.Context._exec, M.Context.resume = atomic, exec_, resume
Wasi.sched_yield = sched_yield


def run(wasm, args, err=None):
    CTXS.clear()
    out = bytearray()
    w = Wasi(args=["prog", *args], stdout=out.extend, stderr=(err.extend if err is not None else out.extend))
    th = Threads(convert(wasm), w, max_pages=4096, quantum=MODE["q"])
    t0 = time.time()
    code = th.run()
    ok = code == 0 and ("correct" in out.decode())
    instr = sum(c.retired for c in CTXS)
    ylds = sum(getattr(c, "yields", 0) for c in CTXS)
    return ok, th.switches, th.waits, instr, ylds, time.time() - t0


LB = Path(ROOT / "build/board/wasi/lockbench.wasm").read_bytes()
RS = Path(ROOT / "build/board/wasi/threads.wasm").read_bytes()
CASES = [("heavy 1x2000", LB, ["heavy", "1", "2000"]), ("heavy 4x2000", LB, ["heavy", "4", "2000"]),
         ("heavy 8x2000", LB, ["heavy", "8", "2000"]), ("light 8x20000", LB, ["light", "8", "20000"]),
         ("pingpong 2x500", LB, ["pingpong", "2", "500"]), ("rust 8x1000", RS, ["8", "1000"])]
CONFIGS = [("Q256", dict(q=256)), ("Q4096", dict(q=4096)),
           ("Q256+defer", dict(q=256, defer=True)), ("Q256+yield", dict(q=256, **{"yield": True})),
           ("Q256+both", dict(q=256, defer=True, **{"yield": True}))] + \
          [(f"defer cap {c}", dict(q=256, defer=True, cap=c)) for c in (64, 128, 256)] + \
          [("both cap 256", dict(q=256, defer=True, cap=256, **{"yield": True}))] + \
          [("cas 256", dict(q=256, cas=True, cap=256)),
           ("yield+cas 256", dict(q=256, cas=True, cap=256, **{"yield": True}))]

if sys.argv[1:] == ["candidate"]:       # D-081's candidate rule on every threaded program we have
    RB = Path(ROOT / "build/board/wasi/rayonbench.wasm").read_bytes()
    PT = Path(ROOT / "build/board/wasi/pthreads.wasm").read_bytes()
    CASES = [("heavy 8x2000", LB, ["heavy", "8", "2000"]), ("light 8x20000", LB, ["light", "8", "20000"]),
             ("pingpong 4x200", LB, ["pingpong", "4", "200"]), ("pthreads 8x2000", PT, ["8", "2000"]),
             ("rust 8x1000", RS, ["8", "1000"]), ("rayon sum 8x5000", RB, ["sum", "8", "5000"]),
             ("rayon sort 8x5000", RB, ["sort", "8", "5000"]), ("std rw 8x2000", RB, ["rw", "8", "2000"]),
             ("spinlock 8x2000", RB, ["spin", "8", "2000"]), ("cas ctr 8x5000", RB, ["cas", "8", "5000"])]
    CONFIGS = [("today", dict(q=256)), ("rule 1", dict(q=256, **{"yield": True})),
               ("rule 1+cand", dict(q=256, cas=True, cap=256, **{"yield": True})),
               ("+cand+debt", dict(q=256, cas=True, cap=256, debt=True, **{"yield": True}))]

if sys.argv[1:] == ["quantum"]:       # the alternative to the window: rule 1 with a longer quantum
    import statistics
    RB = Path(ROOT / "build/board/wasi/rayonbench.wasm").read_bytes()
    PT = Path(ROOT / "build/board/wasi/pthreads.wasm").read_bytes()
    CASES = [("heavy 8x2000", LB, ["heavy", "8", "2000"]), ("pthreads 8x2000", PT, ["8", "2000"]),
             ("std rw 8x2000", RB, ["rw", "8", "2000"]), ("spinlock 8x2000", RB, ["spin", "8", "2000"])]
    print(f"{'case':18} {'quantum':>8} {'ok':3} {'switches':>9} {'instr':>10} {'sd':>7}   (rule 1 only; "
          "means over the quantum -6 %, -3 %, 0, +3 %, +6 %)")
    for name, wasm, args in CASES:
        for q0 in (1024, 4096):
            rs = []
            for q in (round(q0 * f) for f in (0.94, 0.97, 1.0, 1.03, 1.06)):
                MODE.update({"defer": False, "yield": True, "cap": 4096, "cas": False, "debt": False, "q": q})
                rs.append(run(wasm, args))
            ok = all(r[0] for r in rs)
            sw, ins = (statistics.mean(r[k] for r in rs) for k in (1, 3))
            sd = statistics.stdev(r[3] for r in rs)
            print(f"{name:18} {q0:8d} {'ok' if ok else 'BAD':3} {sw:9.0f} {ins:10.0f} {sd:7.0f}", flush=True)
    sys.exit(0)

if sys.argv[1:] == ["fair"]:          # the candidate against a thread that games it
    import re
    RB = Path(ROOT / "build/board/wasi/rayonbench.wasm").read_bytes()
    print("rayonbench greedy, 2 threads x 20000 items: how far the greedy thread got when the plain one ended")
    for cname, cfg in [("today", dict()), ("rule 1", {"yield": True}),
                       ("rule 1+cand", {"yield": True, "cas": True, "cap": 256}),
                       ("+cand+debt", {"yield": True, "cas": True, "cap": 256, "debt": True})]:
        MODE.update({"defer": False, "yield": False, "cap": 4096, "cas": False, "debt": False, "q": 256}, **cfg)
        err = bytearray()
        ok, sw, wt, ins, yl, dt = run(RB, ["greedy", "2", "20000"], err)
        at = int(re.search(rb"done (\d+) of", err).group(1))
        print(f"  {cname:12} {'ok' if ok else 'BAD'}  greedy at {at:6d} of 20000  ({sw} switches)", flush=True)
    sys.exit(0)

if sys.argv[1:] == ["candidate"]:
    import statistics
    QS = (240, 248, 252, 256, 260, 264, 272)
    print(f"{'case':18} {'config':12} {'ok':3} {'switches':>9} {'waits':>7} {'instr':>10} {'sd':>7}"
          f"   (means over quanta {QS[0]}..{QS[-1]})")
    for name, wasm, args in CASES:
        for cname, cfg in CONFIGS:
            rs = []
            for q in QS:
                MODE.update({"defer": False, "yield": False, "cap": 4096, "cas": False, "debt": False}, **cfg)
                MODE["q"] = q
                rs.append(run(wasm, args))
            ok = all(r[0] for r in rs)
            sw, wt, ins = (statistics.mean(r[k] for r in rs) for k in (1, 2, 3))
            sd = statistics.stdev(r[3] for r in rs)
            print(f"{name:18} {cname:12} {'ok' if ok else 'BAD':3} {sw:9.0f} {wt:7.0f} {ins:10.0f} {sd:7.0f}",
                  flush=True)
    sys.exit(0)

if sys.argv[1:] == ["rust"]:           # the Rust threads program: std's Mutex spins by loads
    import statistics
    QS = (240, 248, 252, 256, 260, 264, 272)
    print(f"{'case':18} {'config':12} {'ok':3} {'switches':>9} {'waits':>7} {'instr':>10} {'sd':>7} {'yields':>7}"
          f"   (means over quanta {QS[0]}..{QS[-1]})")
    configs = (("today", {}, 256), ("rule 1", {"yield": True}, 256),
               ("rule 1+cand", {"yield": True, "cas": True, "cap": 256}, 256),
               ("+cand+debt", {"yield": True, "cas": True, "cap": 256, "debt": True}, 256),
               ("today 1024", {}, 1024), ("rule 1 1024", {"yield": True}, 1024))
    for name, args in (("rust 1x2000", ["1", "2000"]), ("rust 8x2000", ["8", "2000"])):
        for cname, cfg, q0 in configs if args[0] != "1" else configs[:2]:
            rs = []
            for q in QS:
                MODE.update({"defer": False, "yield": False, "cap": 4096, "cas": False, "debt": False,
                             "q": round(q * q0 / 256)}, **cfg)
                rs.append(run(RS, args))
            ok = all(r[0] for r in rs)
            sw, wt, ins, yl = (statistics.mean(r[k] for r in rs) for k in (1, 2, 3, 4))
            sd = statistics.stdev(r[3] for r in rs)
            print(f"{name:18} {cname:12} {'ok' if ok else 'BAD':3} {sw:9.0f} {wt:7.0f} {ins:10.0f} {sd:7.0f} {yl:7.0f}",
                  flush=True)
    sys.exit(0)

print(f"{'case':18} {'config':12} {'ok':3} {'switches':>9} {'waits':>7} {'instr':>10} {'yields':>7}")
for name, wasm, args in CASES:
    for cname, cfg in CONFIGS:
        MODE.update({"defer": False, "yield": False, "cap": 4096, "cas": False, "debt": False}, **cfg)
        ok, sw, wt, ins, yl, dt = run(wasm, args)
        print(f"{name:18} {cname:12} {'ok' if ok else 'BAD':3} {sw:9d} {wt:7d} {ins:10d} {yl:7d}  ({dt:.1f} s)",
              flush=True)
