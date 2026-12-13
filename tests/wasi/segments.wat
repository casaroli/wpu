;; Passive data segments through the manager's bulk import (D-068): memory.init copies
;; text from two passive segments and prints it, data.drop drops one, memory.init of
;; zero bytes from the dropped segment is fine, and one byte traps (OOB_MEMORY).
(module
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data $a "WPU passive data: hello\n")             ;; 24 bytes
  (data $b "second segment, from offset 7\n")       ;; 30 bytes
  (func $print (param $p i32) (param $n i32)
    (i32.store (i32.const 0) (local.get $p))
    (i32.store (i32.const 4) (local.get $n))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8))))
  (func (export "_start")
    (memory.init $a (i32.const 100) (i32.const 0) (i32.const 24))
    (call $print (i32.const 100) (i32.const 24))
    (memory.init $b (i32.const 200) (i32.const 7) (i32.const 23))
    (call $print (i32.const 200) (i32.const 23))
    (data.drop $a)
    (memory.init $a (i32.const 300) (i32.const 0) (i32.const 0))
    (memory.init $b (i32.const 300) (i32.const 0) (i32.const 30))
    (call $print (i32.const 300) (i32.const 30))
    (memory.init $a (i32.const 400) (i32.const 0) (i32.const 1))))
