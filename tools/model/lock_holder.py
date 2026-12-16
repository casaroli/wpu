"""Lock-holder preemption on one core (docs/r2.md §8, §9; D-081): a model experiment.
Patches wpu.model.Context (this process only; the model itself is unchanged) to
emulate two candidate core rules, then runs lockbench and the Rust threads program
(make wasi-progs builds both) and counts switches, waits and instructions.

  defer: an atomic that writes nonzero over 0 (a lock taken) opens a section, one
         that writes 0 over nonzero (released) closes it; while a section is open
         the slice's end is put off, up to CAP instructions per slice. (Rejected: a
         counter that starts at 0 opens a section that never closes.)
  cas:   a successful compare-exchange from 0 to nonzero (how musl and Rust std take
         a lock; counters use fetch-add) opens a window of CAP instructions; a slice
         that ends inside it runs on to its end, or to a write of 0 over nonzero.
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

MODE = {"defer": False, "yield": False, "cap": 4096, "q": 256, "cas": False}
CTXS: list = []

orig_atomic, orig_exec, orig_resume = M.Context._atomic, M.Context._exec, M.Context.resume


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
    if MODE["cas"]:
        for old, new in changed:
            if cas and old == 0 and new != 0:          # a lock taken: compare-exchange from 0
                self.win = self.retired + MODE["cap"]   # for at most cap instructions
            elif old != 0 and new == 0:
                self.win = 0                           # released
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
    r = orig_exec(self, insn, pc)
    if getattr(self, "yield_now", False):
        self.yield_now = False
        self.yields = getattr(self, "yields", 0) + 1
        if self.fuel is not None and self.fuel > 1:
            self.fuel = 1                   # _run takes it to 0: preempted before the next
    elif MODE["defer"] and getattr(self, "cs", 0) > 0 and self.fuel == 1:
        if getattr(self, "deferred", 0) < MODE["cap"]:
            self.fuel += 1
            self.deferred = getattr(self, "deferred", 0) + 1
    elif MODE["cas"] and self.fuel == 1 and self.retired < getattr(self, "win", 0):
        self.fuel += 1                                 # the slice ends after the window
    return r


def resume(self):
    if self not in CTXS:
        CTXS.append(self)
    return orig_resume(self)


M.Context._atomic, M.Context._exec, M.Context.resume = atomic, exec_, resume


def run(wasm, args):
    CTXS.clear()
    out = bytearray()
    w = Wasi(args=["prog", *args], stdout=out.extend, stderr=out.extend)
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
         ("pingpong 2x500", LB, ["pingpong", "2", "500"]), ("rust 8x1000", RS, ["threads", "8", "1000"])]
CONFIGS = [("Q256", dict(q=256)), ("Q4096", dict(q=4096)),
           ("Q256+defer", dict(q=256, defer=True)), ("Q256+yield", dict(q=256, **{"yield": True})),
           ("Q256+both", dict(q=256, defer=True, **{"yield": True}))] + \
          [(f"defer cap {c}", dict(q=256, defer=True, cap=c)) for c in (64, 128, 256)] + \
          [("both cap 256", dict(q=256, defer=True, cap=256, **{"yield": True}))] + \
          [("cas 256", dict(q=256, cas=True, cap=256)),
           ("yield+cas 256", dict(q=256, cas=True, cap=256, **{"yield": True}))]

print(f"{'case':16} {'config':12} {'ok':3} {'switches':>9} {'waits':>7} {'instr':>10} {'yields':>7}")
for name, wasm, args in CASES:
    for cname, cfg in CONFIGS:
        MODE.update({"defer": False, "yield": False, "cap": 4096, "cas": False}, **cfg)
        ok, sw, wt, ins, yl, dt = run(wasm, args)
        print(f"{name:16} {cname:12} {'ok' if ok else 'BAD':3} {sw:9d} {wt:7d} {ins:10d} {yl:7d}  ({dt:.1f} s)",
              flush=True)
