"""Control flow, calls, tables and host calls against Wasmtime."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import wasmtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.diff import compare  # noqa: E402

from wpu import isa  # noqa: E402
from wpu.convert import Unsupported, convert  # noqa: E402


def w(src: str) -> bytes:
    return wasmtime.wat2wasm(src)


def test_branches_that_drop_values():
    """br/br_if out of blocks while extra values sit on the stack: needs keep/drop."""
    wasm = w('''(module
      (func (export "f") (param i32) (result i32)
        i32.const 100
        block (result i32)
          i32.const 1 i32.const 2 i32.const 3      ;; junk under the result
          local.get 0
          local.get 0 br_if 0                      ;; taken: keep 1, drop 3
          drop drop drop drop
          i32.const 7
        end
        i32.add)
      (func (export "g") (param i32) (result i64)
        block (result i64)
          block
            i64.const 5 i64.const 6 i64.const 7
            local.get 0 br_if 1                    ;; keep 1 (7), drop 2
            drop drop drop
          end
          i64.const -1
        end))''')
    compare(wasm, [("f", [0]), ("f", [5]), ("f", [0xFFFF_FFFF]), ("g", [0]), ("g", [1])])
    img = convert(wasm)
    text = isa.disasm(img.code)
    assert "keep=1 drop=3" in text and "keep=1 drop=2" in text, text


def test_br_table():
    wasm = w('''(module
      (func (export "f") (param i32) (result i32)
        block (result i32)
          block (result i32)
            block (result i32)
              block (result i32)
                i32.const 999 i32.const 10    ;; 999 is junk under the value
                local.get 0
                br_table 0 1 2 3 1
              end
              i32.const 20 i32.add return
            end
            i32.const 30 i32.add return
          end
          i32.const 40 i32.add
        end
        i32.const 1000 i32.add)
      (func (export "loop") (param i32) (result i32) (local i32)
        block
          loop
            local.get 1 i32.const 1 i32.add local.set 1
            local.get 0 i32.const 1 i32.sub local.tee 0
            br_table 0 0 0 1                  ;; 1, 2 or 3: loop again; else leave
          end
        end
        local.get 1))''')
    compare(wasm, [("f", [i]) for i in (0, 1, 2, 3, 4, 5, 100, 0xFFFF_FFFF)]
            + [("loop", [i]) for i in (1, 2, 3, 4, 5, 9)])


def test_if_else_and_nesting():
    wasm = w('''(module
      (func (export "abs") (param i32) (result i32)
        local.get 0 i32.const 0 i32.lt_s
        if (result i32) i32.const 0 local.get 0 i32.sub else local.get 0 end)
      (func (export "classify") (param i32) (result i32) (local i32)
        local.get 0
        if
          local.get 0 i32.const 10 i32.gt_u
          if i32.const 2 local.set 1 else i32.const 1 local.set 1 end
        end
        local.get 1)
      (func (export "early") (param i32) (result i32)
        local.get 0 if i32.const 11 return end
        i32.const 22))''')
    compare(wasm, [("abs", [v]) for v in (0, 5, 0xFFFF_FFFB, 0x8000_0000)]
            + [("classify", [v]) for v in (0, 1, 10, 11, 0xFFFF_FFFF)]
            + [("early", [v]) for v in (0, 1)])


def test_dead_code_is_dropped():
    wasm = w('''(module
      (func (export "f") (param i32) (result i32)
        block (result i32)
          local.get 0
          br 0
          i32.const 1 i32.const 2 i32.add drop     ;; dead
          unreachable
        end
        return
        unreachable                                  ;; dead
        i32.const 5)
      (func (export "g") (result i32)
        unreachable
        block (result i32) i32.const 3 end           ;; dead block
        i32.add))''')
    compare(wasm, [("f", [42]), ("g", [])])
    img = convert(wasm)
    names = [l.split()[1] for l in isa.disasm(img.code).splitlines()]
    assert "I32_ADD" not in names, names


def test_branches_to_function_label():
    wasm = w('''(module
      (func (export "f") (param i32) (result i32)
        i32.const 7
        local.get 0
        br_if 0                 ;; conditional return
        drop
        i32.const 9)
      (func (export "g") (param i32) (result i32)
        block (result i32)
          i32.const 1 local.get 0 br_table 1 1 0
        end
        i32.const 2 i32.add)
      (func (export "h") (param i64) (result i64)
        local.get 0
        br 0))                  ;; found by fuzzing: br to the function label = return 1''')
    compare(wasm, [("f", [0]), ("f", [1]), ("g", [0]), ("g", [1]), ("g", [2]), ("g", [3]),
                   ("h", [0x1234_5678_9ABC])])


def test_calls_and_recursion():
    wasm = w('''(module
      (func $fib (export "fib") (param i32) (result i32)
        local.get 0 i32.const 2 i32.lt_u
        if (result i32) local.get 0
        else
          local.get 0 i32.const 1 i32.sub call $fib
          local.get 0 i32.const 2 i32.sub call $fib
          i32.add
        end)
      (func $sum3 (param i64 i32 i64) (result i64)
        local.get 0 local.get 1 i64.extend_i32_s i64.add local.get 2 i64.add)
      (func (export "callmix") (param i32) (result i64)
        i64.const 10 local.get 0 i64.const 1000 call $sum3)
      (func $down (export "down") (param i32) (result i32)
        local.get 0 i32.eqz if (result i32) i32.const 0
        else local.get 0 i32.const 1 i32.sub call $down i32.const 1 i32.add end))''')
    compare(wasm, [("fib", [n]) for n in range(15)]
            + [("callmix", [v]) for v in (0, 5, 0xFFFF_FFFF)]
            + [("down", [500])])


def test_deep_recursion_hits_a_resource_limit():
    """Both engines must stop unbounded recursion with a stack trap."""
    wasm = w('(module (func $r (export "r") (param i32) (result i32)'
             ' local.get 0 i32.const 1 i32.add call $r))')
    ref, got = compare(wasm, [("r", [0])])
    assert ref.outcomes[0].trap == "STACK" and got.outcomes[0].trap == "STACK"


def test_call_indirect():
    wasm = w('''(module
      (type $ii (func (param i32) (result i32)))
      (type $v (func))
      (type $ii2 (func (param i32) (result i32)))   ;; same signature as $ii
      (table 6 funcref)
      (elem (i32.const 1) $inc $dbl $nothing $inc)
      (func $inc (type $ii) local.get 0 i32.const 1 i32.add)
      (func $dbl (type $ii2) local.get 0 i32.const 2 i32.mul)
      (func $nothing (type $v))
      (func (export "call") (param i32 i32) (result i32)
        local.get 1 local.get 0 call_indirect (type $ii)))''')
    # 0: null, 1: inc, 2: dbl (same type via a different index), 3: wrong type,
    # 4: inc, 5: null, 6+: out of bounds
    compare(wasm, [("call", [i, 20]) for i in (0, 1, 2, 3, 4, 5, 6, 0xFFFF_FFFF)])


def test_host_calls():
    log = []

    def add(args):
        log.append(tuple(args))
        return [(args[0] + args[1]) & 0xFFFF_FFFF]

    def big(args):
        return [args[0] * 3 & (1 << 64) - 1]

    hosts = {("env", "add"): add, ("env", "big"): big, ("env", "tick"): lambda a: []}
    wasm = w('''(module
      (import "env" "add" (func $add (param i32 i32) (result i32)))
      (import "env" "big" (func $big (param i64) (result i64)))
      (import "env" "tick" (func $tick))
      (table 2 funcref) (elem (i32.const 0) $add $big)
      (func (export "f") (param i32) (result i32)
        call $tick
        local.get 0 i32.const 1000 call $add)
      (func (export "g") (param i64) (result i64) local.get 0 call $big)
      (func (export "h") (param i32 i32) (result i32)
        local.get 0 local.get 1 i32.const 0 call_indirect (param i32 i32) (result i32))
      (export "tick" (func $tick)))''')
    compare(wasm, [("f", [5]), ("g", [1 << 62]), ("h", [7, 8]), ("tick", [])], hosts=hosts)


def test_import_denied_by_capability():
    """A HOSTCALL to an import the manager did not grant traps before reaching the host."""
    from wpu.model import Context, TrapError
    wasm = w('''(module (import "env" "secret" (func $s (result i32)))
      (func (export "f") (result i32) call $s))''')
    called = []
    ctx = Context(convert(wasm), imports={0: lambda a: called.append(1) or [1]}, import_cap=0)
    with pytest.raises(TrapError) as e:
        ctx.invoke("f", [])
    assert e.value.code == isa.Trap.IMPORT_DENIED and not called


def test_unreachable_and_start():
    hosts = {("env", "mark"): lambda a: []}
    wasm = w('''(module (import "env" "mark" (func $m))
      (global $g (export "g") (mut i32) (i32.const 0))
      (func $init call $m i32.const 42 global.set $g)
      (start $init)
      (func (export "boom") unreachable))''')
    compare(wasm, [("boom", [])], hosts=hosts)


@pytest.mark.parametrize("src,msg", [
    ('(module (func (param v128)))', "v128"),
    ('(module (func (result i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)'
     ' unreachable))', "more than 15 results"),
    ('(module (table 1 funcref) (table 1 funcref))', "more than one table"),
    ('(module (table 1 externref))', "externref tables"),
    ('(module (func (result i32) ref.null extern ref.is_null))', "externref"),
    ('(module (import "a" "b" (table 1 funcref)))', "table imports"),
])
def test_unsupported_features_are_rejected_clearly(src, msg):
    with pytest.raises(Unsupported, match=msg):
        convert(w(src))


def test_memory_init_of_an_active_segment():
    """An active segment is dropped once applied (Wasm): memory.init of it copies
    nothing, and traps for any byte (D-068)."""
    from wpu.model import Context, TrapError
    img = convert(w('(module (memory 1) (data (i32.const 4) "xyz")'
                    ' (func (export "f") (param i32) i32.const 0 i32.const 0 local.get 0'
                    ' memory.init 0))'))
    ctx = Context(img)
    ctx.invoke("f", [0])
    assert bytes(ctx.mem[4:7]) == b"xyz"
    with pytest.raises(TrapError):
        ctx.invoke("f", [1])


def test_more_imports():
    """More imports than the core has capability bits: those from the 62nd on share
    one, and the manager checks which (D-099). Wasmtime agrees with the sums."""
    import more_imports as mi
    from wpu.model import Context, TrapError
    wasm = wasmtime.wat2wasm(mi.wat())
    ctx = Context(convert(wasm), imports={i: mi.host(i) for i in range(mi.N)})
    got = ctx.invoke("run", [])
    store = wasmtime.Store()
    mod = wasmtime.Module(store.engine, wasm)
    fs = [wasmtime.Func(store, im.type, lambda *a, i=i: wrap(mi.host(i)(a)[0])) for i, im in enumerate(mod.imports)]
    inst = wasmtime.Instance(store, mod, fs)
    assert got[0] == inst.exports(store)["run"](store) & 0xFFFF_FFFF_FFFF_FFFF
    # one not granted: denied, whether the others beyond the bits are or not
    for granted in (set(range(mi.N)) - {63}, set(range(61))):
        ctx = Context(convert(wasm), imports={i: mi.host(i) for i in granted})
        with pytest.raises(TrapError) as e:
            ctx.invoke("one", [1])
        assert e.value.code.name == "IMPORT_DENIED"


def wrap(x: int) -> int:
    return x - (1 << 64) if x >> 63 else x
