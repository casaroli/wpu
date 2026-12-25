;; Traps unless the n bytes at p are UTF-8: what wpu.compose adds to a program that takes
;; a string from another through the core (compose.UTF8 is this function's body;
;; tests/sw/test_compose.py checks that it is). Eight ASCII bytes at a time.
(module (memory (export "memory") 1)
  (func (export "check") (param $p i32) (param $e i32) (local $c i32) (local $k i32)
    (local.set $e (i32.add (local.get $p) (local.get $e)))
    (loop $next
      (block $slow
        (loop $ascii
          (br_if $slow (i32.lt_u (i32.sub (local.get $e) (local.get $p)) (i32.const 8)))
          (br_if $slow (i64.ne (i64.and (i64.load align=1 (local.get $p)) (i64.const 0x8080808080808080))
                               (i64.const 0)))
          (local.set $p (i32.add (local.get $p) (i32.const 8)))
          (br $ascii)))
      (if (i32.eq (local.get $p) (local.get $e)) (then (return)))
      (local.set $c (i32.load8_u (local.get $p)))
      (local.set $p (i32.add (local.get $p) (i32.const 1)))
      (br_if $next (i32.lt_u (local.get $c) (i32.const 0x80)))
      ;; a first byte is C2 to F4, with one to three more
      (if (i32.gt_u (i32.sub (local.get $c) (i32.const 0xC2)) (i32.const 0x32)) (then (unreachable)))
      (local.set $k (i32.add (i32.const 1) (i32.add (i32.ge_u (local.get $c) (i32.const 0xE0))
                                                    (i32.ge_u (local.get $c) (i32.const 0xF0)))))
      (if (i32.lt_u (i32.sub (local.get $e) (local.get $p)) (local.get $k)) (then (unreachable)))
      ;; the second: no overlong form (E0, F0), no surrogate (ED), nothing past 10FFFF (F4)
      (if (i32.lt_u (i32.load8_u (local.get $p))
                    (select (i32.const 0xA0) (select (i32.const 0x90) (i32.const 0x80) (i32.eq (local.get $c) (i32.const 0xF0)))
                            (i32.eq (local.get $c) (i32.const 0xE0))))
          (then (unreachable)))
      (if (i32.gt_u (i32.load8_u (local.get $p))
                    (select (i32.const 0x9F) (select (i32.const 0x8F) (i32.const 0xBF) (i32.eq (local.get $c) (i32.const 0xF4)))
                            (i32.eq (local.get $c) (i32.const 0xED))))
          (then (unreachable)))
      (loop $more
        (local.set $p (i32.add (local.get $p) (i32.const 1)))
        (if (local.tee $k (i32.sub (local.get $k) (i32.const 1)))
          (then
            (if (i32.ne (i32.and (i32.load8_u (local.get $p)) (i32.const 0xC0)) (i32.const 0x80)) (then (unreachable)))
            (br $more))))
      (br $next))))
