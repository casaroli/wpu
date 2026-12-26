"""Check wpu-mgrd on the board against the Python model (`make board-daemon`).

The gate for software-only changes to the daemon and wpu-run; the simulation
(tests/rtl/test_mgr.py) stays the gate for RTL changes. Runs on the host:

1. Expected results: each case under the Python model (wpu.wasi.run_model), cached
   in build/board-daemon/expect by a hash of the module, arguments, stdin and env.
2. On the board, through the installed daemon (./prog.wasm, binfmt_misc):
   - each case alone;
   - all at once, several copies, more programs than contexts (swapping), the
     `hello`s waiting for their stdin (parked);
   - Ctrl-Z: one program stopped and continued, one killed while stopped;
   - one more run after the kills (the contexts came back);
   - threads (R2): the threaded programs of tests/sw/daemon_threads.py and pthreads
     (C, wasi-libc) and Rust std threads, each alone, then together with more threads
     than contexts and an R1 program beside them;
   - memory: three programs asking for more memory than fits at once (the last
     waits for a buffer);
   - rings: four lockbench ping-pong programs of 4 threads at once (20 threads on 8
     contexts), each in a bounded time: a daemon that parks threads which wait
     microseconds at a time makes them crawl (D-086: 58 s each, against under 1 s);
   - the file system: files.c for WASI preview 1, 0.2 and 0.3, two of each at once;
   - WASI 0.2 programs whose cabi_realloc grows the memory, traps, calls an import or
     gives bad addresses;
   - compositions (D-098): programs of one component that call each other
     (tests/sw/compose_cases.py), one at a time, and COMP_LANES at a time; with them
     the rules of WASI 0.3's async ABI (tests/sw/p3_cases.py, p3_compose.py);
   - signals (D-102, tools/board/signals.py): SIGTERM, SIGINT and SIGHUP to programs that
     can be told, and to one that cannot; and a program that stops for the manager all
     the time (notifies without end) makes room for others and ends when killed.
3. Every output and status equal to the model's (threaded programs: the status
   each program computes from its own checks; pthreads: its exact output; files.c:
   what it prints under Wasmtime); the
   daemon's log: swaps happened, waits were kept, the stopped one was paused and
   continued, the killed one halted, no errors.

    python3 tools/board/daemon_check.py [--board xilinx@192.168.3.1] [--copies 3]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "tests" / "sw")]
PROGS = ROOT / "build" / "board" / "wasi"
OUT = ROOT / "build" / "board-daemon"
# phase 7: ping-pong programs at once, each under RING_MAX_S of its own time (0.2 to
# 0.8 s on VERSION 10 with D-086; 58 s when every waiting thread was parked at a tick)
RINGS, RING_N, RING_MAX_S = 4, 20000, 5.0
# (a ring's threads that do not all fit a core's contexts are swapped at every hop: two cores
# on the Ultra96 have 2 contexts each, and take 19 s)
RING_THREADS, RING_SWAPPED_MAX_S = 4, 40.0
REMOTE = "/tmp/wpu-daemon-check"
# phase 10: random component types, and compositions at once
COMP_SEEDS, COMP_LANES = 40, 6

# a fixed environment, the same for the model and the board (env -i)
ENV = {"HOME": "/tmp", "USER": "wpu-check", "LANG": "C", "PATH": "/usr/bin:/bin"}

STOP_N = 1000000
BIG = 5                      # phase 6: the programs that do not fit into memory together
SMALL = b"to be or not to be that is the question whether tis nobler in the mind\n"


def corpus() -> bytes:
    """About 60 KB of English (the project's docs): stdin reads past the 256 bytes the
    worker reports one by one, so the daemon invalidates the cache."""
    text = b"".join(p.read_bytes() for p in sorted((ROOT / "docs").glob("*.md")))
    return text[:60_000]


def cases() -> list[tuple[str, str, list[str], bytes]]:
    """(name, program, arguments, stdin)."""
    return [
        ("hello", "hello", ["a1"], b"stdin line\n"),
        ("textstats-small", "textstats", [], SMALL),
        ("textstats-60k", "textstats", [], corpus()),
        ("primes", "primes", ["20000"], b""),
        ("writes", "writes", [], b""),
        ("tailcall", "tailcall", [], b""),
        ("segments", "segments", [], b""),      # ends in a trap
        ("snoop", "snoop", [], b""),            # ends in a trap
        # WASI 0.2 (R3): components, results put in their memory by their cabi_realloc
        ("p2-textstats-small", "p2-textstats", [], SMALL),
        ("p2-textstats-60k", "p2-textstats", [], corpus()),
        ("p2-textstats-none", "p2-textstats", [], b""),     # exits with 3
        ("p2-primes", "p2-primes", ["20000"], b""),
        # WASI 0.3 (R3 step C): streams, futures and waits
        ("p3-textstats-small", "p3-textstats", [], SMALL),
        ("p3-textstats-60k", "p3-textstats", [], corpus()),
        ("p3-textstats-none", "p3-textstats", [], b""),
        ("p3-primes", "p3-primes", ["20000"], b""),
        ("p3-stdio", "p3-stdio", ["a", "b c"], corpus()),
        ("p3-async", "p3-async", [], b""),      # two programs: a library's async functions
    ]


# files.c in a directory of its own (WASI preview 1, 0.2 and 0.3), against Wasmtime
FILES = ("files", "p2-files", "p3-files")


def wasmtime_files(prog: str) -> bytes:
    d = OUT / "files" / prog
    subprocess.run(["rm", "-rf", str(d)], check=True)
    d.mkdir(parents=True)
    # (the flag: 0.3's wasi-libc uses the thread built-ins, also with one thread)
    r = subprocess.run(["wasmtime", "run", "-Wcomponent-model-threading", "--dir", ".", str(wasm_of(prog)), "."], cwd=d, capture_output=True,
                       check=True)
    assert r.stdout and not any(d.iterdir())
    return r.stdout


def _work(i: int) -> int:
    x = i
    for _ in range(16):
        x = (x * 6364136223846793005 + 1442695040888963407) & (1 << 64) - 1
    return x >> 40


def pthreads_out(t: int, n: int) -> bytes:
    """What tests/wasi/pthreads.c prints for T workers and N items."""
    return f"{t} threads, {n} items ({n} by the workers): sum {sum(_work(i) for i in range(n))}, correct\n".encode()


def thread_cases() -> list[tuple[str, str, list[str], int, str, bytes | None, list[str]]]:
    """(name, program, arguments, status, text in stderr, output or None, wpu-run
    options): R2."""
    from daemon_threads import PROGRAMS
    cs = [(name, name, [], code, err, None, []) for name, (_, code, err) in PROGRAMS.items()]
    cs += [("pthreads-4", "pthreads", ["4", "2000"], 0, "", pthreads_out(4, 2000), []),
           ("pthreads-12", "pthreads", ["12", "20000"], 0, "", pthreads_out(12, 20000), [])]
    # Rust std threads (tests/wasi/threads): channels, a Mutex<HashMap>, a barrier.
    # Each thread's stack (std's default, 2 MiB) comes from the program's memory, so
    # 8 need more than the default share (14 MiB): it asks for 32 MiB
    rust = f"8 threads, 1000 items: sum {sum(_work(i) for i in range(1000))}, correct\n".encode()
    cs += [("rust-threads", "threads", ["8", "1000"], 0, "", rust, ["--pages", "512"])]
    return cs


def wasm_of(prog: str) -> Path:
    """A program's module: build/board/wasi/PROG.wasm or its bench/ subdirectory;
    p2-PROG, p3-PROG: the one built for wasm32-wasip2 or p3."""
    if prog.startswith(("p2-", "p3-")):
        return PROGS / prog[:2] / f"{prog[3:]}.wasm"
    p = PROGS / f"{prog}.wasm"
    return p if p.exists() else PROGS / "bench" / f"{prog}.wasm"


def expect(prog: str, args: list[str], stdin: bytes) -> dict:
    """The model's result: {"code": exit status} or {"trap": name}, and its output."""
    wasm = wasm_of(prog).read_bytes()
    key = hashlib.sha256(json.dumps([hashlib.sha256(wasm).hexdigest(), args, ENV,
                                     hashlib.sha256(stdin).hexdigest()]).encode()).hexdigest()
    f = OUT / "expect" / f"{prog}-{key[:16]}-2.json"
    if f.exists():
        return json.loads(f.read_text())
    from wpu.model import TrapError
    from wpu.wasi import run_model
    from wpu.wasi2 import Wasi2                 # serves preview 1 as well
    out: list[bytes] = []
    err: list[bytes] = []
    w = Wasi2(args=[f"{prog}.wasm", *args], env=ENV, stdin=stdin, stdout=out.append, stderr=err.append,
             clock=lambda: 1_800_000_000 * 10**9, random=lambda n: bytes((37 * i + 11) & 255 for i in range(n)))
    try:
        if prog.startswith("p3-"):
            from wpu import compose
            r = {"code": compose.model(wasm, w, max_pages=64).run()}
        else:
            r = {"code": run_model(wasm, w, max_pages=64)}
    except TrapError as e:
        r = {"trap": e.code.name}
    r["out"], r["err"] = b"".join(out).hex(), b"".join(err).hex()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(r))
    return r


