"""Differential testing: Wasmtime (golden reference) vs WPU converter + reference model.

Both sides instantiate the same .wasm, run the same sequence of calls on one
instance, and must agree on every outcome (results, or the kind of trap), and on
the final linear memory and globals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import wasmtime

from wpu.convert import ConvertError, convert
from wpu.image import I32
from wpu.isa import Trap
from wpu.model import DEFAULT_MAX_PAGES, Context, TrapError

M32, M64 = (1 << 32) - 1, (1 << 64) - 1

# Wasmtime trap code -> the WPU trap that must match it.
WT_TRAPS = {
    wasmtime.TrapCode.UNREACHABLE: "UNREACHABLE",
    wasmtime.TrapCode.INTEGER_DIVISION_BY_ZERO: "DIV_ZERO",
    wasmtime.TrapCode.INTEGER_OVERFLOW: "INT_OVERFLOW",
    wasmtime.TrapCode.MEMORY_OUT_OF_BOUNDS: "OOB_MEMORY",
    wasmtime.TrapCode.TABLE_OUT_OF_BOUNDS: "INDIRECT_OOB",
    wasmtime.TrapCode.INDIRECT_CALL_TO_NULL: "INDIRECT_NULL",
    wasmtime.TrapCode.BAD_SIGNATURE: "INDIRECT_TYPE",
    wasmtime.TrapCode.STACK_OVERFLOW: "STACK",
    wasmtime.TrapCode.OUT_OF_FUEL: "FUEL",
}
# Resource limits differ between engines (stack size, call depth): not a mismatch.
RESOURCE = {"STACK"}
WPU_TRAPS = {t.name: t.name for t in Trap}
WPU_TRAPS.update({"STACK_OVERFLOW": "STACK", "CALL_DEPTH": "STACK"})


@dataclass
class Outcome:
    kind: str                       # "ok", "trap", "instantiate-trap"
    values: tuple = ()
    trap: str = ""

    def __str__(self):
        return f"ok {list(map(hex, self.values))}" if self.kind == "ok" else f"{self.kind} {self.trap}"


@dataclass
class Run:
    outcomes: list[Outcome] = field(default_factory=list)
    memory: bytes | None = None
    globals: list[int] = field(default_factory=list)


HostImpl = Callable[[list[int]], list[int]]


def _signed(v: int, t: str) -> int:
    bits = 32 if t == "i32" else 64
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


def run_wasmtime(wasm: bytes, calls: list[tuple[str, list[int]]],
                 hosts: dict[tuple[str, str], HostImpl] | None = None,
                 max_pages: int = DEFAULT_MAX_PAGES, fuel: int | None = None) -> Run:
    cfg = wasmtime.Config()
    if fuel is not None:
        cfg.consume_fuel = True
    engine = wasmtime.Engine(cfg)
    store = wasmtime.Store(engine)
    store.set_limits(memory_size=max_pages * 65536)
    module = wasmtime.Module(engine, wasm)
    run = Run()
    imports = []
    for imp in module.imports:
        ft = imp.type
        impl = (hosts or {})[(imp.module, imp.name)]
        ptypes = [str(p) for p in ft.params]
        rtypes = [str(r) for r in ft.results]

        def make(impl=impl, ptypes=ptypes, rtypes=rtypes):
            def f(*args):
                res = impl([a & (M32 if t == "i32" else M64) for a, t in zip(args, ptypes)])
                res = [_signed(v, t) for v, t in zip(res, rtypes)]
                return None if not res else res[0]
            return f
        imports.append(wasmtime.Func(store, ft, make()))
    try:
        inst = wasmtime.Instance(store, module, imports)
    except wasmtime.Trap as t:
        run.outcomes.append(Outcome("instantiate-trap", trap=WT_TRAPS.get(t.trap_code, str(t))))
        return run
    exports = inst.exports(store)
    for name, args in calls:
        f = exports[name]
        ft = f.type(store)
        ptypes = [str(p) for p in ft.params]
        rtypes = [str(r) for r in ft.results]
        if fuel is not None:
            store.set_fuel(fuel)
        try:
            r = f(store, *[_signed(a, t) for a, t in zip(args, ptypes)])
            vals = () if r is None else (r,) if not isinstance(r, list) else tuple(r)
            run.outcomes.append(Outcome("ok", tuple(
                v & (M32 if t == "i32" else M64) for v, t in zip(vals, rtypes))))
        except wasmtime.Trap as t:
            run.outcomes.append(Outcome("trap", trap=WT_TRAPS.get(t.trap_code, f"?{t.trap_code}")))
    for et in module.exports:
        ext = exports[et.name]
        if isinstance(ext, wasmtime.Memory):
            run.memory = bytes(ext.read(store, 0, ext.data_len(store)))
        elif isinstance(ext, wasmtime.Global):
            mask = M32 if str(ext.type(store).content) == "i32" else M64
            run.globals.append(ext.value(store) & mask)
    return run


def run_wpu(wasm: bytes, calls: list[tuple[str, list[int]]],
            hosts: dict[tuple[str, str], HostImpl] | None = None,
            max_pages: int = DEFAULT_MAX_PAGES, fuel: int | None = None,
            trace: Callable[[str], None] | None = None) -> Run:
    img = convert(wasm)
    # Round-trip through the binary image format, as the hardware loader will.
    from wpu.image import Image
    img = Image.from_bytes(img.to_bytes())
    imports = {}
    for im in img.imports:
        if hosts and (im.module, im.name) in hosts:
            imports[im.wasm_index] = hosts[(im.module, im.name)]
    run = Run()
    try:
        ctx = Context(img, imports=imports, max_pages=max_pages, trace=trace)
    except TrapError as t:
        run.outcomes.append(Outcome("instantiate-trap", trap=WPU_TRAPS[t.code.name]))
        return run
    for name, args in calls:
        ctx.fuel = fuel
        try:
            run.outcomes.append(Outcome("ok", tuple(ctx.invoke(name, args))))
        except TrapError as t:
            run.outcomes.append(Outcome("trap", trap=WPU_TRAPS[t.code.name]))
    exported_mem = any(e.kind == 2 for e in img.exports)
    if exported_mem:
        run.memory = bytes(ctx.mem)
    for e in img.exports:
        if e.kind == 3:
            g = img.globals[e.index]
            run.globals.append(ctx.globals[e.index] & (M32 if g.valtype == I32 else M64))
    return run


def compare(wasm: bytes, calls: list[tuple[str, list[int]]], **kw) -> tuple[Run, Run]:
    """Run both engines; assert they agree. Returns (wasmtime_run, wpu_run)."""
    trace = kw.pop("trace", None)
    ref = run_wasmtime(wasm, calls, **kw)
    got = run_wpu(wasm, calls, trace=trace, **kw)
    stop = len(ref.outcomes)
    for i, (r, g) in enumerate(zip(ref.outcomes, got.outcomes)):
        if r.kind == "trap" and r.trap in RESOURCE or g.kind == "trap" and g.trap in RESOURCE:
            stop = i            # engines differ legitimately; state after this may differ
            break
        call = calls[i] if i < len(calls) and r.kind != "instantiate-trap" else ("<instantiate>", [])
        assert str(r) == str(g), f"call {i} {call[0]}{tuple(call[1])}: wasmtime {r}, wpu {g}"
    assert len(ref.outcomes) == len(got.outcomes) or stop < len(ref.outcomes), \
        f"outcome count differs: {len(ref.outcomes)} vs {len(got.outcomes)}"
    if stop == len(ref.outcomes):
        if ref.memory is not None and got.memory is not None:
            assert ref.memory == got.memory, "final linear memory differs"
        assert ref.globals == got.globals, f"exported globals differ: {ref.globals} vs {got.globals}"
    return ref, got


__all__ = ["compare", "run_wasmtime", "run_wpu", "Outcome", "ConvertError"]
