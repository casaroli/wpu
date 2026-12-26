"""Threaded programs for the daemon (R2 phase 3): each runs whole through wpu-run and
says how it went in its exit status (0: every check passed), since the daemon's
client sees nothing else. The simulation (tests/rtl/test_mgr.py, `daemon_threads`)
and the board (tools/board/daemon_check.py) run them; tests/sw/test_threads.py checks
them on the Python model first.

    PROGRAMS: name -> (WAT, exit status, text the client's stderr holds, or "")
"""

from __future__ import annotations

from pathlib import Path

SPAWN = '(import "wasi" "thread-spawn" (func $spawn (param i32) (result i32)))'
EXIT = '(import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))'

# Three threads wait without a timeout on [0], arriving in the reverse of the order
# they were spawned in; main wakes them one notify at a time. Each wait returns 0,
# and each thread gets a different place in the wake order ([32..]: 0, 1, 2 in some
# order: waits the manager keeps, parked, wake after the core's own).
WAKE = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (local $r i32)
    (block $go (loop $l
      (br_if $go (i32.eq (i32.atomic.load (i32.const 4)) (i32.sub (i32.const 2) (local.get $i))))
      (br $l)))
    (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1)))
    (local.set $r (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))
    (i32.store (i32.add (i32.const 16) (i32.shl (local.get $i) (i32.const 2))) (local.get $r))
    (i32.store (i32.add (i32.const 32) (i32.shl (local.get $i) (i32.const 2)))
               (i32.atomic.rmw.add (i32.const 8) (i32.const 1)))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1))))
  (func (export "_start")
    (local $woken i32) (local $a i32) (local $b i32) (local $c i32)
    (drop (call $spawn (i32.const 0)))
    (drop (call $spawn (i32.const 1)))
    (drop (call $spawn (i32.const 2)))
    (block $done (loop $l
      (local.set $woken (i32.add (local.get $woken)
                                 (memory.atomic.notify (i32.const 0) (i32.const 1))))
      (br_if $done (i32.eq (local.get $woken) (i32.const 3)))
      (br $l)))
    (block $all (loop $l
      (br_if $all (i32.eq (i32.atomic.load (i32.const 12)) (i32.const 3)))
      (br $l)))
    (local.set $a (i32.load (i32.const 32)))
    (local.set $b (i32.load (i32.const 36)))
    (local.set $c (i32.load (i32.const 40)))
    (call $exit (i32.or
      (i32.ne (i32.or (i32.or (i32.load (i32.const 16)) (i32.load (i32.const 20)))
                      (i32.load (i32.const 24))) (i32.const 0))
      (i32.shl (i32.or (i32.or (i32.or (i32.eq (local.get $a) (local.get $b))
                                       (i32.eq (local.get $b) (local.get $c)))
                               (i32.eq (local.get $a) (local.get $c)))
                       (i32.gt_u (i32.or (i32.or (local.get $a) (local.get $b)) (local.get $c))
                                 (i32.const 3)))
               (i32.const 1)))))
)
"""

# One thread, timed waits: 1 ms (times out: 2), not equal (1), timeout 0 (2).
TIMED = f"""
(module
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "_start")
    (local $x i32) (local $y i32) (local $z i32)
    (local.set $x (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const 1000000)))
    (local.set $y (memory.atomic.wait64 (i32.const 8) (i64.const 1) (i64.const -1)))
    (local.set $z (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const 0)))
    (call $exit (i32.or (i32.or (i32.ne (local.get $x) (i32.const 2))
                                (i32.shl (i32.ne (local.get $y) (i32.const 1)) (i32.const 1)))
                        (i32.shl (i32.ne (local.get $z) (i32.const 2)) (i32.const 2)))))
)
"""

# Thread 0 waits with a long timeout (the manager keeps it), thread 1 without one;
# main notifies until both are woken: 2 woken, both waits return 0.
TIMED_NOTIFY = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (block $go (loop $l
      (br_if $go (i32.eq (i32.atomic.load (i32.const 4)) (local.get $i)))
      (br $l)))
    (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1)))
    (i32.store (i32.add (i32.const 16) (i32.shl (local.get $i) (i32.const 2)))
      (memory.atomic.wait32 (i32.const 0) (i32.const 0)
        (select (i64.const 1000000000000) (i64.const -1) (i32.eqz (local.get $i)))))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1))))
  (func (export "_start")
    (local $woken i32)
    (drop (call $spawn (i32.const 0)))
    (drop (call $spawn (i32.const 1)))
    (block $a (loop $l
      (br_if $a (i32.eq (i32.atomic.load (i32.const 4)) (i32.const 2)))
      (br $l)))
    (block $done (loop $l
      (local.set $woken (i32.add (local.get $woken)
                                 (memory.atomic.notify (i32.const 0) (i32.const 2))))
      (br_if $done (i32.ge_u (local.get $woken) (i32.const 2)))
      (br $l)))
    (block $all (loop $l
      (br_if $all (i32.eq (i32.atomic.load (i32.const 12)) (i32.const 2)))
      (br $l)))
    (call $exit (i32.or (i32.ne (local.get $woken) (i32.const 2))
                        (i32.shl (i32.ne (i32.or (i32.load (i32.const 16)) (i32.load (i32.const 20)))
                                         (i32.const 0)) (i32.const 1)))))
)
"""

