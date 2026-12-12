;; Isolation demo: unbounded recursion. The call-depth and stack limits of its own
;; region stop it (CALL_DEPTH / STACK_OVERFLOW); no other context's stack is touched.
(module
  (func $down (export "run") (param $n i32) (result i32)
    (call $down (i32.add (local.get $n) (i32.const 1)))))
