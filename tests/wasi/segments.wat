;; Passive data segments through the manager's bulk import (D-068): memory.init copies
;; text from two passive segments and prints it, data.drop drops one, memory.init of
;; zero bytes from the dropped segment is fine, and one byte traps (OOB_MEMORY).
;; Before that, table 0 the same way: a passive element segment, table.init/copy/fill/
;; grow/get/size, call_indirect through the changed entries; one digit per result.
(module
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (type $ii (func (param i32) (result i32)))
  (memory (export "memory") 1)
  (table $t 2 6 funcref)
  (func $dbl (type $ii) (i32.mul (local.get 0) (i32.const 2)))
  (func $inc (type $ii) (i32.add (local.get 0) (i32.const 1)))
  (elem $e funcref (ref.func $dbl) (ref.null func) (ref.func $inc))
  (global $n (mut i32) (i32.const 500))
  (func $digit (param $v i32)                         ;; '0' + v at the cursor
    (i32.store8 (global.get $n) (i32.add (i32.const 48) (local.get $v)))
    (global.set $n (i32.add (global.get $n) (i32.const 1))))
  (func $tables
    (call $digit (table.size $t))                                   ;; 2
    (table.init $t $e (i32.const 0) (i32.const 0) (i32.const 2))
    (call $digit (call_indirect $t (type $ii) (i32.const 3) (i32.const 0)))   ;; 6
    (call $digit (ref.is_null (table.get $t (i32.const 1))))        ;; 1
    (call $digit (table.grow $t (ref.func $inc) (i32.const 3)))     ;; 2
    (call $digit (table.size $t))                                   ;; 5
    (call $digit (call_indirect $t (type $ii) (i32.const 3) (i32.const 4)))   ;; 4
    (table.copy (i32.const 1) (i32.const 0) (i32.const 1))
    (call $digit (call_indirect $t (type $ii) (i32.const 4) (i32.const 1)))   ;; 8
    (table.fill $t (i32.const 2) (ref.null func) (i32.const 1))
    (call $digit (ref.is_null (table.get $t (i32.const 2))))        ;; 1
    (call $digit (table.grow $t (ref.null func) (i32.const 5)))     ;; -1: '/'
    (elem.drop $e)
    (table.init $t $e (i32.const 0) (i32.const 0) (i32.const 0))
    (call $digit (i32.const -38))                                   ;; '\n'
    (call $print (i32.const 500) (i32.sub (global.get $n) (i32.const 500))))
  (data $a "WPU passive data: hello\n")             ;; 24 bytes
  (data $b "second segment, from offset 7\n")       ;; 30 bytes
  (func $print (param $p i32) (param $n i32)
    (i32.store (i32.const 0) (local.get $p))
    (i32.store (i32.const 4) (local.get $n))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8))))
  (func (export "_start")
    (call $tables)
    (memory.init $a (i32.const 100) (i32.const 0) (i32.const 24))
    (call $print (i32.const 100) (i32.const 24))
    (memory.init $b (i32.const 200) (i32.const 7) (i32.const 23))
    (call $print (i32.const 200) (i32.const 23))
    (data.drop $a)
    (memory.init $a (i32.const 300) (i32.const 0) (i32.const 0))
    (memory.init $b (i32.const 300) (i32.const 0) (i32.const 30))
    (call $print (i32.const 300) (i32.const 30))
    (memory.init $a (i32.const 400) (i32.const 0) (i32.const 1))))
