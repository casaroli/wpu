#!/usr/bin/env python3
"""Benchmarks of calls between the programs of a composition (docs/r3.md §5): the
program calls its library N times with a list of SIZE bytes. Writes KIND-SIZE-N.wasm
(for Wasmtime) and .wpu (for wpu-run) into OUTDIR.

    .venv/bin/python tools/bench/compose_calls.py OUTDIR
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "tests" / "sw")]
import compose_cases as cc  # noqa: E402
from wpu import compose  # noqa: E402

WIT = {"b.wit": """package demo:b;
interface lib {
  nop: func(x: u32) -> u32;
  put: func(x: list<u8>) -> u32;
  echo: func(x: list<u8>) -> list<u8>;
}
world lib-w { export lib; }
world prog-w { import lib; export wasi:cli/run@0.2.0; }
""", "deps/cli.wit": cc.RUN_WIT}
LIB = """(module (memory (export "memory") 4)
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (i32.const 65536))
  (func (export "demo:b/lib#nop") (param i32) (result i32) (i32.add (local.get 0) (i32.const 1)))
  (func (export "demo:b/lib#put") (param i32 i32) (result i32) (i32.const 1))
  (func (export "demo:b/lib#echo") (param i32 i32) (result i32)
    (i32.store (i32.const 16) (local.get 0)) (i32.store (i32.const 20) (local.get 1)) (i32.const 16)))"""
CALLS = {"nop": "(drop (call $nop (local.get $i)))",
         "put": "(drop (call $put (i32.const 1024) (i32.const {size})))",
         "echo": "(call $echo (i32.const 1024) (i32.const {size}) (i32.const 16))"}
CASES = [("nop", 0, 1), ("nop", 0, 5000), ("put", 16, 5000), ("put", 256, 5000), ("put", 4096, 2000),
         ("put", 65536, 500), ("echo", 16, 2000), ("echo", 4096, 500), ("echo", 65536, 200)]


def prog(kind: str, size: int, n: int) -> str:
    return f"""(module (import "demo:b/lib" "nop" (func $nop (param i32) (result i32)))
  (import "demo:b/lib" "put" (func $put (param i32 i32) (result i32)))
  (import "demo:b/lib" "echo" (func $echo (param i32 i32 i32)))
  (memory (export "memory") 4)
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (i32.const 131072))
  (func (export "wasi:cli/run@0.2.0#run") (result i32) (local $i i32)
    (loop $l {CALLS[kind].format(size=size)}
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br_if $l (i32.lt_u (local.get $i) (i32.const {n}))))
    (i32.const 0)))"""


def main() -> int:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for kind, size, n in CASES:
        with tempfile.TemporaryDirectory() as d:
            b = cc._compose(Path(d), WIT, {"lib": LIB, "prog": prog(kind, size, n)})
        (out / f"{kind}-{size}-{n}.wasm").write_bytes(b)
        (out / f"{kind}-{size}-{n}.wpu").write_bytes(compose.file_bytes(b))
    return 0


if __name__ == "__main__":
    sys.exit(main())
