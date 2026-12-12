;; Isolation demo: scribbles over its own linear memory, then keeps going past the
;; end, where (physically) the next tenant's memory starts. The bounds check traps
;; OOB_MEMORY at the first byte outside; the neighbour is untouched.
(module
  (memory (export "memory") 1 1)
  (func (export "run") (param $start i32) (result i32)
    (local $a i32)
    (local.set $a (local.get $start))
    (loop $l
      (i32.store (local.get $a) (i32.const 0xBADC0DE))
      (local.set $a (i32.add (local.get $a) (i32.const 4)))
      (br $l))
    (local.get $a))
  ;; reads instead of writes: a load outside traps the same way
  (func (export "peek") (param $a i32) (result i32)
    (i32.load (local.get $a))))
