;; Factorial loop from converter.md §3 (from the SeoulTech ASP-DAC 2026 slides).
(module
  (func (export "fact") (param i32) (result i32) (local i32)
    i32.const 1  local.set 1
    block
      loop
        local.get 0  i32.eqz  br_if 1
        local.get 1  local.get 0  i32.mul  local.set 1
        local.get 0  i32.const 1  i32.sub  local.set 0
        br 0
      end
    end
    local.get 1))
