"""On the board: signals to programs on the WPU (D-102). `signals.py DIR`: for each case,
start it, wait for its first output, send the signals, and compare how it ends and what
it prints. Run by daemon_check.py."""
import signal
import subprocess
import sys
import time

TERM, INT, HUP = signal.SIGTERM, signal.SIGINT, signal.SIGHUP


def words(*w: int) -> bytes:
    return b"".join(x.to_bytes(4, "little") for x in w)


# program, signals, how it ends (negative: by that signal), what it prints
CASES = [
    ("sig-cancel", [TERM], -TERM, words(1, 1, 6)),
    ("sig-cancel", [INT], -INT, words(1, 1, 6)),
    ("sig-cancel", [HUP], -HUP, words(1, 1, 6)),
    ("sig-return", [TERM], 0, words(1, 1, 6)),
    ("sig-later", [TERM], -TERM, words(1, 1, 6, 1)),
    ("sig-deaf", [TERM, TERM], -TERM, words(1)),     # the second ends it at once
    ("sig-deaf", [INT, TERM], -TERM, words(1)),
    ("p3-stay", [TERM], -TERM, b"ready\n3 notes put away\n"),
    ("spin", [TERM], -TERM, b""),                    # preview 1: cannot be told, ends at once
]


def log(lines: int) -> list[str]:
    return subprocess.run(["sudo", "journalctl", "-u", "wpu-mgrd", "-n", str(lines), "--no-pager", "-o", "cat"],
                          capture_output=True, text=True).stdout.splitlines()


def started(pid: int) -> bool:
    """Wait until the daemon has started a program that prints nothing. (No fixed time: the first
    start of a program converts it, which takes a second or more.)"""
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if any(f"pid {pid} " in ln and ": started" in ln for ln in log(20)):
            return True
        time.sleep(0.05)
    return False


def notifies(d: str) -> str | None:
    """A program whose every notify the manager finishes, without end: it is stopped for the
    manager nearly all the time, seldom running. It makes room for others all the same, and
    ends when it is killed. What was wrong, or None."""
    p = subprocess.Popen([f"{d}/notify-forever.wasm"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    if not started(p.pid):
        p.kill()
        return "did not start"
    time.sleep(1)
    slowest = 0.0
    for _ in range(4):
        q = subprocess.Popen([f"{d}/spin.wasm"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t = time.monotonic()
        here = started(q.pid)
        slowest = max(slowest, time.monotonic() - t)
        time.sleep(0.3)
        q.kill()
        q.wait()
        if not here:
            p.kill()
            return "nothing else starts"
    p.kill()
    p.wait()
    t = time.monotonic()
    while not any(f"pid {p.pid} " in ln and " ended: " in ln for ln in log(10)):
        if time.monotonic() - t > 10:
            return "still there 10 s after it was killed"
        time.sleep(0.05)
    gone, lines = time.monotonic() - t, log(60)
    me = next((ln.split(f"pid {p.pid} ", 1)[1].split()[2] for ln in lines if f"pid {p.pid} " in ln), "?")
    mine = [ln for ln in lines if f" {me}: " in ln]
    moves = [float(ln.split(" in ", 1)[1].split(" ms", 1)[0]) for ln in mine if " in " in ln and " ms" in ln]
    print(f"   notify-forever: contexts back within {max(moves, default=0):.0f} ms ({len(moves)} moves), others "
          f"started within {slowest * 1000:.0f} ms, gone {gone * 1000:.0f} ms after the kill")
    if any("did not give" in ln for ln in mine) or max(moves, default=0) > 400:
        return "does not give its contexts back"
    if slowest > 1 or gone > 1:
        return "too slow"
    return None


def ends_moving(d: str) -> str | None:
    """Killed just when the other core became free and it is about to go there, or on its way
    (20 times, at other moments): it ends at once."""
    took = []
    for k in range(20):
        p = subprocess.Popen([f"{d}/notify-forever.wasm"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        q = started(p.pid) and subprocess.Popen([f"{d}/spin.wasm"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not q or not started(q.pid):
            p.kill()
            return "did not start"
        q.kill()
        time.sleep(k * 0.007)
        p.kill()
        q.wait()
        p.wait()
        t = time.monotonic()
        while not any(f"pid {p.pid} " in ln and " ended: " in ln for ln in log(10)):
            if time.monotonic() - t > 10:
                return "still there 10 s after it was killed"
            time.sleep(0.02)
        took.append((time.monotonic() - t) * 1000)
    print(f"   notify-forever: killed as it moves: gone after {min(took):.0f} to {max(took):.0f} ms")
    return f"{sum(t > 1000 for t in took)} of 20 too slow" if max(took) > 1000 else None


def main() -> int:
    bad = 0
    for name, sigs, end, out in CASES:
        p = subprocess.Popen([f"{sys.argv[1]}/{name}.wasm"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        got = p.stdout.read1(64) if out else b""
        if not out and not started(p.pid):
            print(f"{name}: did not start")
            bad += 1
        t = time.monotonic()
        for i, s in enumerate(sigs):
            if i:
                time.sleep(0.3)
                if p.poll() is not None:
                    print(f"{name}: ended at the first signal")
                    bad += 1
            p.send_signal(s)
        try:
            rest, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            rest, err = p.communicate()
        ms = (time.monotonic() - t) * 1000
        ok = (p.returncode, got + rest) == (end, out)
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {name} {[s.name for s in sigs]}: {p.returncode}, {got + rest!r}, {ms:.0f} ms"
              + ("" if ok else f"; want {end}, {out!r}; {err.decode(errors='replace').strip()[-200:]}"))
    for k in range(3):
        e = notifies(sys.argv[1])
        bad += e is not None
        print(f"ok  notify-forever {k}" if e is None else f"BAD notify-forever {k}: {e}")
    e = ends_moving(sys.argv[1])
    bad += e is not None
    print("ok  killed as it moves" if e is None else f"BAD killed as it moves: {e}")
    print(f"signals: {len(CASES) + 4} cases, {bad} bad")
    return bad != 0


sys.exit(main())
