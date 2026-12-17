;; Does nothing: wpu-run's start, the load and the end, which tools/board/quantum_study.sh
;; takes off writes.wasm's time to get the cost of its 2000 host calls alone
(module
  (memory 1)
  (func (export "_start")))
