"""Hand-written compositions with async calls between programs (R3 step C4): `prog`
calls the async functions of `lib` (CASES), or of `mid`, which calls `low` (DEEP), logs
what the built-ins give it and prints the log, or traps. Wasmtime is the judge
(test_wasi3.py). `build(name)` gives the component."""

from __future__ import annotations

import tempfile
from pathlib import Path

import p3_cases
from compose_cases import _compose

LIB_WIT = """package demo:t@0.1.0;
interface lib {
  double: async func(n: u32) -> u32;          // returns at once
  nap: async func(ms: u32, kind: u32) -> u32; // waits in its callback
  block: async func(ms: u32) -> u32;          // waits in the middle of the call
  sum: async func(s: stream<u8>) -> u32;      // reads, blocking
  text: async func(s: string, ms: u32) -> string;
  plain: func() -> u32;
  stuck: func(ms: u32) -> u32;                // not async, but waits
  bust: async func();
  pressure: func(on: u32);
}
"""
WITS = {
    "w.wit": """package demo:a;
world prog-w {
  import wasi:cli/stdin@0.3.0;
  import wasi:cli/stdout@0.3.0;
  import wasi:clocks/monotonic-clock@0.3.0;
  import demo:t/lib@0.1.0;
  export wasi:cli/run@0.3.0;
}
world lib-w {
  import wasi:clocks/monotonic-clock@0.3.0;
  export demo:t/lib@0.1.0;
}
""", "deps/lib/lib.wit": LIB_WIT,
    **{f: t for f, t in p3_cases.WIT.items() if f.startswith("deps/")}}

