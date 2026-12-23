"""WASI 0.2 programs with a `cabi_realloc` that the standard ones do not have (R3,
D-095): images made here from WAT, for the model (test_wasi2.py), the native manager on
the simulated core (tests/rtl/test_mgr.py) and the board (tools/board/daemon_check.py).

`grow` puts every block in a page of its own that it grows for it, so the memory a host
call sees grows while the call is served; with 40 arguments the blocks take several
rounds of the mailbox. The others must end in the trap UNREACHABLE (`err`: exit 1)."""

from __future__ import annotations

from pathlib import Path

ARGS = [f"arg{i}" + "x" * i for i in range(40)]

WAT = """
(module
  (import "wasi:cli/environment@0.2.0" "get-arguments" (func $args (param i32)))
  (import "wasi:cli/stdout@0.2.0" "get-stdout" (func $stdout (result i32)))
  (import "wasi:io/streams@0.2.0" "[method]output-stream.blocking-write-and-flush"
    (func $write (param i32 i32 i32 i32)))
  (import "wasi:clocks/monotonic-clock@0.2.0" "now" (func $now (result i64)))
  (memory (export "memory") 1)
  (data (i32.const 32) "\\0a")
  (global $calls (mut i32) (i32.const 0))
  (func (export "cabi_realloc") (param $old i32) (param $n i32) (param $align i32) (param $size i32) (result i32)
    (local $page i32)
    (global.set $calls (i32.add (global.get $calls) (i32.const 1)))
    %s)
  (func (export "run") (result i32)
    (local $p i32) (local $n i32) (local $out i32) (local $keep i32)
    (local.set $keep (i32.const 77))
    (local.set $out (call $stdout))
    ;; the operands under the call stay as they are while cabi_realloc runs above them
    (i32.const 1234)
    (local.get $keep)
    (call $args (i32.const 0))
    (if (i32.ne (i32.add) (i32.const 1311)) (then (return (i32.const 1))))
    (local.set $p (i32.load (i32.const 0)))
    (local.set $n (i32.load (i32.const 4)))
    ;; one call for the list and one for each string
    (if (i32.ne (global.get $calls) (i32.add (local.get $n) (i32.const 1))) (then (return (i32.const 1))))
    (block $done (loop $next
      (br_if $done (i32.eqz (local.get $n)))
      (call $write (local.get $out) (i32.load (local.get $p)) (i32.load offset=4 (local.get $p)) (i32.const 16))
      (call $write (local.get $out) (i32.const 32) (i32.const 1) (i32.const 16))
      (local.set $p (i32.add (local.get $p) (i32.const 8)))
      (local.set $n (i32.sub (local.get $n) (i32.const 1)))
      (br $next)))
    (i32.const %d)))
"""

GROW = """(local.set $page (memory.grow (i32.const 1)))
    (if (i32.eq (local.get $page) (i32.const -1)) (then unreachable))
    (i32.shl (local.get $page) (i32.const 16))"""

# name -> (cabi_realloc's body, what run returns, the exit status or trap)
CASES: dict[str, tuple[str, int, int | str]] = {
    "p2grow": (GROW, 0, 0),
    "p2err": (GROW, 1, 1),
    "p2import": (f"(drop (call $now)) {GROW}", 0, "UNREACHABLE"),
    "p2trap": ("unreachable", 0, "UNREACHABLE"),
    "p2misaligned": ("(i32.const 4097)", 0, "UNREACHABLE"),
    "p2beyond": ("(i32.const 65528)", 0, "UNREACHABLE"),
}


def expected(name: str, args: list[str]) -> bytes:
    """What it prints, argv[0] in `args`."""
    return b"" if CASES[name][2] == "UNREACHABLE" else "".join(a + "\n" for a in args).encode()


def image(name: str) -> bytes:
    import wasmtime
    from wpu.convert import convert
    from wpu.image import Component
    body, ret, _ = CASES[name]
    img = convert(wasmtime.wat2wasm(WAT % (body, ret)))
    img.component = Component("run", "cabi_realloc")
    return img.to_bytes()


def write(d: Path) -> dict[str, Path]:
    d.mkdir(parents=True, exist_ok=True)
    out = {n: d / f"{n}.wpu" for n in CASES}
    for n, p in out.items():
        p.write_bytes(image(n))
        p.chmod(0o755)
    return out