# Two threads spin on memory.size while main grows the memory; then each stores
# into the new page.
GROW = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 4 shared)
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (block $go (loop $l
      (br_if $go (i32.ge_u (memory.size) (i32.const 2)))
      (drop (i32.atomic.rmw.add (i32.const 0) (i32.const 1)))
      (br $l)))
    (i32.atomic.store (i32.add (i32.const 65536) (i32.shl (local.get $i) (i32.const 2)))
                      (i32.add (local.get $i) (i32.const 100)))
    (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1))))
  (func (export "_start")
    (drop (call $spawn (i32.const 0)))
    (drop (call $spawn (i32.const 1)))
    (block $b (loop $l
      (br_if $b (i32.ge_u (i32.atomic.load (i32.const 0)) (i32.const 50)))
      (br $l)))
    (drop (memory.grow (i32.const 1)))
    (block $d (loop $l
      (br_if $d (i32.eq (i32.atomic.load (i32.const 4)) (i32.const 2)))
      (br $l)))
    (call $exit (i32.or (i32.or (i32.ne (memory.size) (i32.const 2))
                                (i32.shl (i32.ne (i32.load (i32.const 65536)) (i32.const 100)) (i32.const 1)))
                        (i32.shl (i32.ne (i32.load (i32.const 65540)) (i32.const 101)) (i32.const 2)))))
)
"""

# Spawn until thread-spawn fails (the limit, MAX_THREADS - 1 = 31 threads), all of
# them waiting on [8] without a timeout (parked: more threads than contexts); main
# sets [8] and wakes them all with one notify, then waits for each to be done.
# Exit status: the number of threads less 31.
MANY = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param i32 i32)
    (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1)))
    (block $go (loop $l
      (br_if $go (i32.atomic.load (i32.const 8)))
      (drop (memory.atomic.wait32 (i32.const 8) (i32.const 0) (i64.const -1)))
      (br $l)))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1)))
    (drop (memory.atomic.notify (i32.const 12) (i32.const 1))))
  (func (export "_start")
    (local $n i32) (local $v i32)
    (block $full (loop $l
      (br_if $full (i32.lt_s (call $spawn (i32.const 0)) (i32.const 0)))
      (local.set $n (i32.add (local.get $n) (i32.const 1)))
      (br $l)))
    (block $a (loop $l
      (br_if $a (i32.eq (i32.atomic.load (i32.const 4)) (local.get $n)))
      (br $l)))
    (i32.atomic.store (i32.const 8) (i32.const 1))
    (drop (memory.atomic.notify (i32.const 8) (i32.const -1)))
    (block $d (loop $l
      (local.set $v (i32.atomic.load (i32.const 12)))
      (br_if $d (i32.eq (local.get $v) (local.get $n)))
      (drop (memory.atomic.wait32 (i32.const 12) (local.get $v) (i64.const -1)))
      (br $l)))
    (call $exit (i32.sub (local.get $n) (i32.const 31))))
)
"""

# A thread exits (7) while main waits for ever: the program ends with 7.
EXIT_THREAD = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param i32 i32) (call $exit (i32.const 7)))
  (func (export "_start")
    (drop (call $spawn (i32.const 0)))
    (drop (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))
    (call $exit (i32.const 1)))
)
"""

# A thread traps while main spins: the program ends in the trap.
TRAP_THREAD = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param i32 i32) unreachable)
  (func (export "_start")
    (drop (call $spawn (i32.const 0)))
    (loop $l (br $l)))
)
"""