# Every task takes a number when it starts and one when it ends ($seq): the results show
# the order. A task's record: its set, its start number, its kind, its timer.
LIB = """(module
  (import "wasi:clocks/monotonic-clock@0.3.0" "wait-for" (func $sleep (param i64)))
  (import "wasi:clocks/monotonic-clock@0.3.0" "[async-lower]wait-for" (func $later (param i64) (result i32)))
  (import "$root" "[waitable-set-new]" (func $new (result i32)))
  (import "$root" "[waitable-set-drop]" (func $drop (param i32)))
  (import "$root" "[waitable-join]" (func $join (param i32 i32)))
  (import "$root" "[subtask-drop]" (func $tdrop (param i32)))
  (import "$root" "[subtask-cancel]" (func $tcancel (param i32) (result i32)))
  (import "$root" "[context-get-0]" (func $cget (result i32)))
  (import "$root" "[context-set-0]" (func $cset (param i32)))
  (import "$root" "[backpressure-inc]" (func $inc))
  (import "$root" "[backpressure-dec]" (func $dec))
  (import "[export]$root" "[task-cancel]" (func $cancelled))
  (import "[export]demo:t/lib@0.1.0" "[task-return]double" (func $rdouble (param i32)))
  (import "[export]demo:t/lib@0.1.0" "[task-return]nap" (func $rnap (param i32)))
  (import "[export]demo:t/lib@0.1.0" "[task-return]text" (func $rtext (param i32 i32)))
  (import "[export]demo:t/lib@0.1.0" "[task-return]bust" (func $rbust))
  (import "[export]demo:t/lib@0.1.0" "[stream-read-0]sum" (func $read (param i32 i32 i32) (result i32)))
  (import "[export]demo:t/lib@0.1.0" "[stream-drop-readable-0]sum" (func $rdrop (param i32)))
  (memory (export "memory") 1)
  (global $seq (mut i32) (i32.const 0)) (global $at (mut i32) (i32.const 1024))
  (func $next (result i32)
    (global.set $seq (i32.add (global.get $seq) (i32.const 1))) (global.get $seq))
  (func $alloc (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) (local $p i32)
    (local.set $p (i32.and (i32.add (global.get $at) (i32.const 7)) (i32.const -8)))
    (global.set $at (i32.add (local.get $p) (local.get 3))) (local.get $p))
  (func $fresh (if (call $cget) (then unreachable)))      ;; a task's storage begins as 0
  (func $ms (param i32) (result i64) (i64.mul (i64.extend_i32_u (local.get 0)) (i64.const 1000000)))
  (func $over (param $start i32) (result i32)
    (i32.or (i32.shl (local.get $start) (i32.const 8)) (call $next)))

  (func (export "[async-lift]demo:t/lib@0.1.0#double") (param i32) (result i32)
    (call $fresh) (call $cset (i32.const 5))
    (drop (call $next)) (call $rdouble (i32.mul (local.get 0) (i32.const 2))) (i32.const 0))
  (func (export "[callback][async-lift]demo:t/lib@0.1.0#double") (param i32 i32 i32) (result i32) unreachable)

  (func $begin (param $ms i32) (param $kind i32) (result i32) (local $r i32) (local $t i32)
    (call $fresh)
    (local.set $r (call $alloc (i32.const 0) (i32.const 0) (i32.const 8) (i32.const 32)))
    (call $cset (local.get $r))
    (i32.store (local.get $r) (call $new))
    (i32.store offset=4 (local.get $r) (call $next))
    (i32.store offset=8 (local.get $r) (local.get $kind))
    (local.set $t (i32.shr_u (call $later (call $ms (local.get $ms))) (i32.const 4)))
    (i32.store offset=12 (local.get $r) (local.get $t))
    (call $join (local.get $t) (i32.load (local.get $r)))
    (local.get $r))
  (func $waiting (param $r i32) (result i32)
    (i32.or (i32.const 2) (i32.shl (i32.load (local.get $r)) (i32.const 4))))
  (func $done (param $r i32) (param $t i32)
    (call $tdrop (local.get $t)) (call $drop (i32.load (local.get $r))))

  (func (export "[async-lift]demo:t/lib@0.1.0#nap") (param i32 i32) (result i32)
    (call $waiting (call $begin (local.get 0) (local.get 1))))
  ;; kind 0: ends as cancelled when it is; 1: returns nevertheless; 2: goes on
  (func (export "[callback][async-lift]demo:t/lib@0.1.0#nap") (param $e i32) (param $h i32) (param $p i32) (result i32)
    (local $r i32)
    (local.set $r (call $cget))
    (if (i32.eq (local.get $e) (i32.const 6)) (then
      (if (i32.eq (i32.load offset=8 (local.get $r)) (i32.const 2)) (then (return (call $waiting (local.get $r)))))
      (call $join (i32.load offset=12 (local.get $r)) (i32.const 0))
      (drop (call $tcancel (i32.load offset=12 (local.get $r))))
      (call $done (local.get $r) (i32.load offset=12 (local.get $r)))
      (if (i32.load offset=8 (local.get $r))
        (then (call $rnap (i32.const 0xCA))) (else (call $cancelled)))
      (return (i32.const 0))))
    (call $done (local.get $r) (local.get $h))
    (call $rnap (call $over (i32.load offset=4 (local.get $r))))
    (i32.const 0))

  (func (export "[async-lift]demo:t/lib@0.1.0#text") (param $p i32) (param $n i32) (param $ms i32) (result i32)
    (local $r i32) (local $k i32)
    (loop $l                                              ;; each letter's next one
      (i32.store8 (i32.add (local.get $p) (local.get $k))
        (i32.add (i32.load8_u (i32.add (local.get $p) (local.get $k))) (i32.const 1)))
      (local.set $k (i32.add (local.get $k) (i32.const 1)))
      (br_if $l (i32.lt_u (local.get $k) (local.get $n))))
    (local.set $r (call $begin (local.get $ms) (i32.const 0)))
    (i32.store offset=16 (local.get $r) (local.get $p)) (i32.store offset=20 (local.get $r) (local.get $n))
    (call $waiting (local.get $r)))
  (func (export "[callback][async-lift]demo:t/lib@0.1.0#text") (param $e i32) (param $h i32) (param $p i32) (result i32)
    (call $done (call $cget) (local.get $h))
    (call $rtext (i32.load offset=16 (call $cget)) (i32.load offset=20 (call $cget)))
    (i32.const 0))

  (func (export "demo:t/lib@0.1.0#block") (param i32) (result i32) (local $s i32)
    (call $fresh) (local.set $s (call $next)) (call $cset (local.get $s))
    (call $sleep (call $ms (local.get 0)))
    (if (i32.ne (call $cget) (local.get $s)) (then unreachable))
    (call $over (local.get $s)))
  (func (export "demo:t/lib@0.1.0#sum") (param $h i32) (result i32) (local $k i32) (local $sum i32)
    (loop $l
      (local.set $k (call $read (local.get $h) (i32.const 512) (i32.const 1)))
      (if (i32.shr_u (local.get $k) (i32.const 4)) (then
        (local.set $sum (i32.add (local.get $sum) (i32.load8_u (i32.const 512))))))
      (br_if $l (i32.eqz (i32.and (local.get $k) (i32.const 15)))))
    (call $rdrop (local.get $h)) (local.get $sum))
  (func (export "demo:t/lib@0.1.0#plain") (result i32)
    (call $fresh) (call $cset (i32.const 9)) (call $next))
  (func (export "demo:t/lib@0.1.0#stuck") (param i32) (result i32)
    (call $sleep (call $ms (local.get 0))) (call $next))
  (func (export "[async-lift]demo:t/lib@0.1.0#bust") (result i32) unreachable)
  (func (export "[callback][async-lift]demo:t/lib@0.1.0#bust") (param i32 i32 i32) (result i32) unreachable)
  (func (export "demo:t/lib@0.1.0#pressure") (param i32)
    (if (local.get 0) (then (call $inc)) (else (call $dec)))))
"""

