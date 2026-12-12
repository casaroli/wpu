;; Isolation demo: never returns. Fuel stops it (FUEL trap, or PREEMPTED when the
;; manager lets it yield); the scheduler keeps the other tenants running meanwhile.
(module
  (func (export "run") (result i32)
    (local $n i32)
    (loop $l
      (local.set $n (i32.add (local.get $n) (i32.const 1)))
      (br $l))
    (local.get $n)))