# Main waits for good on [0] while two threads want the one context left (on two
# contexts): the manager parks main's wait, its address in the notify filter (D-085),
# to run the second thread, which ends the program (7) while the first spins. Main's
# wait is still kept then: the program's end gives its address back to the filter,
# which other programs share (the daemon says at idle if entries are left).
EXIT_PARKED = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (if (local.get $i) (then (call $exit (i32.const 7))))
    (loop $l (br $l)))
  (func (export "_start")
    (drop (call $spawn (i32.const 0)))
    (drop (call $spawn (i32.const 1)))
    (drop (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))
    (call $exit (i32.const 1)))
)
"""

# _start returns while a thread spins: the program ends (0), the thread with it.
RETURN = f"""
(module
  {SPAWN}
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param i32 i32)
    (drop (i32.atomic.rmw.add (i32.const 0) (i32.const 1)))
    (loop $l (br $l)))
  (func (export "_start")
    (drop (call $spawn (i32.const 0)))
    (block $b (loop $l (br_if $b (i32.atomic.load (i32.const 0))) (br $l))))
)
"""

# Four threads (main is one) share what a mutex guards, long enough to be put on two cores (R4 step E):
# a counter with plain loads and stores; a time that the host writes into memory (a line that a cache
# kept from before would show an older one than the last thread saw); a page that one of
# them adds and the others then use. Each also counts with an atomic. Exit: 0, or what went wrong.
SHARE = f"""
(module
  {SPAWN}
  {EXIT}
  (import "wasi_snapshot_preview1" "clock_time_get" (func $clock (param i32 i64 i32) (result i32)))
  (memory (export "memory") 1 2 shared)
  ;; [0] the mutex (0, 1 locked, 2 with waiters), [4] counter, [8] atomic counter, [12] done, [16] wrong,
  ;; [64] the host's time, [128] the last one seen, [192] the new page, once it is there
  (func $lock
    (if (i32.atomic.rmw.cmpxchg (i32.const 0) (i32.const 0) (i32.const 1)) (then
      (block $got (loop $l
        (br_if $got (i32.eqz (i32.atomic.rmw.xchg (i32.const 0) (i32.const 2))))
        (drop (memory.atomic.wait32 (i32.const 0) (i32.const 2) (i64.const -1)))
        (br $l))))))
  (func $unlock
    (if (i32.eq (i32.atomic.rmw.xchg (i32.const 0) (i32.const 0)) (i32.const 2)) (then
      (drop (memory.atomic.notify (i32.const 0) (i32.const 1))))))
  (func $bad (param $bit i32) (drop (i32.atomic.rmw.or (i32.const 16) (local.get $bit))))
  (func $work (param $i i32)
    (local $n i32) (local $k i32) (local $t i64)
    (loop $round
      (local.set $k (i32.const 40))                              ;; work of its own
      (loop $own (br_if $own (local.tee $k (i32.sub (local.get $k) (i32.const 1)))))
      (drop (i32.atomic.rmw.add (i32.const 8) (i32.const 1)))
      (call $lock)
      (i32.store (i32.const 4) (i32.add (i32.load (i32.const 4)) (i32.const 1)))
      (if (i32.eqz (i32.and (local.get $n) (i32.const 15))) (then
        (if (call $clock (i32.const 1) (i64.const 0) (i32.const 64)) (then (call $bad (i32.const 2))))
        (local.set $t (i64.load (i32.const 64)))
        (if (i64.lt_u (local.get $t) (i64.load (i32.const 128))) (then (call $bad (i32.const 4))))
        (i64.store (i32.const 128) (local.get $t))))
      (if (i32.and (i32.eq (local.get $i) (i32.const 2)) (i32.eq (local.get $n) (i32.const 100))) (then
        (if (i32.eq (memory.grow (i32.const 1)) (i32.const 1)) (then (i32.store (i32.const 192) (i32.const 65536)))
          (else (call $bad (i32.const 8))))))
      (if (i32.load (i32.const 192)) (then                       ;; the new page counts too
        (i32.store offset=4 (i32.load (i32.const 192)) (i32.add (i32.load offset=4 (i32.load (i32.const 192))) (i32.const 1)))
        (i32.store offset=8 (i32.load (i32.const 192)) (i32.add (i32.load offset=8 (i32.load (i32.const 192))) (i32.const 2)))
        (if (i32.ne (i32.mul (i32.load offset=65540 (i32.const 0)) (i32.const 2)) (i32.load offset=65544 (i32.const 0)))
          (then (call $bad (i32.const 16))))))
      (call $unlock)
      (br_if $round (i32.lt_u (local.tee $n (i32.add (local.get $n) (i32.const 1))) (i32.const 300))))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1)))
    (drop (memory.atomic.notify (i32.const 12) (i32.const 1))))
  (func (export "wasi_thread_start") (param i32) (param $i i32) (call $work (local.get $i)))
  (func (export "_start") (local $v i32)
    (drop (call $spawn (i32.const 1)))
    (drop (call $spawn (i32.const 2)))
    (drop (call $spawn (i32.const 3)))
    (call $work (i32.const 0))
    (block $all (loop $l
      (local.set $v (i32.atomic.load (i32.const 12)))
      (br_if $all (i32.eq (local.get $v) (i32.const 4)))
      (drop (memory.atomic.wait32 (i32.const 12) (local.get $v) (i64.const -1)))
      (br $l)))
    (if (i32.or (i32.ne (i32.load (i32.const 4)) (i32.const 1200)) (i32.ne (i32.load (i32.const 8)) (i32.const 1200)))
      (then (call $bad (i32.const 1))))
    (call $exit (i32.load (i32.const 16))))
)
"""

# Twenty threads wait on an address each: more than the notify filters hold, so every
# notify of the program goes to the manager. Seven others and main then notify an address
# where nobody waits, over and over: more threads than contexts, each stopped for the
# manager nearly all the time. They must still give their contexts back, or the last
# thread, whose store ends it, never runs. (NOTIFY_FOREVER: the same without an end, for
# tools/board/signals.py: how soon it makes room, and how soon it ends when killed.)
SPIN_NOTIFY = f"""
(module
  {SPAWN}
  {EXIT}
  (memory (export "memory") 1 1 shared)
  (func $spin
    (block $go (loop $l
      (br_if $go (i32.atomic.load (i32.const 8)))
      (drop (memory.atomic.notify (i32.const 512) (i32.const 1)))
      (br $l))))
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (if (i32.lt_u (local.get $i) (i32.const 20))
      (then
        (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1)))
        (drop (memory.atomic.wait32 (i32.add (i32.const 64) (i32.shl (local.get $i) (i32.const 3)))
                                    (i32.const 0) (i64.const -1)))
        (call $exit (i32.const 1))))
    (if (i32.eq (local.get $i) (i32.const 27))
      (then (i32.atomic.store (i32.const 8) (i32.const 1)))
      (else (call $spin)))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1))))
  (func (export "_start")
    (local $i i32)
    (loop $l
      (if (i32.lt_s (call $spawn (local.get $i)) (i32.const 0)) (then (call $exit (i32.const 2))))
      (local.set $i (i32.add (local.get $i) (i32.const 1)))
      (if (i32.eq (local.get $i) (i32.const 20))
        (then (block $all (loop $w
          (br_if $all (i32.eq (i32.atomic.load (i32.const 4)) (i32.const 20)))
          (br $w)))))
      (br_if $l (i32.lt_u (local.get $i) (i32.const 28))))
    (call $spin)
    (block $d (loop $l
      (br_if $d (i32.eq (i32.atomic.load (i32.const 12)) (i32.const 8)))
      (br $l)))
    (call $exit (i32.const 0)))
)
"""

_ENDS = "(i32.atomic.store (i32.const 8) (i32.const 1))"
assert _ENDS in SPIN_NOTIFY
NOTIFY_FOREVER = SPIN_NOTIFY.replace(_ENDS, "(call $spin)")

PROGRAMS: dict[str, tuple[str, int, str]] = {
    "t_wake": (WAKE, 0, ""),
    "t_timed": (TIMED, 0, ""),
    "t_timed_notify": (TIMED_NOTIFY, 0, ""),
    "t_grow": (GROW, 0, ""),
    "t_many": (MANY, 0, ""),
    "t_exit": (EXIT_THREAD, 7, ""),
    "t_exit_parked": (EXIT_PARKED, 7, ""),
    "t_trap": (TRAP_THREAD, 128, "UNREACHABLE"),
    "t_return": (RETURN, 0, ""),
    "t_share": (SHARE, 0, ""),
    "t_spin_notify": (SPIN_NOTIFY, 0, ""),
}


def write(d: Path) -> dict[str, Path]:
    """Each program as d/NAME.wasm; returns their paths."""
    import wasmtime
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, (wat, _, _) in PROGRAMS.items():
        p = d / f"{name}.wasm"
        b = wasmtime.wat2wasm(wat)
        if not p.exists() or p.read_bytes() != b:
            p.write_bytes(b)
        out[name] = p
    return out