IMPORTS = """(import "demo:t/lib@0.1.0" "[async-lower]double" (func $double (param i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "[async-lower]nap" (func $nap (param i32 i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "[async-lower]block" (func $wblock (param i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "[async-lower]sum" (func $sum (param i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "[async-lower]text" (func $text (param i32 i32 i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "[async-lower]bust" (func $bust (result i32)))
  (import "demo:t/lib@0.1.0" "double" (func $sdouble (param i32) (result i32)))
  (import "demo:t/lib@0.1.0" "nap" (func $snap (param i32 i32) (result i32)))
  (import "demo:t/lib@0.1.0" "block" (func $sblock (param i32) (result i32)))
  (import "demo:t/lib@0.1.0" "plain" (func $plain (result i32)))
  (import "demo:t/lib@0.1.0" "stuck" (func $stuck (param i32) (result i32)))
  (import "demo:t/lib@0.1.0" "pressure" (func $pressure (param i32)))
  (import "$root" "[async-lower][subtask-cancel]" (func $tcancela (param i32) (result i32)))"""

SET = "(local.set $s (call $new))\n"
# (call, result's address): logs the state; the subtask, if there is one, joins the set
CALL = """(local.set $t (call %s (i32.const %d)))
  (call $log (i32.and (local.get $t) (i32.const 15)))
  (local.set %s (i32.shr_u (local.get $t) (i32.const 4)))
  (if (local.get %s) (then (call $join (local.get %s) (local.get $s))))
"""


def _call(what: str, at: int, var: str = "$a", join: bool = True) -> str:
    s = CALL % (what, at, var, var, var)
    return s if join else "".join(s.splitlines(True)[:-1])


