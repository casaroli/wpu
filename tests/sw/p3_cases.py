"""Hand-written WASI 0.3 programs (R3 step C) for the async canonical ABI's rules: each
logs what the built-ins give it and prints the log, or traps. Wasmtime is the judge
(test_wasi3.py). `build(name)` gives the component."""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
from pathlib import Path

WIT = {"w.wit": """package demo:a;
world prog {
  import wasi:cli/stdin@0.3.0;
  import wasi:cli/stdout@0.3.0;
  import wasi:clocks/monotonic-clock@0.3.0;
  export wasi:cli/run@0.3.0;
}
""", "deps/cli/cli.wit": """package wasi:cli@0.3.0;
interface types { enum error-code { io, illegal-byte-sequence, pipe } }
interface stdin {
  use types.{error-code};
  read-via-stream: func() -> tuple<stream<u8>, future<result<_, error-code>>>;
}
interface stdout {
  use types.{error-code};
  write-via-stream: func(data: stream<u8>) -> future<result<_, error-code>>;
}
interface run { run: async func() -> result; }
""", "deps/clocks/clocks.wit": """package wasi:clocks@0.3.0;
interface monotonic-clock {
  now: func() -> u64;
  wait-until: async func(when: u64);
  wait-for: async func(how-long: u64);
}
"""}

# $s: a stream<u8> as the type of stdout's parameter; $f: the future it returns
HEAD = """(module
  (import "wasi:cli/stdin@0.3.0" "read-via-stream" (func $stdin (param i32)))
  (import "wasi:cli/stdout@0.3.0" "write-via-stream" (func $stdout (param i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[stream-new-0]write-via-stream" (func $snew (result i64)))
  (import "wasi:cli/stdout@0.3.0" "[async-lower][stream-read-0]write-via-stream"
    (func $sread (param i32 i32 i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[async-lower][stream-write-0]write-via-stream"
    (func $swrite (param i32 i32 i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[stream-cancel-read-0]write-via-stream" (func $scr (param i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[stream-cancel-write-0]write-via-stream" (func $scw (param i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[stream-drop-readable-0]write-via-stream" (func $sdr (param i32)))
  (import "wasi:cli/stdout@0.3.0" "[stream-drop-writable-0]write-via-stream" (func $sdw (param i32)))
  (import "wasi:cli/stdout@0.3.0" "[future-new-1]write-via-stream" (func $fnew (result i64)))
  (import "wasi:cli/stdout@0.3.0" "[async-lower][future-read-1]write-via-stream"
    (func $fread (param i32 i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[async-lower][future-write-1]write-via-stream"
    (func $fwrite (param i32 i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[future-cancel-read-1]write-via-stream" (func $fcr (param i32) (result i32)))
  (import "wasi:cli/stdout@0.3.0" "[future-drop-readable-1]write-via-stream" (func $fdr (param i32)))
  (import "wasi:cli/stdout@0.3.0" "[future-drop-writable-1]write-via-stream" (func $fdw (param i32)))
  (import "wasi:clocks/monotonic-clock@0.3.0" "now" (func $now (result i64)))
  (import "wasi:clocks/monotonic-clock@0.3.0" "wait-for" (func $sleep (param i64)))
  (import "wasi:clocks/monotonic-clock@0.3.0" "[async-lower]wait-for" (func $later (param i64) (result i32)))
  (import "$root" "[waitable-set-new]" (func $new (result i32)))
  (import "$root" "[waitable-set-wait]" (func $wait (param i32 i32) (result i32)))
  (import "$root" "[waitable-set-poll]" (func $poll (param i32 i32) (result i32)))
  (import "$root" "[waitable-set-drop]" (func $drop (param i32)))
  (import "$root" "[waitable-join]" (func $join (param i32 i32)))
  (import "$root" "[subtask-drop]" (func $tdrop (param i32)))
  (import "$root" "[subtask-cancel]" (func $tcancel (param i32) (result i32)))
  (import "$root" "[context-get-0]" (func $cget (result i32)))
  (import "$root" "[context-set-0]" (func $cset (param i32)))
  %s
  (memory (export "memory") 1)
  (data (i32.const 1024) "abcdefghijklmnopqrstuvwxyz")
  (global $n (mut i32) (i32.const 4096))
  (global $r (mut i32) (i32.const 0)) (global $w (mut i32) (i32.const 0))
  (func (export "cabi_realloc") (param i32 i32 i32 i32) (result i32) unreachable)
  (func $log (param i32)
    (i32.store (global.get $n) (local.get 0)) (global.set $n (i32.add (global.get $n) (i32.const 4))))
  (func $logev (param i32)                  ;; an event: its code and payload (not the handle)
    (call $log (local.get 0)) (call $log (i32.load (i32.const 20))))
  (func $pair (param i64)
    (global.set $r (i32.wrap_i64 (local.get 0)))
    (global.set $w (i32.wrap_i64 (i64.shr_u (local.get 0) (i64.const 32)))))
  (func $block (param i32 i32) (result i32) ;; a copy's result, waited for if it blocks
    (local $s i32)
    (if (i32.ne (local.get 1) (i32.const -1)) (then (return (local.get 1))))
    (local.set $s (call $new)) (call $join (local.get 0) (local.get $s))
    (drop (call $wait (local.get $s) (i32.const 16)))
    (call $join (local.get 0) (i32.const 0)) (call $drop (local.get $s))
    (i32.load (i32.const 20)))
  (func $print                              ;; the log, to stdout
    (local $f i32) (local $at i32) (local $k i32)
    (call $pair (call $snew))
    (local.set $f (call $stdout (global.get $r)))
    (local.set $at (i32.const 4096))
    (loop $l
      (local.set $k (call $block (global.get $w) (call $swrite (global.get $w) (local.get $at)
        (i32.sub (global.get $n) (local.get $at)))))
      (local.set $at (i32.add (local.get $at) (i32.shr_u (local.get $k) (i32.const 4))))
      (br_if $l (i32.lt_u (local.get $at) (global.get $n))))
    (call $sdw (global.get $w))
    (drop (call $block (local.get $f) (call $fread (local.get $f) (i32.const 32))))
    (call $fdr (local.get $f)))
"""
SYNC = """  (func (export "wasi:cli/run@0.3.0#run") (result i32) (local $a i32) (local $b i32) (local $s i32) (local $t i32)
%s
    (call $print) (i32.const 0)))"""
