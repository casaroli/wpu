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


def main() -> int:
    bad = 0
    for name, sigs, end, out in CASES:
        p = subprocess.Popen([f"{sys.argv[1]}/{name}.wasm"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        got = p.stdout.read1(64) if out else b""
        if not out:
            time.sleep(1)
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
    print(f"signals: {len(CASES)} cases, {bad} bad")
    return bad != 0


sys.exit(main())
