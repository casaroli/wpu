;; Tail calls on the core (D-068): return_call and return_call_indirect recursing far
;; deeper than the manager's call-depth limit (128), which only works if the frame is
;; reused. Prints the two results as decimal lines.
(module
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (type $t (func (param i64 i64) (result i64)))
  (memory (export "memory") 1)
  (table 2 funcref)
  (elem (i32.const 0) $even $odd)
  (func $count (param $n i64) (param $acc i64) (result i64)
    (if (result i64) (i64.eqz (local.get $n)) (then (local.get $acc))
      (else (return_call $count (i64.sub (local.get $n) (i64.const 1))
                                (i64.add (local.get $acc) (i64.const 3))))))
  (func $even (type $t)
    (if (result i64) (i64.eqz (local.get 0)) (then (i64.add (local.get 1) (i64.const 1000)))
      (else (return_call_indirect (type $t) (i64.sub (local.get 0) (i64.const 1))
                                  (i64.add (local.get 1) (i64.const 1)) (i32.const 1)))))
  (func $odd (type $t)
    (if (result i64) (i64.eqz (local.get 0)) (then (local.get 1))
      (else (return_call_indirect (type $t) (i64.sub (local.get 0) (i64.const 1))
                                  (local.get 1) (i32.const 0)))))
  ;; v as decimal + '\n' at 100.., then fd_write it
  (func $println (param $v i64) (local $p i32) (local $n i32)
    (local.set $p (i32.const 140))
    (i32.store8 (local.get $p) (i32.const 10))
    (loop $l
      (local.set $p (i32.sub (local.get $p) (i32.const 1)))
      (i32.store8 (local.get $p)
        (i32.add (i32.const 48) (i32.wrap_i64 (i64.rem_u (local.get $v) (i64.const 10)))))
      (local.set $v (i64.div_u (local.get $v) (i64.const 10)))
      (br_if $l (i64.ne (local.get $v) (i64.const 0))))
    (i32.store (i32.const 0) (local.get $p))
    (i32.store (i32.const 4) (i32.sub (i32.const 141) (local.get $p)))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8))))
  (func (export "_start")
    (call $println (call $count (i64.const 1000000) (i64.const 0)))     ;; 3000000
    (call $println (call $even (i64.const 300001) (i64.const 0)))))     ;; 150001
