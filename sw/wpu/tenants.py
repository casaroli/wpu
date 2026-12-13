"""The M4 isolation scenario: eight tenants in eight hardware contexts at once.

Three well-behaved programs and five hostile ones, each in its own context. The
simulation test (tests/rtl/test_core.py), the board test (tools/board/wpu_board.py)
and the demo notebook all run this one scenario:

    outcomes = run(wpu, modules)          # all eight at once
    verify(wpu, modules, outcomes)        # each equals that module alone on the model

`modules` maps a tenant name to its Wasm bytes (or converted Image). Every hostile
tenant must be stopped by its own hardware check, and every tenant's outcome, commit
signature and linear memory must equal a run of that module alone on the reference
model: nothing a neighbour does can show up in a tenant's state.
"""

from __future__ import annotations

from dataclasses import dataclass

from .device import CMD_RESUME, CTRL_YIELD, S_READY, Mismatch, Outcome, Program, Wpu, \
    compare_memory, model_outcome
from .isa import Trap
from .model import Context


@dataclass(frozen=True)
class Tenant:
    name: str
    export: str
    args: tuple
    grant: tuple = ()             # imports this tenant may call (its capability bitmap)
    expect: str | None = None     # the trap that must stop it (None: must not trap)
    what: str = ""


TENANTS = [
    Tenant("fib", "fib_iter", (90,), what="iterative Fibonacci (C, -O2)"),
    Tenant("crc32", "crc32", (2000,), what="CRC-32 of 2000 bytes (C, -O2)"),
    Tenant("hello", "run", (3,), ("env.print",), what="prints through its granted import"),
    Tenant("evil_oob", "run", (60000,), expect="OOB_MEMORY",
           what="writes across its whole page and on, into a neighbour's"),
    Tenant("evil_spin", "run", (), what="spins forever: fuel runs out, it yields, is "
           "topped up twice and then stopped by the manager"),
    Tenant("evil_import", "run", (), ("env.print",), expect="IMPORT_DENIED",
           what="calls an import it was not granted"),
    Tenant("evil_indirect", "run", (), expect="INDIRECT_TYPE",
           what="call_indirect through an entry of the wrong type"),
    Tenant("evil_stack", "run", (0,), expect="CALL_DEPTH", what="unbounded recursion"),
]

SPIN_FUEL, SPIN_TOPUP, SPIN_TOPUPS = 5000, 3000, 2


def _setup(name: str, ctx) -> None:
    """Per-tenant preparation before the measured call (the same on model and device)."""
    if name != "crc32":
        return
    if isinstance(ctx, Program):
        ctx.invoke("init")
        ctx.invoke("fill", 7, 2000)
    else:
        ctx.invoke("init", [])
        ctx.invoke("fill", [7, 2000])


def load(wpu: Wpu, modules: dict, printed: list | None = None) -> dict[str, Program]:
    """One Program per tenant, tenant i in context i. `printed` collects (ctx, value)
    for every env.print call."""
    progs = {}
    for i, t in enumerate(TENANTS):
        def pr(a, i=i):
            if printed is not None:
                printed.append((i, a[1]))
            return []
        p = Program(wpu, modules[t.name], {k: pr for k in t.grant}, ctx=i, name=t.name)
        _setup(t.name, p)
        progs[t.name] = p
    return progs


def run(wpu: Wpu, progs: dict[str, Program], quantum: int = 256,
        on_start=None) -> dict[str, Outcome]:
    """Start every tenant, then serve each until it stops (host calls answered);
    the spinner is topped up SPIN_TOPUPS times and then stopped."""
    wpu.gset("QUANTUM", quantum)
    for t in TENANTS:
        fuel = SPIN_FUEL if t.name == "evil_spin" else None
        progs[t.name].start(t.export, *t.args, fuel=fuel, ctrl=CTRL_YIELD if fuel else 0)
    if on_start:
        on_start()
    out = {t.name: progs[t.name].wait() for t in TENANTS}
    spin = progs["evil_spin"]
    for _ in range(SPIN_TOPUPS):
        if out["evil_spin"].kind != "preempted":
            raise Mismatch(f"evil_spin: {out['evil_spin']}, want preempted")
        spin.dev.set64("FUEL", SPIN_TOPUP)
        spin.dev.command(CMD_RESUME)
        out["evil_spin"] = spin.wait()
    spin.dev.set("STATE", S_READY)                   # the manager gives up on it
    return out


def verify(modules: dict, progs: dict[str, Program], out: dict[str, Outcome]) -> list[str]:
    """Check each tenant against its module alone on the model; returns report lines,
    raises Mismatch on the first difference."""
    from .convert import convert
    rep = []
    spin = out["evil_spin"]
    want = SPIN_FUEL + SPIN_TOPUPS * SPIN_TOPUP
    if spin.kind != "preempted" or progs["evil_spin"].dev.retired != want:
        raise Mismatch(f"evil_spin: {spin}, retired {progs['evil_spin'].dev.retired}, "
                       f"want preempted after {want}")
    for t in TENANTS:
        o = out[t.name]
        if t.name != "evil_spin":
            img = modules[t.name]
            img = convert(bytes(img)) if isinstance(img, (bytes, bytearray)) else img
            by = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
            ctx = Context(img, imports={by[k]: (lambda a: []) for k in t.grant},
                          stack_slots=2048, call_depth=128, max_pages=1, sign=True)
            _setup(t.name, ctx)
            ctx.signature = 0
            mo = model_outcome(ctx, lambda c=ctx, t=t: c.invoke(t.export, list(t.args)))
            if str(mo) != str(o):
                raise Mismatch(f"{t.name}: device {o}, model alone {mo}")
            if t.expect and not (o.kind == "trap" and Trap(o.trap).name == t.expect):
                raise Mismatch(f"{t.name}: {o}, want trap {t.expect}")
            if t.expect is None and o.kind != "ok":
                raise Mismatch(f"{t.name}: {o}, want ok")
            dev = progs[t.name].dev
            if dev.reg64("SIG") != ctx.signature:
                raise Mismatch(f"{t.name}: commit signature differs from the model's")
            if ctx.mem:
                compare_memory(dev, ctx, t.name)
        rep.append(f"{t.name:<14} {o!s:<44} {t.what}")
    return rep
