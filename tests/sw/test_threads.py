"""Threads on the reference model (R2, D-074..D-077): wait/notify semantics, the
scheduler, and unmodified threaded C and Rust programs (wasm32-wasip1-threads).

The atomic instructions themselves are covered by the threads spec tests
(build/spec/json/threads-*, tests/sw/test_spec.py)."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import wasmtime

from wpu.convert import convert
from wpu.isa import Trap
from wpu.model import TrapError
from wpu.threads import Deadlock, Threads
from wpu.wasi import Wasi

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daemon_threads import PROGRAMS as DAEMON_PROGRAMS  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
WASI_SDK = Path("/opt/wasi-sdk")
PAGE = 65536


def _threads(wat: str, **kw) -> Threads:
    img = convert(wasmtime.wat2wasm(wat))
    return Threads(img, Wasi(args=["t"]), **kw)


def _u32s(th: Threads, addr: int, n: int) -> list[int]:
    return [int.from_bytes(th.memory[addr + 4 * i:addr + 4 * i + 4], "little")
            for i in range(n)]


# Three threads wait on address 0, in the reverse of the order they were spawned in
# (so the order of waiting is not the order of their contexts); main wakes them one
# notify at a time. Memory: [0] the futex word, [4] threads that arrived, [8] wake
# counter, [12] done, [16..] each thread's wait result, [32..] the order it was woken.
WAKE = """
(module
  (import "wasi" "thread-spawn" (func $spawn (param i32) (result i32)))
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param $tid i32) (param $i i32)
    (local $r i32)
    ;; arrive, in reverse order: thread i waits until 2 - i threads have arrived
    (block $go (loop $l
      (br_if $go (i32.eq (i32.atomic.load (i32.const 4)) (i32.sub (i32.const 2) (local.get $i))))
      (br $l)))
    (drop (i32.atomic.rmw.add (i32.const 4) (i32.const 1)))
    (local.set $r (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))
    (i32.store (i32.add (i32.const 16) (i32.shl (local.get $i) (i32.const 2))) (local.get $r))
    (i32.store (i32.add (i32.const 32) (i32.shl (local.get $i) (i32.const 2)))
               (i32.atomic.rmw.add (i32.const 8) (i32.const 1)))
    (drop (i32.atomic.rmw.add (i32.const 12) (i32.const 1))))         ;; done
  (func (export "_start")
    (local $woken i32) (local $n i32)
    (drop (call $spawn (i32.const 0)))
    (drop (call $spawn (i32.const 1)))
    (drop (call $spawn (i32.const 2)))
    ;; all three wait before the first notify, or there is no order to keep: they have
    ;; arrived, then time for the last one's few instructions up to its wait
    (block $here (loop $l
      (br_if $here (i32.eq (i32.atomic.load (i32.const 4)) (i32.const 3)))
      (br $l)))
    (local.set $n (i32.const 400))
    (loop $l (br_if $l (local.tee $n (i32.sub (local.get $n) (i32.const 1)))))
    (block $done (loop $l
      (local.set $woken (i32.add (local.get $woken)
                                 (memory.atomic.notify (i32.const 0) (i32.const 1))))
      ;; it takes its number before the next one is woken (two awake may run in any order)
      (block $took (loop $m
        (br_if $took (i32.eq (i32.atomic.load (i32.const 8)) (local.get $woken)))
        (br $m)))
      (br_if $done (i32.eq (local.get $woken) (i32.const 3)))
      (br $l)))
    ;; wait until every thread has recorded its result
    (block $all (loop $l
      (br_if $all (i32.eq (i32.atomic.load (i32.const 12)) (i32.const 3)))
      (br $l))))
)
"""


def test_wait_notify_wakes_oldest_first():
    th = _threads(WAKE, quantum=16)
    assert th.run() == 0
    assert _u32s(th, 16, 3) == [0, 0, 0]          # every wait returned "ok"
    assert _u32s(th, 32, 3) == [2, 1, 0]          # woken in the order they waited
    assert th.waits == 3 and th.woken == 3


TIMED = """
(module
  (memory (export "memory") 1 1 shared)
  (func (export "_start")
    (i32.store (i32.const 16) (memory.atomic.wait32 (i32.const 0) (i32.const 0)
                                                    (i64.const 1000000)))     ;; 1 ms
    (i32.store (i32.const 20) (memory.atomic.wait64 (i32.const 8) (i64.const 1)
                                                    (i64.const -1)))          ;; not equal
    (i32.store (i32.const 24) (memory.atomic.wait32 (i32.const 0) (i32.const 0)
                                                    (i64.const 0))))          ;; no wait
)
"""


def test_wait_results():
    th = _threads(TIMED)
    assert th.run() == 0
    assert _u32s(th, 16, 3) == [2, 1, 2]           # timed out, not-equal, timed out
    assert th.timeouts == 1


def test_deadlock_is_reported():
    th = _threads("""(module (memory 1 1 shared)
      (func (export "_start")
        (drop (memory.atomic.wait32 (i32.const 0) (i32.const 0) (i64.const -1)))))""")
    with pytest.raises(Deadlock):
        th.run()


def test_wait_on_unshared_memory_traps():
    th = _threads("""(module (memory 1 1)
      (func (export "_start")
        (drop (memory.atomic.wait32 (i32.const 0) (i32.const 1) (i64.const 0)))))""")
    with pytest.raises(TrapError) as e:
        th.run()
    assert e.value.code == Trap.UNREACHABLE


def test_unaligned_atomic_traps_before_bounds():
    th = _threads("""(module (memory 1 1 shared)
      (func (export "_start") (drop (i32.atomic.load (i32.const 65535)))))""")
    with pytest.raises(TrapError) as e:
        th.run()
    assert e.value.code == Trap.UNALIGNED_ATOMIC


# Two threads wait on address 0, thread 0 with a long timeout and thread 1 without one;
# main notifies until both are woken. On the WPU the core wakes thread 1 and leaves
# thread 0 to the manager (HC_NOTIFY). Memory: [4] arrived, [8] total woken, [12] done,
# [16..] each thread's wait result.
TIMED_NOTIFY = """
(module
  (import "wasi" "thread-spawn" (func $spawn (param i32) (result i32)))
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
    (i32.store (i32.const 8) (local.get $woken))
    (block $all (loop $l
      (br_if $all (i32.eq (i32.atomic.load (i32.const 12)) (i32.const 2)))
      (br $l))))
)
"""


def test_notify_wakes_timed_and_untimed_waiters():
    th = _threads(TIMED_NOTIFY, quantum=16)
    assert th.run() == 0
    assert _u32s(th, 8, 1) == [2] and _u32s(th, 16, 2) == [0, 0]
    assert th.timeouts == 0


# Two threads spin (memory.size, an atomic add) while main grows the memory; then
# each stores into the new page. Memory: [0] spins, [4] threads done, [65536..] theirs.
GROW = """
(module
  (import "wasi" "thread-spawn" (func $spawn (param i32) (result i32)))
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
      (br $l))))
)
"""


def test_grow_while_threads_run():
    th = _threads(GROW, max_pages=4, quantum=16)
    assert th.run() == 0
    assert len(th.memory) == 2 * PAGE
    assert _u32s(th, 4, 1) == [2] and _u32s(th, PAGE, 2) == [100, 101]


# ---------------------------------------------------------------- real programs
def _work(i: int) -> int:
    x = i
    for _ in range(16):
        x = (x * 6364136223846793005 + 1442695040888963407) & (1 << 64) - 1
    return x >> 40


def _run(wasm: bytes, args: list[str], **kw) -> tuple[int, str, Threads]:
    out = bytearray()
    w = Wasi(args=["prog", *args], stdout=out.extend, stderr=out.extend)
    th = Threads(convert(wasm), w, max_pages=4096, **kw)
    return th.run(), out.decode(), th


@pytest.fixture(scope="module")
def pthreads(tmp_path_factory) -> bytes:
    if not (WASI_SDK / "share/wasi-sysroot/lib/wasm32-wasip1-threads").exists():
        pytest.skip("wasi-sdk with the wasm32-wasip1-threads sysroot is needed")
    dst = tmp_path_factory.mktemp("threads") / "pthreads.wasm"
    subprocess.run([str(WASI_SDK / "bin/clang"), "--target=wasm32-wasip1-threads", "-pthread",
                    "-O2", "-Wl,--max-memory=67108864", "-o", str(dst),
                    str(ROOT / "tests/wasi/pthreads.c")], check=True)
    return dst.read_bytes()


@pytest.mark.parametrize("t,n", [(1, 300), (4, 1000), (8, 1000)])
def test_pthreads(pthreads, t, n):
    code, out, th = _run(pthreads, [str(t), str(n)])
    total = sum(_work(i) for i in range(n))
    assert code == 0
    assert out == f"{t} threads, {n} items ({n} by the workers): sum {total}, correct\n"
    assert th.max_live == t + 1
    if t > 1:
        assert th.waits > 0                         # the mutex was contended


@pytest.fixture(scope="module")
def lockbench(tmp_path_factory) -> bytes:
    if not (WASI_SDK / "share/wasi-sysroot/lib/wasm32-wasip1-threads").exists():
        pytest.skip("wasi-sdk with the wasm32-wasip1-threads sysroot is needed")
    dst = tmp_path_factory.mktemp("threads") / "lockbench.wasm"
    subprocess.run([str(WASI_SDK / "bin/clang"), "--target=wasm32-wasip1-threads", "-pthread",
                    "-O2", "-Wl,--max-memory=67108864", "-o", str(dst),
                    str(ROOT / "tests/wasi/lockbench.c")], check=True)
    return dst.read_bytes()


@pytest.mark.parametrize("mode,t,n", [("heavy", 1, 200), ("heavy", 4, 500), ("light", 4, 5000),
                                      ("light", 3, 1000)])
def test_lockbench(lockbench, mode, t, n):
    code, out, th = _run(lockbench, [mode, str(t), str(n)])
    total = sum(_work(i) for i in range(n))
    assert code == 0
    assert out.splitlines()[0] == f"{mode} {t} threads, {n} items: sum {total}, correct"
    assert th.max_live <= t + 1                     # a worker can end before the last starts


@pytest.mark.parametrize("t,n", [(2, 200), (3, 100), (5, 20)])
def test_lockbench_pingpong(lockbench, t, n):
    """The token goes round the ring: every hop is a notify that wakes the next
    thread, and the program's own counts of its waits and notifies agree with the
    model's (the model also counts the joins')."""
    code, out, th = _run(lockbench, ["pingpong", str(t), str(n)])
    lines = out.splitlines()
    assert code == 0
    assert lines[0] == f"pingpong {t} threads, {n} rounds: {n * t} hops, correct"
    m = re.search(r"(\d+) waits \((\d+) woken, (\d+) not-equal, (\d+) timed out\), "
                  r"(\d+) notifies \((\d+) woke a thread\)", lines[1])
    waits, woken, ne, to, notifies, woke = map(int, m.groups())
    assert to == 0 and waits == woken + ne
    assert notifies == n * t + t - 1                # each hop, then each thread's last pass
    assert woke >= n * t - 1                        # one core: the next thread always waits
    assert th.waits >= waits and th.notifies >= notifies and th.woken >= woke


def test_pthreads_is_deterministic(pthreads):
    a = _run(pthreads, ["4", "500"], trace_switches=True)[2]
    b = _run(pthreads, ["4", "500"], trace_switches=True)[2]
    assert a.log == b.log and a.waits == b.waits


def test_rust_threads():
    wasm = ROOT / "build/board/wasi/threads.wasm"
    if not wasm.exists():
        pytest.skip("make build/board/wasi/threads.wasm first (Rust wasm32-wasip1-threads)")
    code, out, th = _run(wasm.read_bytes(), ["8", "1000"])
    assert code == 0
    assert out == f"8 threads, 1000 items: sum {sum(_work(i) for i in range(1000))}, correct\n"
    assert th.max_live == 9


# The threads live until main has spawned three (the limit counts live threads).
SPAWN3 = """
(module
  (import "wasi" "thread-spawn" (func $spawn (param i32) (result i32)))
  (memory (export "memory") 1 1 shared)
  (func (export "wasi_thread_start") (param i32 i32)
    (block $b (loop $l (br_if $b (i32.atomic.load (i32.const 12))) (br $l))))
  (func (export "_start")
    (i32.store (i32.const 0) (call $spawn (i32.const 0)))
    (i32.store (i32.const 4) (call $spawn (i32.const 0)))
    (i32.store (i32.const 8) (call $spawn (i32.const 0)))
    (i32.atomic.store (i32.const 12) (i32.const 1)))
)
"""


def test_thread_limit():
    """thread-spawn returns ids from 1, and a negative number past the limit."""
    th = _threads(SPAWN3, max_threads=3)          # main and two more
    assert th.run() == 0
    assert _u32s(th, 0, 3) == [1, 2, 0xFFFF_FFFF]


# ---------------------------------------------------------------- the manager's side
def test_partial_words_use_byte_enables():
    """With threads, the manager writes part of a word with byte enables, never by
    reading the word and writing it back whole (D-079)."""
    import random

    from wpu.device import MEM, Transport
    from wpu.wasi import DeviceMemory

    class Fake(Transport):
        def __init__(self):
            self.m = bytearray(256)
            self.partial = 0

        def read(self, a):
            raise AssertionError("a write must not read memory")

        def write(self, a, v):
            assert a % 4 == 0
            self.m[a - MEM:a - MEM + 4] = v.to_bytes(4, "little")

        def write_be(self, a, v, be):
            assert a % 4 == 0 and 0 < be < 15
            for k in range(4):
                if be >> k & 1:
                    self.m[a - MEM + k] = v >> 8 * k & 255
            self.partial += 1

    class Dev:
        def __init__(self, t):
            self.t, self.MEM = t, MEM

        def reg(self, name):
            return 256

    rng = random.Random(1)
    for _ in range(3000):
        t = Fake()
        t.m[:] = rng.randbytes(256)
        want = bytearray(t.m)
        addr, n = rng.randrange(0, 200), rng.randrange(0, 40)
        data = rng.randbytes(n)
        DeviceMemory(Dev(t)).write(addr, data)
        want[addr:addr + n] = data
        assert t.m == want and t.partial <= 2, (addr, n)


# ---------------------------------------------------------------- the daemon's programs
@pytest.mark.parametrize("name", sorted(DAEMON_PROGRAMS))
def test_daemon_programs_on_the_model(name):
    """The threaded programs the daemon runs (tests/sw/daemon_threads.py) end as they
    say on the model: their exit status, or their trap."""
    wat, code, err = DAEMON_PROGRAMS[name]
    th = _threads(wat, max_threads=32, quantum=64)
    if code == 128:
        with pytest.raises(TrapError) as e:
            th.run()
        assert e.value.code.name == err
    else:
        assert th.run() == code
