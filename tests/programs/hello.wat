;; Isolation demo: a well-behaved tenant that uses a granted import (env.print).
(module
  (import "env" "print" (func $print (param i32 i32)))
  (memory (export "memory") 1 1)
  (data (i32.const 16) "Hello from a WPU context!")
  (func (export "run") (param $times i32) (result i32)
    (local $i i32)
    (loop $l
      (call $print (i32.const 16) (i32.const 25))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (br_if $l (i32.lt_u (local.get $i) (local.get $times))))
    (local.get $i)))