STREAM = "(call $pair (call $snew)) (local.set $a (global.get $r)) (local.set $b (global.get $w))\n"
FUTURE = STREAM.replace("$snew", "$fnew")
BOTH = "(local.set $s (call $new)) (call $join (local.get $a) (local.get $s))" \
       " (call $join (local.get $b) (local.get $s))\n"
INSET = "(local.set $s (call $new)) (call $join (local.get $b) (local.get $s))\n"
WRITE = "(call $log (call $swrite (local.get $b) (i32.const 1024) (i32.const %d)))\n"
READ = "(call $log (call $sread (local.get $a) (i32.const 2048) (i32.const %d)))\n"
EVENT = "(call $logev (call $wait (local.get $s) (i32.const 16)))\n"
DATA = "(call $log (i32.load (i32.const 2048))) (call $log (i32.load (i32.const 2052)))\n"

CASES: dict[str, str] = {
    # a write that two reads take, then its event with all of it
    "partial": STREAM + INSET + WRITE % 8 + READ % 3 + READ % 9 + DATA + EVENT,
    # the event is taken in the middle: what is left of the write is given up
    "middle": STREAM + BOTH + WRITE % 8 + READ % 3 + EVENT + DATA + READ % 2 + WRITE % 5 + EVENT,
    # the reader first
    "reader": STREAM + "(local.set $s (call $new)) (call $join (local.get $a) (local.get $s))\n"
              + READ % 4 + WRITE % 2 + WRITE % 9 + EVENT + DATA,
    # copies of nothing
    "empty": STREAM + BOTH + WRITE % 0 + READ % 0 + EVENT + WRITE % 0 + WRITE % 3 + EVENT + READ % 5 + EVENT + DATA,
    "empty-read": STREAM + BOTH + READ % 0 + WRITE % 4 + EVENT + READ % 0 + READ % 2 + EVENT + DATA,
    "empty-both": STREAM + BOTH + READ % 0 + WRITE % 0 + WRITE % 4 + EVENT + READ % 9 + EVENT + DATA,
    # the other end goes: before, during, after a copy; idle in a set
    "gone-idle": STREAM + INSET + "(call $sdr (local.get $a))\n" + EVENT,
    "gone-write": STREAM + INSET + WRITE % 4 + "(call $sdr (local.get $a))\n" + EVENT,
    "gone-partial": STREAM + INSET + WRITE % 4 + READ % 1 + "(call $sdr (local.get $a))\n" + EVENT,
    "gone-read": STREAM + "(call $sdw (local.get $b))\n" + READ % 4,
    "gone-again": STREAM + "(call $sdw (local.get $b))\n" + READ % 4 + READ % 4,          # traps: it is done
    "cancel": STREAM + WRITE % 4 + "(call $log (call $scw (local.get $b)))\n" + READ % 4
              + "(call $log (call $scr (local.get $a)))\n" + WRITE % 2 + READ % 2,
    "cancel-late": STREAM + WRITE % 4 + READ % 1 + "(call $log (call $scw (local.get $b)))\n",
    "cancel-idle": STREAM + "(call $log (call $scw (local.get $b)))\n",                    # traps
    "drop-busy": STREAM + WRITE % 4 + "(call $sdw (local.get $b))\n",                      # traps
    "write-busy": STREAM + WRITE % 4 + WRITE % 4,                                          # traps
    "bad-end": STREAM + "(call $sdw (local.get $a))\n",                                    # traps
    "bad-buffer": STREAM + "(drop (call $swrite (local.get $b) (i32.const 65530) (i32.const 7)))\n",   # traps
    "given-busy": STREAM + READ % 4 + "(drop (call $stdout (local.get $a)))\n",            # traps
    # futures; a value that is not a number may not go to the same component (traps)
    "future": FUTURE + "(i32.store8 (i32.const 1024) (i32.const 1)) (i32.store8 (i32.const 1025) (i32.const 2))\n"
              + INSET + """(call $log (call $fwrite (local.get $b) (i32.const 1024)))
              (i32.store (i32.const 2048) (i32.const 0)) (call $log (call $fread (local.get $a) (i32.const 2048)))
              (call $log (i32.load16_u (i32.const 2048)))\n""" + EVENT
              + "(call $fdw (local.get $b)) (call $fdr (local.get $a))\n",
    "future-gone": FUTURE + INSET + "(call $log (call $fwrite (local.get $b) (i32.const 1024)))\n"
                   "(call $fdr (local.get $a))\n" + EVENT + "(call $fdw (local.get $b))\n",
    "future-cancel": FUTURE + "(call $log (call $fread (local.get $a) (i32.const 2048)))\n"
                     "(call $log (call $fcr (local.get $a))) (call $fdr (local.get $a))\n",
    "future-unwritten": FUTURE + "(call $fdw (local.get $b))\n",                           # traps
    # waitable sets
    "poll": STREAM + INSET + "(call $logev (call $poll (local.get $s) (i32.const 16)))\n" + WRITE % 4
            + "(call $logev (call $poll (local.get $s) (i32.const 16)))\n" + READ % 4
            + "(call $logev (call $poll (local.get $s) (i32.const 16)))\n",
    "set-full": STREAM + INSET + "(call $drop (local.get $s))\n",                          # traps
    "set-bad": STREAM + "(drop (call $wait (local.get $a) (i32.const 16)))\n",             # traps
    "set-area": "(local.set $s (call $new)) (drop (call $poll (local.get $s) (i32.const 18)))\n",      # traps
    "set-never": STREAM + INSET + EVENT,                                                   # traps: nothing can come
    # calls: one timer waited for, two in the order they are due, one cancelled
    "timer": """(local.set $t (call $later (i64.const 3000000))) (call $log (i32.and (local.get $t) (i32.const 15)))
      (local.set $t (i32.shr_u (local.get $t) (i32.const 4)))
      (local.set $s (call $new)) (call $join (local.get $t) (local.get $s))\n""" + EVENT + "(call $tdrop (local.get $t))\n",
    "timers": """(local.set $s (call $new))
      (local.set $a (i32.shr_u (call $later (i64.const 500000000)) (i32.const 4))) (call $join (local.get $a) (local.get $s))
      (local.set $b (i32.shr_u (call $later (i64.const 10000000)) (i32.const 4))) (call $join (local.get $b) (local.get $s))
      (drop (call $wait (local.get $s) (i32.const 16))) (call $log (i32.eq (i32.load (i32.const 16)) (local.get $b)))
      (drop (call $wait (local.get $s) (i32.const 16))) (call $log (i32.eq (i32.load (i32.const 16)) (local.get $a)))
      (call $tdrop (local.get $a)) (call $tdrop (local.get $b)) (call $drop (local.get $s))\n""",
    "timer-cancel": """(local.set $t (i32.shr_u (call $later (i64.const 9000000000)) (i32.const 4)))
      (call $log (call $tcancel (local.get $t))) (call $tdrop (local.get $t))\n""",
    "timer-dropped": "(call $tdrop (i32.shr_u (call $later (i64.const 9000000000)) (i32.const 4)))\n",   # traps
    "sleep": """(call $sleep (i64.const 2000000)) (call $log (i32.const 7))\n""",
    # stdin's stream given to stdout as it is: how each went
    "passed-on": """(call $stdin (i32.const 64)) (local.set $t (call $stdout (i32.load (i32.const 64))))
      (call $log (call $block (local.get $t) (call $fread (local.get $t) (i32.const 32)))) (call $log (i32.load8_u (i32.const 32)))
      (local.set $a (i32.load (i32.const 68)))
      (call $log (call $block (local.get $a) (call $fread (local.get $a) (i32.const 32)))) (call $log (i32.load8_u (i32.const 32)))
      (call $fdr (local.get $t)) (call $fdr (local.get $a))\n""",
    # ... and dropped after a read of a little of it
    "stdin-dropped": """(call $stdin (i32.const 64)) (local.set $a (i32.load (i32.const 64)))
      (call $log (call $block (local.get $a) (call $sread (local.get $a) (i32.const 2048) (i32.const 3))))
      (call $sdr (local.get $a)) (local.set $a (i32.load (i32.const 68)))
      (call $log (call $block (local.get $a) (call $fread (local.get $a) (i32.const 32)))) (call $log (i32.load8_u (i32.const 32)))
      (call $fdr (local.get $a))\n""" + DATA,
    # the task's storage
    "context": "(call $log (call $cget)) (call $cset (i32.const 77)) (call $log (call $cget))\n",
}

