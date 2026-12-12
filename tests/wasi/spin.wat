;; Hostile tenant: never returns. The others keep running (round-robin quantum);
;; the manager stops it with its fuel budget.
(module
  (import "wasi_snapshot_preview1" "sched_yield" (func $yield (result i32)))
  (memory 1)
  (func (export "_start") (local $i i64)
    (loop $l (local.set $i (i64.add (local.get $i) (i64.const 1))) (br $l))))
