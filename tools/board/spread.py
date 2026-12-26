#!/usr/bin/env python3
"""Threads of one program on both cores against one core (R4 step E, docs/r4.md §9), on the board.

    python3 spread.py [--rounds N] [NAME ...]      in ~/wpu/demo, wpu-mgrd running, nothing else on the WPU

Each program runs N times (3) with `wpu-run --one-core` and without, in turn; the fastest of each counts: the
program's own time of its threaded part if it says that, else the whole run's (then the sizes make starting it
a small part). `expected`: what tools/bench/spread_model.py estimates, against one core with 8 contexts and
64 KiB caches, not against one of the two (docs/r4.md §9 has both)."""
import argparse
import re
import subprocess
import sys
import time

# name: (program, arguments, the estimate)
PROGRAMS = {
    "light 4": ("lockbench", ["light", "4", "12000000"], 1.88),
    "rayon sort 4": ("rayonbench", ["sort", "4", "400000"], 1.53),
    "rayon sum 4": ("rayonbench", ["sum", "4", "6000000"], 1.23),
    "cas 4": ("rayonbench", ["cas", "4", "6000000"], 1.51),
    "rwlock 4": ("rayonbench", ["rw", "4", "2000000"], 1.45),
    "pthreads 4": ("pthreads", ["4", "2000000"], 1.34),
    "spinlock 4": ("rayonbench", ["spin", "4", "2000000"], 1.30),
    "heavy 4": ("lockbench", ["heavy", "4", "1500000"], 1.16),
    "pingpong 2": ("lockbench", ["pingpong", "2", "1200000"], 1.07),
    "pingpong 4": ("lockbench", ["pingpong", "4", "20000"], 1.07),
}


def run(prog: str, args: list[str], one: bool) -> float:
    """The seconds the program says, else the whole run's."""
    t0 = time.monotonic()
    r = subprocess.run(["wpu-run", *(["--one-core"] if one else []), f"{prog}.wasm", *args], capture_output=True, text=True,
                       timeout=600)
    took = time.monotonic() - t0
    if r.returncode or "correct" not in r.stdout:
        sys.exit(f"{prog} {args}: exit {r.returncode}: {r.stdout[-300:]} {r.stderr[-300:]}")
    m = re.search(r"(\d+\.\d+) s\b", r.stderr)
    return float(m[1]) if m else took


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    print(f"{'program':14} {'one core':>9} {'both':>9} {'gain':>6} {'expected':>9}")
    for name, (prog, args, want) in PROGRAMS.items():
        if a.names and name not in a.names:
            continue
        t = {True: [], False: []}
        for _ in range(a.rounds):
            for one in t:
                t[one].append(run(prog, args, one))
        x, y = min(t[True]), min(t[False])
        print(f"{name:14} {x:8.3f}s {y:8.3f}s {x / y:6.2f} {want:9.2f}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
