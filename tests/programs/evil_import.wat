;; Isolation demo: calls an import the manager did not grant. The capability check
;; traps IMPORT_DENIED before the host sees anything.
(module
  (import "env" "print" (func $print (param i32 i32)))
  (import "host" "secret" (func $secret (result i32)))
  (memory (export "memory") 1 1)
  (data (i32.const 0) "asking for the secret")
  (func (export "run") (result i32)
    (call $print (i32.const 0) (i32.const 21))
    (call $secret)))
