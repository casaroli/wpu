"""A module with more imports than the core has capability bits: import i gives
i + its argument (and the last one takes 16 arguments, as many as the ABI passes)."""

N = 80


def wat(calls=range(N), table: bool = True) -> str:
    imports = "".join(f'(import "h" "f{i}" (func $f{i} (param {"i64" if i % 2 else "i32"}) (result i64)))'
                      for i in range(N - 1))
    many = " ".join(["i64"] * 16)
    body = "".join(
        f"(local.set $s (i64.add (i64.mul (local.get $s) (i64.const 31)) (call $f{i} "
        f"({'i64.const 0x1_0000_0000' if i % 2 else 'i32.const 7'}))))" for i in calls if i < N - 1)
    last = "(call $f%d %s)" % (N - 1, " ".join(f"(i64.const {(k + 1) << 33})" for k in range(16)))
    return f"""(module {imports} (import "h" "f{N - 1}" (func $f{N - 1} (param {many}) (result i64)))
  (memory 1) (data $d "wpu") (table 3 funcref) (elem (i32.const 0) $f2 $f61 $f70)
  (type $t (func (param i32) (result i64))) (type $u (func (param i64) (result i64)))
  (func $tail (param i32) (result i64) (return_call $f62 (local.get 0)))
  (func (export "run") (result i64) (local $s i64)
    {body}
    (memory.init $d (i32.const 0) (i32.const 0) (i32.const 3))
    (local.set $s (i64.add (local.get $s) (i64.load (i32.const 0))))
    (local.set $s (i64.add (local.get $s) (call_indirect (type $t) (i32.const 5) (i32.const 2))))
    (local.set $s (i64.add (local.get $s) (call_indirect (type $u) (i64.const 5) (i32.const 1))))
    (local.set $s (i64.add (local.get $s) (call $tail (i32.const 9))))
    (i64.add (local.get $s) {last}))
  (func (export "one") (param i64) (result i64) (call $f63 (local.get 0))))"""


def host(i: int):
    return lambda a: [i + sum(a) & 0xFFFF_FFFF_FFFF_FFFF]
