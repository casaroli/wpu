"""Run official WebAssembly spec tests (wast2json output) on converter + reference model.

Each command is classified as pass, fail or skip. Skips are features outside
profile v0 (floats, SIMD, references, multi-module linking, text-format errors).
A fail is always a real disagreement with the spec.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from wpu.convert import ConvertError, InvalidModule, Unsupported, convert
from wpu.image import FLOAT_MODULE, Image
from wpu.isa import Trap
from wpu.model import Context, TrapError

from .wasmscan import ModuleScan

TRAP_TEXT = {
    "unreachable": {"UNREACHABLE"},
    "integer divide by zero": {"DIV_ZERO"},
    "integer overflow": {"INT_OVERFLOW"},
    "out of bounds memory access": {"OOB_MEMORY"},
    "undefined element": {"INDIRECT_OOB"},
    "out of bounds table access": {"INDIRECT_OOB"},
    "uninitialized element": {"INDIRECT_NULL"},
    "indirect call type mismatch": {"INDIRECT_TYPE"},
    "call stack exhausted": {"STACK_OVERFLOW", "CALL_DEPTH"},
    "invalid conversion to integer": {"BAD_CONVERSION"},
    "unaligned atomic": {"UNALIGNED_ATOMIC"},
}
INT_TYPES = {"i32", "i64", "f32", "f64", "funcref"}   # the value types of profile v1
NULL_REF = 0xFFFF_FFFF_FFFF            # image.NULL_REF: a null funcref


def _bits(v: dict) -> int:
    """A spec value as its unsigned bit pattern (wasm-tools writes signed decimals,
    wast2json unsigned ones). A funcref argument can only be null."""
    if v["type"] == "funcref":
        return NULL_REF
    return int(v["value"]) & ((1 << 32) - 1 if v["type"] in ("i32", "f32") else (1 << 64) - 1)


def _matches(got: int, e: dict) -> bool:
    """`got` against an expected value; NaN patterns accept any NaN of the type
    (canonical NaNs are a subset; the manager's float import makes canonical ones).
    A funcref result is null, or with no value any non-null reference."""
    if e["type"] == "funcref":
        return (got == NULL_REF) == (e.get("value") == "null")
    if str(e.get("value", "")).startswith("nan:"):
        if e["type"] == "f32":
            return (got >> 23 & 0xFF) == 0xFF and got & 0x7F_FFFF != 0
        return (got >> 52 & 0x7FF) == 0x7FF and got & 0xF_FFFF_FFFF_FFFF != 0
    return got == _bits(e)


@dataclass
class Result:
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    failures: list[str] = field(default_factory=list)
    skip_reasons: dict[str, int] = field(default_factory=dict)

    def skip(self, why: str):
        self.skipped += 1
        self.skip_reasons[why] = self.skip_reasons.get(why, 0) + 1

    def fail(self, line: int, msg: str):
        self.failed += 1
        self.failures.append(f"line {line}: {msg}")


def _spectest_hosts(img: Image) -> dict[int, object] | None:
    """spectest.print* are the only imports the suite uses that we can satisfy."""
    if img.memory_import is not None:
        return None                     # spectest.memory: no linking to host memory
    hosts = {}
    for im in img.imports:
        if im.module == FLOAT_MODULE:
            continue                    # the model binds the float import itself
        if im.module == "spectest" and im.name.startswith("print"):
            hosts[im.wasm_index] = lambda args: []
        else:
            return None
    return hosts


def _trap_matches(text: str, code: Trap) -> bool:
    for prefix, codes in TRAP_TEXT.items():
        if text.startswith(prefix):
            return code.name in codes
    return False


def run_file(json_path: Path, floats: str = "unit") -> Result:
    res = Result()
    spec = json.loads(json_path.read_text())
    base = json_path.parent
    current: Context | str | None = None        # Context, or a skip reason
    named: dict[str, Context | str] = {}

    def poison():
        """A skipped module may have linked to (and changed) registered instances."""
        nonlocal current
        for k, v in named.items():
            if isinstance(v, Context):
                named[k] = "state shared with a skipped linked module"
        if isinstance(current, Context) and current in registered:
            current = "state shared with a skipped linked module"

    registered: list[Context] = []

    def instance(cmd) -> Context | str | None:
        name = cmd.get("action", {}).get("module")
        return named.get(name) if name else current

    for cmd in spec["commands"]:
        t, line = cmd["type"], cmd["line"]
        if t == "module":
            if cmd.get("module_type", "binary") != "binary":
                current = "text module"
            else:
                current = _instantiate(base / cmd["filename"], res, line, floats)
            if not isinstance(current, Context):
                poison()      # it may have linked to a registered instance
            if "name" in cmd:
                named[cmd["name"]] = current
            continue
        if t == "module_definition":
            continue                    # defines a module without instantiating it
        if t == "module_instance":
            current = "module instances (instantiating a definition)"
            if cmd.get("instance"):
                named[cmd["instance"]] = current
            poison()
            continue
        if t == "register":
            inst = named.get(cmd.get("name")) if cmd.get("name") else current
            if isinstance(inst, Context):
                registered.append(inst)
            continue
        if t in ("assert_invalid", "assert_malformed"):
            if cmd.get("module_type") != "binary":
                res.skip("text-format assertion")
                continue
            try:
                convert((base / cmd["filename"]).read_bytes())
            except Unsupported:
                res.skip("invalid module rejected as unsupported")
            except ConvertError:
                res.passed += 1
            else:
                res.fail(line, f"{t} ({cmd.get('text')}): converter accepted the module")
            continue
        if t == "assert_unlinkable":
            res.skip("linking")
            poison()
            continue
        if t == "assert_uninstantiable":
            try:
                img = convert((base / cmd["filename"]).read_bytes())
            except Unsupported:
                res.skip("unsupported feature")
                poison()
                continue
            except ConvertError:
                res.passed += 1          # rejected up front (e.g. element segment out of range)
                continue
            hosts = _spectest_hosts(img)
            if hosts is None:
                res.skip("imports")
                poison()
                continue
            try:
                Context(img, imports=hosts)
            except TrapError:
                res.passed += 1
            else:
                res.fail(line, "assert_uninstantiable: instantiation succeeded")
            continue
        if t not in ("assert_return", "assert_trap", "assert_exhaustion", "action"):
            res.skip(t)
            continue

        ctx = instance(cmd)
        if not isinstance(ctx, Context):
            res.skip(ctx if isinstance(ctx, str) else "no module")
            continue
        act = cmd["action"]
        args = act.get("args", [])
        expected = cmd.get("expected", [])
        if any(a["type"] not in INT_TYPES or (a["type"] == "funcref" and a.get("value") != "null")
           for a in args) or \
           any(e["type"] not in INT_TYPES for e in expected):
            res.skip("non-integer values")
            continue
        if act["type"] == "invoke":
            try:
                ex = ctx.image.export(act["field"])
            except KeyError:
                res.fail(line, f"export {act['field']!r} not found")
                continue
        try:
            if act["type"] == "get":
                e = ctx.image.export(act["field"])
                got = [ctx.globals[e.index]]
            else:
                got = ctx.invoke(act["field"], [_bits(a) for a in args])
        except TrapError as te:
            if te.pc in ctx.image.stub_pcs:
                # Reached a function with unsupported features: no verdict possible.
                res.skip("reached a function with unsupported features")
                if ctx.scan is None or ctx.scan.may_write_state(ex.index):
                    stale = "state depends on a skipped call"
                    for k, v in named.items():
                        if v is ctx:
                            named[k] = stale
                    if current is ctx:
                        current = stale
                continue
            if t == "assert_trap" and _trap_matches(cmd["text"], te.code):
                res.passed += 1
            elif t == "assert_exhaustion" and te.code in (Trap.STACK_OVERFLOW, Trap.CALL_DEPTH):
                res.passed += 1
            else:
                res.fail(line, f"{act['field']}: unexpected trap {te.code.name} "
                         f"(expected {cmd.get('text') or expected})")
            continue
        except KeyError:
            res.fail(line, f"export {act['field']!r} not found")
            continue
        if t == "assert_return":
            want = [e.get("value") if str(e.get("value", "")).startswith("nan:") else _bits(e)
                    for e in expected]
            if len(got) == len(expected) and all(_matches(g, e) for g, e in zip(got, expected)):
                res.passed += 1
            else:
                res.fail(line, f"{act['field']}{tuple(a['value'] for a in args)}: got {got}, want {want}")
        elif t == "action":
            res.passed += 1
        else:
            res.fail(line, f"{act['field']}: expected trap {cmd.get('text')}, got {got}")
    return res


def _instantiate(path: Path, res: Result, line: int, floats: str) -> Context | str:
    try:
        img = convert(path.read_bytes(), permissive=True, floats=floats)
    except Unsupported as e:
        return f"unsupported: {str(e).split(' is not')[0].split(': ')[-1]}"
    except InvalidModule as e:
        res.fail(line, f"valid module rejected: {e}")
        return "rejected"
    except ConvertError as e:
        return f"convert: {e}"
    hosts = _spectest_hosts(img)
    if hosts is None:
        return "imports from other modules"
    try:
        ctx = Context(img, imports=hosts)
    except TrapError as e:
        if e.pc in img.stub_pcs:
            return "start function uses unsupported features"
        res.fail(line, f"instantiation trapped: {e}")
        return "instantiation trap"
    except ValueError as e:
        return f"manager limit: {e}"
    try:
        ctx.scan = ModuleScan(path.read_bytes()) if img.stub_pcs else None
    except ConvertError:
        ctx.scan = None
    return ctx