GOT = "(call $log (i32.load (i32.const %d)))\n"
EVENT = p3_cases.EVENT
LEAVE = "(call $join (local.get %s) (i32.const 0)) (call $tdrop (local.get %s))\n"
CASES: dict[str, str] = {
    "now": SET + _call("$double (i32.const 21)", 64) + GOT % 64,
    "sync": """(call $log (call $sdouble (i32.const 4))) (call $log (call $snap (i32.const 5) (i32.const 0)))
      (call $log (call $sblock (i32.const 5))) (call $log (call $plain)) (call $log (call $sdouble (i32.const 5)))\n""",
    "nap": SET + _call("$nap (i32.const 10) (i32.const 0)", 64) + EVENT + GOT % 64 + LEAVE % ("$a", "$a"),
    # three at the same time: the shortest ends first
    "naps": SET + _call("$nap (i32.const 300) (i32.const 0)", 64) + _call("$nap (i32.const 10) (i32.const 0)", 68)
    + _call("$nap (i32.const 150) (i32.const 0)", 72) + (EVENT + GOT % 64 + GOT % 68 + GOT % 72) * 3,
    "block": SET + _call("$wblock (i32.const 10)", 64) + EVENT + GOT % 64 + LEAVE % ("$a", "$a"),
    # one call at a time inside lib: the second starts when the first is over
    "blocks": SET + _call("$wblock (i32.const 100)", 64) + _call("$wblock (i32.const 10)", 68, "$b")
    + EVENT * 2 + GOT % 64 + GOT % 68,
    "block-nap": SET + _call("$wblock (i32.const 100)", 64) + _call("$nap (i32.const 10) (i32.const 0)", 68, "$b")
    + "(call $log (call $plain))\n" + EVENT + EVENT + GOT % 64 + GOT % 68,
    "nap-block": SET + _call("$nap (i32.const 200) (i32.const 0)", 64) + _call("$wblock (i32.const 10)", 68, "$b")
    + "(call $log (call $plain))\n" + EVENT + GOT % 68 + EVENT + GOT % 64,
    "nap-sync": SET + _call("$nap (i32.const 200) (i32.const 0)", 64)
    + "(call $log (call $sblock (i32.const 10))) (call $log (call $snap (i32.const 10) (i32.const 0)))\n" + EVENT + GOT % 64,
    # lib reads what prog writes after the call
    "sum": p3_cases.STREAM + SET + _call("$sum (local.get $a)", 64)
    + "(call $log (call $block (local.get $b) (call $swrite (local.get $b) (i32.const 1024) (i32.const 3))))\n"
    "(call $log (call $block (local.get $b) (call $swrite (local.get $b) (i32.const 1027) (i32.const 2))))\n"
    "(call $sdw (local.get $b))\n" + EVENT + GOT % 64,
    "text": SET + _call("$text (i32.const 1024) (i32.const 6) (i32.const 10)", 64) + EVENT
    + "(call $log (i32.load (i32.load (i32.const 64)))) (call $log (i32.load (i32.const 68)))\n",
    "stuck": "(call $log (call $stuck (i32.const 5)))\n",                                         # traps
    "bust": "(drop (call $bust))\n",                                                              # traps
    "drop-early": SET + _call("$nap (i32.const 10) (i32.const 0)", 64, join=False) + "(call $tdrop (local.get $a))\n",
    # cancelled: it ends as cancelled; returns nevertheless; goes on; waits in the middle
    "cancel": SET + _call("$nap (i32.const 900) (i32.const 0)", 64, join=False)
    + "(call $log (call $tcancel (local.get $a))) (call $tdrop (local.get $a))\n",
    "cancel-returns": SET + _call("$nap (i32.const 900) (i32.const 1)", 64, join=False)
    + "(call $log (call $tcancel (local.get $a))) (call $tdrop (local.get $a))\n" + GOT % 64,
    "cancel-goes-on": SET + _call("$nap (i32.const 50) (i32.const 2)", 64, join=False)
    + "(call $log (call $tcancel (local.get $a))) (call $tdrop (local.get $a))\n" + GOT % 64,
    "cancel-async": SET + _call("$nap (i32.const 50) (i32.const 2)", 64, join=False)
    + "(call $log (call $tcancela (local.get $a))) (call $join (local.get $a) (local.get $s))\n" + EVENT + GOT % 64,
    "cancel-block": SET + _call("$wblock (i32.const 50)", 64, join=False)
    + "(call $log (call $tcancel (local.get $a))) (call $tdrop (local.get $a))\n" + GOT % 64,
    "cancel-starting": SET + _call("$wblock (i32.const 50)", 64) + _call("$wblock (i32.const 10)", 68, "$b", join=False)
    + "(call $log (call $tcancel (local.get $b))) (call $tdrop (local.get $b))\n" + EVENT + GOT % 64 + GOT % 68,
    "cancel-twice": SET + _call("$nap (i32.const 50) (i32.const 2)", 64, join=False)
    + "(drop (call $tcancela (local.get $a))) (drop (call $tcancela (local.get $a)))\n",          # traps
    # lib lets nobody in for a while; a function that is not async gets in
    "pressure": SET + "(call $pressure (i32.const 1))\n" + _call("$double (i32.const 21)", 64) + "(call $log (call $plain))\n"
    + "(call $pressure (i32.const 0))\n" + EVENT + GOT % 64,
    "context": SET + "(call $cset (i32.const 77))\n" + _call("$nap (i32.const 10) (i32.const 0)", 64) + EVENT
    + "(call $log (call $sdouble (i32.const 1))) (call $log (call $cget))\n",
    "left-running": SET + _call("$nap (i32.const 900) (i32.const 0)", 64),        # run ends before it
}


