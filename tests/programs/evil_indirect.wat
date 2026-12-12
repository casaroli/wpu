;; Isolation demo: call_indirect with the wrong signature. The table entry's type
;; ID does not match: INDIRECT_TYPE (control-flow integrity).
(module
  (type $unary (func (param i32) (result i32)))
  (type $nullary (func (result i32)))
  (table 2 funcref)
  (elem (i32.const 0) $double $answer)
  (func $double (type $unary) (i32.mul (local.get 0) (i32.const 2)))
  (func $answer (type $nullary) (i32.const 42))
  ;; legitimate: entry 1 really is () -> i32
  (func (export "ok") (result i32) (call_indirect (type $nullary) (i32.const 1)))
  ;; forged: calls entry 0, a (i32) -> i32, as if it were () -> i32
  (func (export "run") (result i32) (call_indirect (type $nullary) (i32.const 0))))
