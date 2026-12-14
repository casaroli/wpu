#!/usr/bin/env python3
"""Write notebooks/wpu_m4.ipynb (the M4 demo) from the cells below; `make
board-notebook` installs it on the board and executes it there."""

import json
from pathlib import Path

CELLS = [
    ("md", """# WPU on the Ultra96-v2 (M4): eight isolated tenants in hardware

The WebAssembly Processing Unit runs WPU images (converted Wasm) directly in the
programmable logic. M4 gives it **eight hardware contexts**. Each context has its own
architectural state and its own regions of the code, stack, call-stack, globals, table
and memory pools, set in a descriptor that only the manager can write.

In this notebook:
1. eight tenants, three well-behaved and five hostile, run **at once**. Each hostile one
   is stopped by its own hardware check, and nothing it does reaches its neighbours;
2. a live view of the scheduler while long calls run, and pausing and resuming one tenant;
3. hardware breakpoints for one tenant only, and the debug capability;
4. throughput: eight copies of one program at once vs one alone, the model, and
   Wasmtime on the A53 (when installed).

Files: `make board-test` (on the PC) copies the overlay, the manager (`wpu/`) and the
programs to `/home/xilinx/wpu/m4`.

*This notebook drives the WPU from Python (the test manager, `sw/wpu`), as in M4.
Since R1, programs normally run as `./prog.wasm` through the daemon `wpu-mgrd`
(`docs/r1.md`, `docs/demo.md`). The daemon owns the WPU, so `make board-notebook`
stops it first; `sudo systemctl start wpu-mgrd` gives the WPU back to it.*"""),
    ("code", """import sys, time
M4 = "/home/xilinx/wpu/m4"
sys.path.insert(0, M4)
from pynq import Overlay
from wpu.device import Wpu, pynq_transport, Program, STATE_NAMES, CMD_HALT, CMD_RESUME
from wpu.model import Context, TrapError
from wpu.convert import convert
from wpu import tenants

ol = Overlay(f"{M4}/wpu.bit")
ip = ol.ip_dict["wpu_0"]
wpu = Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"]))
prog = lambda name: open(f"{M4}/programs/{name}.wasm", "rb").read()
{k: (hex(v) if k in ("ID", "BUILD") else v) for k, v in wpu.info().items()}"""),
    ("md", """## Eight tenants at once

The scenario is `wpu/tenants.py`, the same one the simulation test and the board test
run. Tenant *i* is in context *i*, with a one-page (64 KiB) memory region. Each tenant
is granted only the imports listed for it."""),
    ("code", """for i, t in enumerate(tenants.TENANTS):
    print(f"ctx {i}  {t.name:<14} {t.export + str(t.args):<16} grants {list(t.grant)!s:<14} "
          f"{'must trap ' + t.expect if t.expect else ''}")
    print(f"       {t.what}")"""),
    ("code", """modules = {t.name: prog(f"{t.name}.O2" if t.name in ("fib", "crc32") else t.name)
           for t in tenants.TENANTS}
printed = []
progs = tenants.load(wpu, modules, printed)
sw0, fence0, c0 = wpu.g("SWITCHES"), wpu.g("FENCE"), wpu.cycles
out = tenants.run(wpu, progs)
print(f"{wpu.cycles - c0} cycles, {wpu.g('SWITCHES') - sw0} context switches\\n")
for i, (name, o) in enumerate(out.items()):
    print(f"ctx {i}  {name:<14} {o}")
print("\\nprinted by the host for its tenants (ctx, value):", printed)"""),
    ("md", """Now check that the run was not just plausible. Each tenant's outcome, its **commit
signature** (a hash over every instruction it retired) and all of its linear memory
must equal a run of that module **alone** on the Python reference model. If a neighbour
had changed one byte or one instruction of this tenant's run, this check would fail.
The fence counter counts core accesses that the address fence had to block. It stays
0 because every out-of-bounds access is stopped earlier, by the instruction's own
check."""),
    ("code", """for line in tenants.verify(modules, progs, out):
    print(line)
print("fence blocks:", wpu.g("FENCE") - fence0)
for p in progs.values():
    p.close()"""),
    ("md", """## The scheduler, live

Eight long recursive calls. The table is refreshed while they run. Halfway through,
the manager pauses context 3 and later resumes it, as an orchestrator would do with a
misbehaving tenant. QUANTUM is how many instructions a context runs before the core
switches to the next RUNNING one (one cycle per switch)."""),
    ("code", """from IPython.display import clear_output
fibs = [Program(wpu, prog("fib.O2"), ctx=c) for c in range(8)]
wpu.gset("QUANTUM", 64)
for p in fibs:
    p.start("fib_rec", 30)

def table(note=""):
    st = wpu.states()
    clear_output(wait=True)
    print(f"{note}\\ncycle {wpu.cycles:>12}   in the core: ctx {wpu.g('CUR')}   switches {wpu.g('SWITCHES')}")
    for c, p in enumerate(fibs):
        print(f"  ctx {c}  {STATE_NAMES[st[c]]:<10} retired {p.dev.retired:>10}")

paused = resumed = False
while any(s == 1 for s in wpu.states()) or (paused and not resumed):
    if not paused and fibs[3].dev.retired > 2_000_000:
        fibs[3].dev.command(CMD_HALT); paused = True; t_pause = time.monotonic()
    if paused and not resumed and time.monotonic() - t_pause > 0.3:
        fibs[3].dev.command(CMD_RESUME); resumed = True
    table("fib_rec(30) on all eight contexts")
    time.sleep(0.05)
table("done")
print([p.wait().values for p in fibs])"""),
    ("md", """## Debugging one tenant while the others run

Breakpoints and watchpoints are per context, and they act only on contexts that have the
**debug capability** (the `DEBUG` descriptor bit, set by the manager). Below, a
breakpoint for context 1 stops it in the loop, while context 2, which runs the same code
with no breakpoint set for it, finishes. A tenant loaded with `debug=False` cannot be stepped or stopped, and
a `BRK` instruction in its code traps `ILLEGAL_OP` instead of halting."""),
    ("code", """dbg = convert(open(f"{M4}/debug_demo.wasm", "rb").read())
h = {"env.h": lambda a: [a[0] * 3 + 1]}
a = Program(wpu, dbg, h, ctx=1)
b = Program(wpu, dbg, h, ctx=2)
trace = []                                   # a pc in the loop body, from the model
Context(dbg, imports={0: lambda a: [a[0] * 3 + 1]}, trace=trace.append).invoke("run", [6])
pc = int(trace[10].split()[1], 16)
wpu.set_breakpoint(0, 1, pc)
a.start("run", 6); b.start("run", 6)
print("ctx 1:", a.wait(), " pc", hex(a.dev.reg("PC")), " (breakpoint at", hex(pc), ")")
print("ctx 2:", b.wait())
wpu.set_breakpoint(0, None)
a.dev.command(CMD_RESUME)
print("ctx 1 resumed:", a.wait())"""),
    ("md", """## Throughput

Eight copies of `fib_rec(27)` at once vs one alone. The cycles per instruction show what
the context switches cost: one cycle per quantum. Then the same call on the reference
model and on Wasmtime (a JIT compiler), both on the A53 at 1.2 GHz."""),
    ("code", """for p in fibs + [a, b]:
    p.close()
fibs = [Program(wpu, prog("fib.O2"), ctx=c) for c in range(8)]
alone = None
for n in (1, 8):
    r0 = [p.dev.retired for p in fibs[:n]]
    c0, t0 = wpu.cycles, time.monotonic()
    for p in fibs[:n]:
        p.start("fib_rec", 27)
    outs = [p.wait() for p in fibs[:n]]
    dt, cyc = time.monotonic() - t0, wpu.cycles - c0
    ret = sum(p.dev.retired - r for p, r in zip(fibs[:n], r0))
    alone = alone or cyc
    print(f"{n} at once: {ret:>9} instructions, {cyc:>9} cycles, {cyc/ret:.3f} cycles each, "
          f"{ret/cyc*100:.1f} M instructions/s at 100 MHz; results {[o.values[0] for o in outs][:2]}...")"""),
    ("code", """ctx = Context(convert(prog("fib.O2")))
t0 = time.monotonic(); r = ctx.invoke("fib_rec", [20]); dt = time.monotonic() - t0
print(f"model (Python): fib_rec(20) = {r}, {ctx.retired/dt/1e3:.0f} k instructions/s")
try:
    import wasmtime
    store = wasmtime.Store()
    inst = wasmtime.Instance(store, wasmtime.Module(store.engine, prog("fib.O2")), [])
    f = inst.exports(store)["fib_rec"]
    t0 = time.monotonic(); r = f(store, 27); dt = time.monotonic() - t0
    print(f"Wasmtime (JIT, A53): fib_rec(27) = {r} in {dt*1e3:.1f} ms "
          f"(the WPU: {alone / 100e3:.1f} ms per call at 100 MHz)")
except ImportError:
    print("wasmtime is not installed in this venv (pip install wasmtime) - skipped")"""),
    ("code", """for p in fibs:
    p.close()
print("all contexts free:", [STATE_NAMES[s] for s in wpu.states()])"""),
]


def main():
    cells = []
    for kind, src in CELLS:
        lines = src.splitlines(keepends=True)
        if kind == "md":
            cells.append({"cell_type": "markdown", "metadata": {}, "source": lines})
        else:
            cells.append({"cell_type": "code", "metadata": {}, "execution_count": None,
                          "outputs": [], "source": lines})
    nb = {"cells": cells, "nbformat": 4, "nbformat_minor": 5,
          "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python",
                                      "name": "python3"},
                       "language_info": {"name": "python"}}}
    out = Path(__file__).resolve().parents[1] / "notebooks" / "wpu_m4.ipynb"
    out.write_text(json.dumps(nb, indent=1) + "\n")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