# ------------------------------------------------- three programs: prog -> mid -> low
# low's resource r is lent to mid; mid waits for low, so both are left in a call; mid
# writes strings to a stream prog reads
DEEP_WITS = {
    "w.wit": """package demo:a;
world prog-w {
  import wasi:cli/stdin@0.3.0;
  import wasi:cli/stdout@0.3.0;
  import wasi:clocks/monotonic-clock@0.3.0;
  import demo:t/low@0.1.0;
  import demo:t/mid@0.1.0;
  export wasi:cli/run@0.3.0;
}
world mid-w {
  import wasi:clocks/monotonic-clock@0.3.0;
  import demo:t/low@0.1.0;
  export demo:t/mid@0.1.0;
}
world low-w {
  import wasi:clocks/monotonic-clock@0.3.0;
  export demo:t/low@0.1.0;
}
""", "deps/t/t.wit": """package demo:t@0.1.0;
interface low {
  resource r { constructor(v: u32); get: func() -> u32; }
  rest: async func(ms: u32) -> u32;           // waits in the middle of the call
  word: func(s: string) -> string;            // gives it back; each part checks its storage
}
interface mid {
  use low.{r};
  hold: async func(x: borrow<r>, ms: u32) -> u32;     // waits in its callback, then looks at x
  keep: async func(x: borrow<r>) -> u32;      // does not give it back
  deep: async func(ms: u32) -> u32;           // waits for low's rest
  open: func() -> stream<string>;
  push: func(n: u32) -> u32;                  // writes n words, and does not wait
  pushed: func() -> u32;                      // how that ended
  shut: func();
}
""", **{f: t for f, t in p3_cases.WIT.items() if f.startswith("deps/")}}
# (a task's storage: 0 for a function, an allocator and a destructor; a post-return has
# its function's)
LOW = """(module
  (import "wasi:clocks/monotonic-clock@0.3.0" "wait-for" (func $sleep (param i64)))
  (import "[export]demo:t/low@0.1.0" "[resource-new]r" (func $mk (param i32) (result i32)))
  (import "$root" "[context-get-0]" (func $cget (result i32)))
  (import "$root" "[context-set-0]" (func $cset (param i32)))
  (memory (export "memory") 1)
  (global $up (mut i32) (i32.const 0)) (global $at (mut i32) (i32.const 1024))
  (func $is (param i32) (if (i32.ne (call $cget) (local.get 0)) (then unreachable)))
  (func (export "_initialize") (call $is (i32.const 0)) (call $cset (i32.const 2)) (global.set $up (i32.const 1)))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32)
    (call $is (i32.const 0)) (call $cset (i32.const 4))
    (global.set $at (i32.add (global.get $at) (local.get 3))) (i32.sub (global.get $at) (local.get 3)))
  (func (export "demo:t/low@0.1.0#[dtor]r") (param i32) (call $is (i32.const 0)) (call $cset (i32.const 6)))
  (func (export "demo:t/low@0.1.0#word") (param i32 i32) (result i32)
    (if (i32.eqz (global.get $up)) (then unreachable))
    (call $is (i32.const 0)) (call $cset (i32.const 5))
    (i32.store (i32.const 32) (local.get 0)) (i32.store (i32.const 36) (local.get 1)) (i32.const 32))
  (func (export "cabi_post_demo:t/low@0.1.0#word") (param i32) (call $is (i32.const 5)) (call $cset (i32.const 7)))
  (func (export "demo:t/low@0.1.0#[constructor]r") (param i32) (result i32) (call $mk (local.get 0)))
  (func (export "demo:t/low@0.1.0#[method]r.get") (param i32) (result i32)
    (if (call $cget) (then unreachable)) (call $cset (i32.const 3))
    (i32.add (local.get 0) (i32.const 1)))
  (func (export "demo:t/low@0.1.0#rest") (param i32) (result i32)
    (call $cset (i32.const 8))
    (call $sleep (i64.mul (i64.extend_i32_u (local.get 0)) (i64.const 1000000)))
    (i32.add (local.get 0) (call $cget))))"""