# run lifted async: `start` gives the first callback code, `back` the ones after
TASK = """(import "[export]wasi:cli/run@0.3.0" "[task-return]run" (func $return (param i32)))
  (import "[export]$root" "[task-cancel]" (func $cancelled))
  (import "$root" "[thread-yield]" (func $yield (result i32)))"""
ASYNC = """  (global $s (mut i32) (i32.const 0)) (global $k (mut i32) (i32.const 0))
  (func $timer (call $join (i32.shr_u (call $later (i64.const 2000000)) (i32.const 4)) (global.get $s)))
  (func (export "[async-lift]wasi:cli/run@0.3.0#run") (result i32) %s)
  (func (export "[callback][async-lift]wasi:cli/run@0.3.0#run") (param i32 i32 i32) (result i32) %s))"""
WAITING = "(i32.or (i32.const 2) (i32.shl (global.get $s) (i32.const 4)))"
TASKS: dict[str, tuple[str, str]] = {
    "task-exit": ("(call $log (i32.const 5)) (call $print) (call $return (i32.const 0)) (i32.const 0)", "unreachable"),
    "task-err": ("(call $return (i32.const 1)) (i32.const 0)", "unreachable"),
    "task-yield": ("(i32.const 1)", """(call $log (local.get 0)) (global.set $k (i32.add (global.get $k) (i32.const 1)))
      (if (i32.lt_u (global.get $k) (i32.const 3)) (then (return (i32.const 1))))
      (drop (call $yield)) (call $print) (call $return (i32.const 0)) (i32.const 0)"""),
    "task-wait": (f"(global.set $s (call $new)) (call $timer) {WAITING}", f"""
      (call $log (local.get 0)) (call $log (local.get 2)) (call $tdrop (local.get 1))
      (global.set $k (i32.add (global.get $k) (i32.const 1)))
      (if (i32.lt_u (global.get $k) (i32.const 3)) (then (call $timer) (return {WAITING})))
      (call $print) (call $return (i32.const 0)) (i32.const 0)"""),
    "task-early": ("(call $return (i32.const 0)) (i32.const 1)",       # goes on after it returned
                   "(call $log (local.get 0)) (call $print) (i32.const 0)"),
    "task-none": ("(i32.const 0)", "unreachable"),                                         # traps
    "task-twice": ("(call $return (i32.const 0)) (call $return (i32.const 0)) (i32.const 0)", "unreachable"),  # traps
    "task-code": ("(i32.const 3)", "unreachable"),                                         # traps
}
NAMES = [*CASES, *TASKS]
# A signal cancels the program's task (D-102): each prints a line, then waits for ever, and
# is told by an event (6). Wasmtime's command line has no such thing: no case of NAMES.
READY = f"(global.set $s (call $new)) (call $log (i32.const 1)) (call $print) {WAITING}"
SIGNALS: dict[str, tuple[str, str]] = {
    "sig-cancel": (READY, "(call $log (local.get 0)) (call $print) (call $cancelled) (i32.const 0)"),
    "sig-return": (READY, "(call $log (local.get 0)) (call $print) (call $return (i32.const 0)) (i32.const 0)"),
    # says goodbye for a while first, waiting again
    "sig-later": (READY, f"""(call $log (local.get 0))
      (if (i32.eq (local.get 0) (i32.const 6)) (then (call $timer) (return {WAITING})))
      (call $tdrop (local.get 1)) (call $print) (call $cancelled) (i32.const 0)"""),
    # takes no notice, and is never done: a second signal ends it (the board's case only)
    "sig-deaf": (READY, f"""(if (i32.eq (local.get 0) (i32.const 1)) (then (call $tdrop (local.get 1))))
      (call $timer) {WAITING}"""),
    "sig-unasked": ("(call $cancelled) (i32.const 0)", "unreachable"),               # traps
}
# Where the manager differs from Wasmtime 52, on purpose: a wait that nothing can end
# traps (Wasmtime waits for ever), and a task that goes on after it returned runs to
# its end (Wasmtime's command line stops at the return, and loses what it still prints).
TRAPS_HERE = ("set-never",)
RUNS_ON = ("task-early",)