# one run: one.sh TAG NAME PROG ARGS... (stdin from in/NAME, results in res/TAG-NAME.*)
# (the program gets exactly ENV, as under the model: bash would add PWD, SHLVL, _)
ONE = """tag=$1; name=$2; prog=$3; shift 3
env -i {env} ./$prog.wasm "$@" < in/$name > res/$tag-$name.out 2> res/$tag-$name.err
echo $? > res/$tag-$name.rc
"""


def board_script(cs, copies: int, nctx_hint: int, tcs, comps) -> str:
    """The shell script that runs everything on the board into $REMOTE/res."""
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in ENV.items())
    run = f"env -i {env}"
    lines = [
        "set -u", "set -m",                       # job control: SIGSTOP/SIGCONT reach the jobs
        f"cd {REMOTE}", "rm -rf res && mkdir -p res",
        'since=$(date "+%Y-%m-%d %H:%M:%S")',
        "# 1. each alone (the first run of each also fills the conversion cache)",
    ]
    for name, prog, args, _ in cs:
        lines.append(f"bash one.sh alone {name} {prog} {' '.join(args)}")
    lines += ["# 2. all at once, several copies; the hellos get their stdin late (parked)",
              "t0=$(date +%s%N)"]
    for k in range(copies):
        for name, prog, args, _ in cs:
            tag = f"many{k}"
            if prog == "hello":
                cmd = (f"(sleep 3; cat in/{name}) | {run} ./{prog}.wasm {' '.join(args)} > res/{tag}-{name}.out "
                       f"2> res/{tag}-{name}.err; echo $? > res/{tag}-{name}.rc")
                lines.append(f"( {cmd} ) &")
            else:
                lines.append(f"bash one.sh {tag} {name} {prog} {' '.join(args)} &")
    lines += ["wait", 'echo "many: $(( ($(date +%s%N) - t0) / 1000000 )) ms" > res/time.txt',
              "# 3. Ctrl-Z: fill the contexts, stop one and continue it, kill one while stopped"]
    # (primes 1000000 takes 1.6 s alone: long enough to stop; checked against a lone
    # run of the same on the board, as the model would take minutes)
    fill = nctx_hint + 2
    lines.append(f"{run} ./primes.wasm {STOP_N} < /dev/null > res/ref-big.txt 2>/dev/null")
    lines.append("pids=''")
    for k in range(fill):
        lines.append(f"{run} ./primes.wasm {STOP_N} < /dev/null > res/stop{k}-primes.txt 2> res/stop{k}-primes.err "
                     f"& pids=\"$pids $!\"")
    # two that the daemon has started (which of them get the first contexts is open), both stopped
    # well before their end
    lines += ["on=''; for i in $(seq 100); do",
              "  on=$(sudo journalctl -u wpu-mgrd --since \"$since\" --no-pager -o cat | grep ': started' |"
              " grep -oE 'pid [0-9]+' | cut -d' ' -f2 | grep -xF \"$(echo $pids | tr ' ' '\\n')\" | head -2)",
              "  [ $(echo $on | wc -w) = 2 ] && break; sleep 0.05; done",
              "v=$(echo $on | cut -d' ' -f1); k=$(echo $on | cut -d' ' -f2)",
              "sleep 0.3; kill -STOP $v $k; sleep 2; kill -CONT $v; sleep 1; kill -KILL $k",
              "wait 2>/dev/null; true",
              "echo $v > res/stopped.pid; echo $k > res/killed.pid",
              "# 4. one more after the kills",
              "bash one.sh after primes primes 20000",
              "# 5. threads (R2): each alone, then all at once beside an R1 program"]
    def thr(tag: str, name: str, prog: str, args: list[str], opts: list[str]) -> str:
        if not opts:
            return f"bash one.sh {tag} {name} {prog} {' '.join(args)}"
        # wpu-run with options (binfmt_misc passes none)
        return (f"( {run} /usr/local/bin/wpu-run {' '.join(opts)} ./{prog}.wasm {' '.join(args)} < in/{name} "
                f"> res/{tag}-{name}.out 2> res/{tag}-{name}.err; echo $? > res/{tag}-{name}.rc )")
    for name, prog, args, *_, opts in tcs:
        lines.append(thr("thr", name, prog, args, opts))
    for name, prog, args, *_, opts in tcs:
        lines.append(thr("thrmany", name, prog, args, opts) + " &")
    lines += ["bash one.sh thrmany primes primes 20000 &", "wait",
              f"# 6. memory: {BIG} programs asking for 1500 pages each, two fit at once:",
              "# the others wait for a buffer (D-070), then run"]
    for k in range(BIG):
        lines.append(f"{run} /usr/local/bin/wpu-run --pages 1500 ./primes.wasm {STOP_N} < /dev/null "
                     f"> res/mem{k}-primes.txt 2> res/mem{k}-primes.err &")
    lines += ["wait", f"# 7. rings (D-086): {RINGS} lockbench ping-pong programs of 4 threads at once"]
    for k in range(RINGS):
        lines.append(f"{run} ./lockbench.wasm pingpong 4 {RING_N} < /dev/null > res/ring{k}.txt 2> res/ring{k}.err &")
    lines += ["wait", "# 8. the file system: each program in a directory of its own, all at once"]
    for prog in FILES:
        for k in range(2):
            lines.append(f"( mkdir res/fs{k}-{prog} && cd res/fs{k}-{prog} && {run} ../../{prog}.wasm . < /dev/null "
                         f"> ../fs{k}-{prog}.txt 2> ../fs{k}-{prog}.err; ls -A . >> ../fs{k}-{prog}.err ) &")
    lines += ["wait", "# 9. cabi_realloc's cases (tests/sw/p2_cases.py), all at once, more than contexts"]
    from p2_cases import ARGS, CASES
    for k in range(2):
        for name in CASES:
            lines.append(f"( {run} /usr/local/bin/wpu-run ./{name}.wpu {' '.join(ARGS)} < /dev/null "
                         f"> res/re{k}-{name}.txt 2> res/re{k}-{name}.err; echo $? > res/re{k}-{name}.rc ) &")
    lines += ["wait", "# 10. compositions (D-098): each once, four at a time (converts it), each alone, lanes of all",
              f"comp() {{ {run} ./comp-$2.wasm < /dev/null > res/c$1-$2.txt 2> res/c$1-$2.err; "
              "echo $? > res/c$1-$2.rc; }",
              *(f"( for c in {' '.join(list(comps)[k::4])}; do comp 9 $c; done ) &" for k in range(4)), "wait",
              f"comps='{' '.join(comps)}'", "for c in $comps; do comp 0 $c; done",
              f"for k in $(seq {COMP_LANES}); do ( for c in $comps; do comp $k $c; done ) & done"]
    lines += ["wait", "# 11. signals (D-102)", "python3 signals.py . > res/signals.txt 2>&1", "wait",
              'sudo journalctl -u wpu-mgrd --since "$since" --no-pager -o cat > res/daemon.log',
              "sudo journalctl -u wpu-mgrd --no-pager -o cat | grep ' live programs, ' | tail -1 > res/build.txt",
              "systemctl is-active wpu-mgrd > res/active.txt"]
    out = []
    for x in lines:                               # when each phase began: res/phases.txt
        out += [x] + [f"echo \"{x.split('.')[0][2:]} $SECONDS\" >> res/phases.txt"] * (x[:3].strip("# ").isdigit())
    return "\n".join(out) + "\necho \"end $SECONDS\" >> res/phases.txt\n"