MID = """(module
  (import "wasi:clocks/monotonic-clock@0.3.0" "[async-lower]wait-for" (func $later (param i64) (result i32)))
  (import "demo:t/low@0.1.0" "[method]r.get" (func $get (param i32) (result i32)))
  (import "demo:t/low@0.1.0" "[resource-drop]r" (func $rdrop (param i32)))
  (import "demo:t/low@0.1.0" "rest" (func $rest (param i32) (result i32)))
  (import "$root" "[waitable-set-new]" (func $new (result i32)))
  (import "$root" "[waitable-join]" (func $join (param i32 i32)))
  (import "$root" "[subtask-drop]" (func $tdrop (param i32)))
  (import "$root" "[context-get-0]" (func $cget (result i32)))
  (import "$root" "[context-set-0]" (func $cset (param i32)))
  (import "[export]demo:t/mid@0.1.0" "[task-return]hold" (func $rhold (param i32)))
  (import "[export]demo:t/mid@0.1.0" "[stream-new-0]open" (func $snew (result i64)))
  (import "[export]demo:t/mid@0.1.0" "[async-lower][stream-write-0]open" (func $write (param i32 i32 i32) (result i32)))
  (import "[export]demo:t/mid@0.1.0" "[stream-cancel-write-0]open" (func $cancel (param i32) (result i32)))
  (import "[export]demo:t/mid@0.1.0" "[stream-drop-writable-0]open" (func $wdrop (param i32)))
  (memory (export "memory") 1)
  (data (i32.const 64) "\\80\\00\\00\\00\\03\\00\\00\\00\\84\\00\\00\\00\\04\\00\\00\\00\\88\\00\\00\\00\\02\\00\\00\\00")
  (data (i32.const 128) "one.fourtw")
  (global $w (mut i32) (i32.const 0))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) unreachable)
  (func (export "[async-lift]demo:t/mid@0.1.0#hold") (param $x i32) (param $ms i32) (result i32) (local $s i32)
    (call $cset (local.get $x)) (local.set $s (call $new))
    (call $join (i32.shr_u (call $later (i64.mul (i64.extend_i32_u (local.get $ms)) (i64.const 1000000))) (i32.const 4))
      (local.get $s))
    (i32.or (i32.const 2) (i32.shl (local.get $s) (i32.const 4))))
  (func (export "[callback][async-lift]demo:t/mid@0.1.0#hold") (param $e i32) (param $h i32) (param $p i32) (result i32)
    (local $v i32)
    (call $tdrop (local.get $h)) (local.set $v (call $get (call $cget)))
    (call $rdrop (call $cget)) (call $rhold (local.get $v)) (i32.const 0))
  (func (export "demo:t/mid@0.1.0#keep") (param i32) (result i32) (i32.const 1))
  (func (export "demo:t/mid@0.1.0#deep") (param $ms i32) (result i32) (local $v i32)
    (call $cset (i32.const 500))
    (local.set $v (call $rest (local.get $ms)))
    (i32.add (local.get $v) (call $cget)))
  (func (export "demo:t/mid@0.1.0#open") (result i32) (local $p i64)
    (local.set $p (call $snew)) (global.set $w (i32.wrap_i64 (i64.shr_u (local.get $p) (i64.const 32))))
    (i32.wrap_i64 (local.get $p)))
  (func (export "demo:t/mid@0.1.0#push") (param i32) (result i32)
    (call $write (global.get $w) (i32.const 64) (local.get 0)))
  (func (export "demo:t/mid@0.1.0#pushed") (result i32) (call $cancel (global.get $w)))
  (func (export "demo:t/mid@0.1.0#shut") (call $wdrop (global.get $w))))"""
