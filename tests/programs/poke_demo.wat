;; For the M3 notebook: a store to any address the caller gives. Out of bounds,
;; the core's bounds check traps (OOB_MEMORY) instead of touching other memory.
(module
  (memory (export "memory") 1)
  (func (export "poke") (param $addr i32) (param $v i32)
    (i32.store (local.get $addr) (local.get $v)))
  (func (export "peek") (param $addr i32) (result i32)
    (i32.load (local.get $addr))))