def main() -> int:
    import wasmtime
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default="xilinx@192.168.3.1")
    ap.add_argument("--copies", type=int, default=3)
    a = ap.parse_args()
    cs = cases()
    tcs = thread_cases()
    t0 = time.time()
    # (the model works while the board does)
    pool = ProcessPoolExecutor(max(1, (os.cpu_count() or 2) // 2), mp_context=get_context("spawn"))
    model = {name: pool.submit(expect, prog, args, stdin) for name, prog, args, stdin in cs}

    stage = OUT / "stage"
    subprocess.run(["rm", "-rf", str(stage)], check=True)
    (stage / "in").mkdir(parents=True)
    for name, prog, _, stdin in cs:
        (stage / "in" / name).write_bytes(stdin)
        (stage / f"{prog}.wasm").write_bytes(wasm_of(prog).read_bytes())
        (stage / f"{prog}.wasm").chmod(0o755)
    from daemon_threads import NOTIFY_FOREVER, write
    tw = write(OUT / "threads")
    for name, prog, *_ in tcs:
        (stage / "in" / name).write_bytes(b"")
        src = tw[prog] if prog in tw else wasm_of(prog)
        (stage / f"{prog}.wasm").write_bytes(src.read_bytes())
        (stage / f"{prog}.wasm").chmod(0o755)
    (stage / "lockbench.wasm").write_bytes(wasm_of("lockbench").read_bytes())
    (stage / "lockbench.wasm").chmod(0o755)
    from p2_cases import ARGS, CASES, expected
    from p2_cases import write as write_p2
    for p in write_p2(OUT / "p2").values():
        (stage / p.name).write_bytes(p.read_bytes())
    import compose_cases
    import p3_cases
    import p3_compose
    comps = compose_cases.all_cases(range(-len(compose_cases.EDGES), COMP_SEEDS)) | p3_cases.all_cases() \
        | p3_compose.all_cases()
    for name, (data, *_) in comps.items():
        (stage / f"comp-{name}.wasm").write_bytes(data)
        (stage / f"comp-{name}.wasm").chmod(0o755)
    for name in p3_cases.SIGNALS:
        (stage / f"{name}.wasm").write_bytes(p3_cases.build(name))
        (stage / f"{name}.wasm").chmod(0o755)
    for prog in ("p3-stay", "spin"):
        (stage / f"{prog}.wasm").write_bytes(wasm_of(prog).read_bytes())
        (stage / f"{prog}.wasm").chmod(0o755)
    (stage / "notify-forever.wasm").write_bytes(wasmtime.wat2wasm(NOTIFY_FOREVER))
    (stage / "notify-forever.wasm").chmod(0o755)
    (stage / "signals.py").write_bytes((ROOT / "tools/board/signals.py").read_bytes())
    want_files = {prog: wasmtime_files(prog) for prog in FILES}
    for prog in FILES:
        (stage / f"{prog}.wasm").write_bytes(wasm_of(prog).read_bytes())
        (stage / f"{prog}.wasm").chmod(0o755)
    (stage / "run.sh").write_text(board_script(cs, a.copies, 8, tcs, comps))
    (stage / "one.sh").write_text(ONE.format(env=" ".join(f"{k}={shlex.quote(v)}" for k, v in ENV.items())))
    subprocess.run(["ssh", a.board, f"rm -rf {REMOTE} && mkdir -p {REMOTE}"], check=True)
    subprocess.run(["rsync", "-a", f"{stage}/", f"{a.board}:{REMOTE}/"], check=True)
    t1 = time.time()
    subprocess.run(["ssh", a.board, f"bash {REMOTE}/run.sh"], check=True, timeout=2400)
    print(f"board: ran in {time.time() - t1:.0f} s")
    want = {name: f.result() for name, f in model.items()}
    pool.shutdown()
    print(f"model: {len(cs)} cases, all ready after {time.time() - t0:.0f} s")
    res = OUT / "res"
    subprocess.run(["rm", "-rf", str(res)], check=True)
    subprocess.run(["scp", "-q", "-r", f"{a.board}:{REMOTE}/res", str(OUT)], check=True)

    bad: list[str] = []
    n = 0
    tw = {name: (code, err, o) for name, _, _, code, err, o, _ in tcs}
    for out in sorted(res.glob("*.out")):
        tag, name = out.stem.split("-", 1)
        rc_f = out.with_suffix(".rc")
        if tag.startswith("stop"):
            continue                                  # checked below
        if tag.startswith("thr") and name in tw:
            n += 1
            code, msg, o = tw[name]
            rc = int(rc_f.read_text()) if rc_f.exists() else None
            err = out.with_suffix(".err").read_text(errors="replace")
            if rc != code or msg not in err:
                bad.append(f"{tag} {name}: status {rc}, want {code} {msg}; {err.strip()[-200:]}")
            if o is not None and out.read_bytes() != o:
                bad.append(f"{tag} {name}: output {out.read_bytes()[-120:]!r}, want {o!r}")
            continue
        n += 1
        w = want[name]
        rc = int(rc_f.read_text()) if rc_f.exists() else None
        err = out.with_suffix(".err").read_text(errors="replace")
        if "trap" in w:
            if rc != 128 or w["trap"] not in err:
                bad.append(f"{tag} {name}: status {rc}, want the trap {w['trap']}; {err.strip()[-200:]}")
        elif rc != w["code"]:
            bad.append(f"{tag} {name}: status {rc}, want {w['code']}; {err.strip()[-200:]}")
        elif err.encode() != bytes.fromhex(w["err"]):
            bad.append(f"{tag} {name}: stderr {err[-200:]!r}, want {bytes.fromhex(w['err'])[-200:]!r}")
        if out.read_bytes() != bytes.fromhex(w["out"]):
            bad.append(f"{tag} {name}: output differs from the model's ({out})")
    # Ctrl-Z: all but the killed one equal the model; the killed one printed nothing whole
    log = (res / "daemon.log").read_text(errors="replace").splitlines()
    stopped, killed = (res / "stopped.pid").read_text().strip(), (res / "killed.pid").read_text().strip()
    ref = (res / "ref-big.txt").read_bytes()
    if not ref:
        bad.append(f"primes {STOP_N} alone printed nothing")
    for out in sorted(res.glob("mem*-primes.txt")):
        n += 1
        if out.read_bytes() != ref:
            err = out.with_suffix(".err").read_text(errors="replace").strip()[-200:]
            bad.append(f"{out.stem}: output differs from primes {STOP_N} alone; {err}")
    if not any("waiting for memory" in ln for ln in log):
        bad.append(f"memory: no program waited for a buffer ({BIG} of 1500 pages should not fit at once)")
    for out in sorted(res.glob("stop*-primes.txt")):
        n += 1
        # the killed one: whatever it printed before the kill, a prefix
        if out.read_bytes() != ref and not ref.startswith(out.read_bytes()):
            bad.append(f"{out.stem}: output differs from primes {STOP_N} alone")

    for prog, w in want_files.items():
        for k in range(2):
            n += 1
            f = res / f"fs{k}-{prog}.txt"
            err = f.with_suffix(".err").read_text(errors="replace").strip()
            # (.err: also what it left in its directory)
            if f.read_bytes() != w or err:
                bad.append(f"fs{k} {prog}: output differs from Wasmtime's, or files were left ({f}); {err[-200:]}")

    for name, (_, _, w) in CASES.items():
        for k in range(2):
            n += 1
            f = res / f"re{k}-{name}.txt"
            rc, err = int(f.with_suffix(".rc").read_text()), f.with_suffix(".err").read_text(errors="replace")
            ok = rc == w if isinstance(w, int) else rc == 128 and w in err
            if not ok or f.read_bytes() != expected(name, [f"{name}.wpu", *ARGS]):
                bad.append(f"re{k} {name}: status {rc}, want {w}; {f.read_bytes()[-80:]!r} {err.strip()[-200:]}")

    for name, (_, w, o, _) in comps.items():
        for k in (*range(COMP_LANES + 1), 9):
            n += 1
            f = res / f"c{k}-{name}.txt"
            rc, err = int(f.with_suffix(".rc").read_text()), f.with_suffix(".err").read_text(errors="replace")
            ok = rc == w if isinstance(w, int) else rc == 128 and w in err
            if not ok or f.read_bytes() != o:
                bad.append(f"c{k} {name}: status {rc}, want {w}; {f.read_bytes()[-80:]!r} {err.strip()[-200:]}")

    said = (res / "signals.txt").read_text(errors="replace").splitlines()
    n += len([x for x in said if x.startswith(("ok ", "BAD"))])
    if not said or not said[-1].endswith(" 0 bad"):
        bad += [f"signals: {x}" for x in said if not x.startswith("ok ")] or ["signals: nothing said"]

    nctx = int(re.search(r"(\d+) contexts, ", (res / "build.txt").read_text())[1])       # (of a core)
    ring_max = RING_MAX_S if nctx >= RING_THREADS else RING_SWAPPED_MAX_S
    rings = []
    for k in range(RINGS):
        n += 1
        out = (res / f"ring{k}.txt").read_text(errors="replace")
        err = (res / f"ring{k}.err").read_text(errors="replace")
        secs = float(err.split("lockbench: ", 1)[1].split()[0]) if "lockbench: " in err else None
        if "correct" not in out or secs is None:
            bad.append(f"ring{k}: {out.strip()[-120:]} {err.strip()[-200:]}")
            continue
        rings.append(secs)
        if secs > ring_max:
            bad.append(f"ring{k}: {secs:.1f} s, more than {ring_max} s (a ring that holds fewer contexts "
                       "than threads? D-086, D-087)")

    def has(pid: str, what: str) -> bool:
        return any(f"pid {pid} " in ln and what in ln for ln in log)
    if not (has(stopped, ": paused") and has(stopped, ": continued")):
        bad.append(f"the stopped program (pid {stopped}) was not paused and continued")
    if not has(stopped, "ended: kind 0"):
        bad.append(f"the stopped program (pid {stopped}) did not end normally after SIGCONT")
    if not has(killed, "ended: kind 3"):
        bad.append(f"the program killed while stopped (pid {killed}) was not halted")
    swaps = sum(int(m.group(1)) for ln in log if "ended:" in ln for m in [re.search(r"(\d+) swaps", ln)] if m)
    # turns the daemon ended (D-087): programs that gave every context back at once
    turns = sum(int(m.group(1)) for ln in log if "ended:" in ln for m in [re.search(r"(\d+) turns ended", ln)]
                if m)
    if swaps == 0:
        bad.append("no swaps: more programs than contexts should have been swapped")
    # threads: more threads than contexts, so waits were kept (parked or timed)
    kept = sum(int(ln.split(" waits kept")[0].rsplit(" ", 1)[1]) for ln in log if " waits kept" in ln)
    # host calls of threaded programs whose memory went through the port (the write
    # buffer did not drain while other threads stored): measured, not a failure
    port = sum(int(ln.split(" host calls through the port")[0].rsplit(" ", 1)[1])
               for ln in log if " host calls through the port" in ln)
    if kept == 0:
        bad.append("threads: no wait was kept by the daemon")
    for ln in log:
        # (a program waiting for a buffer quotes the kernel's "os error 12": phase 6)
        if any(w in ln.lower() for w in ("error", "panick", "failed", "notify filter:")) and "waiting for memory" not in ln:
            bad.append(f"daemon: {ln}")
    if (res / "active.txt").read_text().strip() != "active":
        bad.append("wpu-mgrd is not active at the end")

    at = [x.split() for x in (res / "phases.txt").read_text().splitlines()]
    print("seconds of each phase:", " ".join(f"{a[0]}:{int(b[1]) - int(a[1])}" for a, b in zip(at, at[1:])))
    print(f"{n} runs checked; {swaps} swaps; {turns} turns ended; {kept} waits kept; {port} threaded host calls "
          f"through the port; {(res / 'time.txt').read_text().strip()}; rings "
          + " ".join(f"{x:.2f}" for x in rings) + " s")
    for b in bad:
        print("FAIL", b)
    print("BOARD DAEMON CHECK " + ("FAIL" if bad else "PASS"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