DEEP_IMPORTS = """(import "demo:t/low@0.1.0" "[constructor]r" (func $r (param i32) (result i32)))
  (import "demo:t/low@0.1.0" "[method]r.get" (func $get (param i32) (result i32)))
  (import "demo:t/low@0.1.0" "[resource-drop]r" (func $rdrop (param i32)))
  (import "demo:t/low@0.1.0" "[async-lower]rest" (func $rest (param i32 i32) (result i32)))
  (import "demo:t/low@0.1.0" "word" (func $word (param i32 i32 i32)))
  (import "$root" "[context-get-0]" (func $mine (result i32)))
  (import "$root" "[context-set-0]" (func $keep_mine (param i32)))
  (import "demo:t/mid@0.1.0" "[async-lower]hold" (func $hold (param i32 i32 i32) (result i32)))
  (import "demo:t/mid@0.1.0" "[async-lower]keep" (func $keep (param i32 i32) (result i32)))
  (import "demo:t/mid@0.1.0" "[async-lower]deep" (func $deep (param i32 i32) (result i32)))
  (import "demo:t/mid@0.1.0" "deep" (func $sdeep (param i32) (result i32)))
  (import "demo:t/mid@0.1.0" "open" (func $open (result i32)))
  (import "demo:t/mid@0.1.0" "push" (func $push (param i32) (result i32)))
  (import "demo:t/mid@0.1.0" "pushed" (func $pushed (result i32)))
  (import "demo:t/mid@0.1.0" "shut" (func $shut))
  (import "demo:t/mid@0.1.0" "[async-lower][stream-read-0]open" (func $wread (param i32 i32 i32) (result i32)))
  (import "demo:t/mid@0.1.0" "[stream-drop-readable-0]open" (func $wrdrop (param i32)))"""