class Clock:
    """For `wasi3.time`: it stands still while programs run and jumps when they sleep, so
    which timer comes first does not depend on how fast the machine, or a simulation, is."""

    def __init__(self):
        self.ns = 10 ** 9

    def monotonic_ns(self) -> int:
        return self.ns

    def sleep(self, s: float) -> None:
        self.ns += round(s * 1e9)


@contextlib.contextmanager
def own_clock():
    """The Python managers' WASI on a `Clock`."""
    from wpu import wasi2, wasi3
    was = wasi2.time, wasi3.time
    try:
        wasi2.time = wasi3.time = Clock()
        yield
    finally:
        wasi2.time, wasi3.time = was


def all_cases(names=None, make=None, tag: str = "p3") -> dict[str, tuple[bytes, int | str, bytes, int]]:
    """Every case as compose_cases.all_cases gives them: TAG-NAME: the component, how it
    ends on the model (a status or a trap's name), what it prints, 0."""
    from wpu import compose
    from wpu.model import TrapError
    from wpu.wasi2 import AbiTrap, Wasi2
    out = {}
    for name in names or NAMES:
        data, said = (make or build)(name), []
        try:
            with own_clock():
                end = compose.model(data, Wasi2(stdout=said.append)).run()
        except TrapError as e:
            end = e.code.name
        except AbiTrap:
            end = "UNREACHABLE"
        out[f"{tag}-{name}"] = data, end, b"".join(said), 0
    return out


def build(name: str) -> bytes:
    src = HEAD % TASK + ASYNC % (TASKS | SIGNALS)[name] if name in TASKS or name in SIGNALS else HEAD % "" + SYNC % CASES[name]
    with tempfile.TemporaryDirectory() as x:
        d = Path(x)
        for f, text in WIT.items():
            (d / "wit" / f).parent.mkdir(parents=True, exist_ok=True)
            (d / "wit" / f).write_text(text)
        (d / "m.wat").write_text(src)
        for cmd in (["embed", "wit", "--world", "prog", "m.wat", "-o", "e.wasm"], ["new", "e.wasm", "-o", "c.wasm"]):
            r = subprocess.run(["wasm-tools", "component", *cmd], cwd=d, capture_output=True, text=True)
            assert r.returncode == 0, f"{name}: {r.stderr}"
        return (d / "c.wasm").read_bytes()