R7 = SET + "(local.set $b (call $r (i32.const 7)))\n"
WORDS = SET + "(local.set $a (call $open))\n"
WREAD = "(call $log (call $wread (local.get $a) (i32.const 2048) (i32.const %d)))\n"
PUSH = "(call $log (call $push (i32.const %d)))\n"
WORD = "(call $log (i32.load (i32.load (i32.const %d)))) (call $log (i32.load (i32.const %d)))\n"
SAY = """(i32.store (i32.const 512) (i32.const 0x64636261)) (call $keep_mine (i32.const 41))
  (call $word (i32.const 512) (i32.const 4) (i32.const 520)) (call $log (i32.load (i32.load (i32.const 520))))
  (call $log (i32.load (i32.const 524))) (call $log (call $mine)) (call $rdrop (local.get $b)) (call $log (call $mine))
"""
DEEP: dict[str, str] = {
    "storage": R7 + SAY,
    # the same above low's call that waits
    "storage-above": R7 + _call("$rest (i32.const 20)", 64) + SAY + EVENT + GOT % 64 + "(call $log (call $mine))\n",
    "hold": R7 + _call("$hold (local.get $b) (i32.const 10)", 64) + "(call $log (call $get (local.get $b)))\n" + EVENT
    + GOT % 64 + "(call $rdrop (local.get $b))\n",
    "hold-dropped": R7 + _call("$hold (local.get $b) (i32.const 10)", 64) + "(call $rdrop (local.get $b))\n",      # traps
    "hold-two": R7 + _call("$hold (local.get $b) (i32.const 100)", 64) + _call("$hold (local.get $b) (i32.const 10)", 68)
    + EVENT + GOT % 68 + EVENT + GOT % 64 + "(call $rdrop (local.get $b))\n",
    "keep": R7 + "(drop (call $keep (local.get $b) (i32.const 64)))\n",                             # traps
    # low and mid are both left in a call; low's r.get runs above that
    "deep": R7 + _call("$deep (i32.const 30)", 64) + "(call $log (call $get (local.get $b)))\n" + EVENT + GOT % 64,
    "deep-sync": "(call $log (call $sdeep (i32.const 5)))\n",
    # prog and mid both want low: one after the other
    "deep-queue": SET + _call("$rest (i32.const 60)", 64) + _call("$deep (i32.const 10)", 68, "$b") + EVENT + EVENT
    + GOT % 64 + GOT % 68,
    # prog waits to read when mid writes, inside prog's call; and mid when prog reads
    "words": WORDS + "(call $join (local.get $a) (local.get $s))\n" + WREAD % 3 + PUSH % 2 + EVENT + WORD % (2048, 2052)
    + WORD % (2056, 2060) + PUSH % 3 + WREAD % 1 + WORD % (2048, 2052) + "(call $log (call $pushed))\n",
    "words-shut": WORDS + "(call $join (local.get $a) (local.get $s))\n" + WREAD % 3 + "(call $shut)\n" + EVENT
    + "(call $wrdrop (local.get $a))\n",
}
HEAP = """(global $heap (mut i32) (i32.const 8192))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32)
    SET
    (global.set $heap (i32.add (global.get $heap) (local.get 3)))
    (i32.sub (global.get $heap) (local.get 3)))"""
NAMES = [*CASES, *DEEP]


def build(name: str, slow: int = 1) -> bytes:
    """slow: how much longer the naps are, for a real clock and a simulated core."""
    def wat(s: str) -> str:
        return s.replace("(i64.const 1000000)", f"(i64.const {1000000 * slow})")
    deep = name in DEEP
    prog = p3_cases.HEAD % (DEEP_IMPORTS if deep else IMPORTS) + p3_cases.SYNC % (DEEP if deep else CASES)[name]
    none = '(func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) unreachable)'
    assert prog.count(none) == 1
    # (the allocator's storage begins as 0 too, and is its own)
    prog = prog.replace(none, HEAP.replace(
        "SET", "(if (call $mine) (then unreachable)) (call $keep_mine (i32.const 9))" if deep else ""))
    with tempfile.TemporaryDirectory() as x:
        return _compose(Path(x), DEEP_WITS if deep else WITS, {"low": wat(LOW), "mid": wat(MID), "prog": prog}
                        if deep else {"lib": wat(LIB), "prog": wat(prog)})


def all_cases(slow: int = 1) -> dict[str, tuple[bytes, int | str, bytes, int]]:
    """As p3_cases.all_cases: p3c-NAME."""
    return p3_cases.all_cases(NAMES, lambda name: build(name, slow), "p3c")
