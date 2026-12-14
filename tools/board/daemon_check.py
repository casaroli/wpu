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
   - one more run after the kills (the contexts came back).
3. Every output and status equal to the model's; the daemon's log: swaps happened,
   the stopped one was paused and continued, the killed one halted, no errors.

    python3 tools/board/daemon_check.py [--board xilinx@192.168.3.1] [--copies 3]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw")]
PROGS = ROOT / "build" / "board" / "wasi"
OUT = ROOT / "build" / "board-daemon"
REMOTE = "/tmp/wpu-daemon-check"

# a fixed environment, the same for the model and the board (env -i)
ENV = {"HOME": "/tmp", "USER": "wpu-check", "LANG": "C", "PATH": "/usr/bin:/bin"}

STOP_N = 1000000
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
    ]


def wasm_of(prog: str) -> Path:
    """A program's module: build/board/wasi/PROG.wasm or its bench/ subdirectory."""
    p = PROGS / f"{prog}.wasm"
    return p if p.exists() else PROGS / "bench" / f"{prog}.wasm"


def expect(prog: str, args: list[str], stdin: bytes) -> dict:
    """The model's result: {"code": exit status} or {"trap": name}, and its output."""
    wasm = wasm_of(prog).read_bytes()
    key = hashlib.sha256(json.dumps([hashlib.sha256(wasm).hexdigest(), args, ENV,
                                     hashlib.sha256(stdin).hexdigest()]).encode()).hexdigest()
    f = OUT / "expect" / f"{prog}-{key[:16]}.json"
    if f.exists():
        return json.loads(f.read_text())
    from wpu.model import TrapError
    from wpu.wasi import Wasi, run_model
    out: list[bytes] = []
    w = Wasi(args=[f"{prog}.wasm", *args], env=ENV, stdin=stdin, stdout=out.append, stderr=out.append,
             clock=lambda: 1_800_000_000 * 10**9, random=lambda n: bytes((37 * i + 11) & 255 for i in range(n)))
    try:
        r = {"code": run_model(wasm, w, max_pages=64)}
    except TrapError as e:
        r = {"trap": e.code.name}
    r["out"] = b"".join(out).hex()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(r))
    return r


# one run: one.sh TAG NAME PROG ARGS... (stdin from in/NAME, results in res/TAG-NAME.*)
# (the program gets exactly ENV, as under the model: bash would add PWD, SHLVL, _)
ONE = """tag=$1; name=$2; prog=$3; shift 3
env -i {env} ./$prog.wasm "$@" < in/$name > res/$tag-$name.out 2> res/$tag-$name.err
echo $? > res/$tag-$name.rc
"""


def board_script(cs, copies: int, nctx_hint: int) -> str:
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
    lines += ["sleep 1", "v=$(echo $pids | cut -d' ' -f1); k=$(echo $pids | cut -d' ' -f2)",
              "kill -STOP $v; sleep 2; kill -CONT $v",
              "kill -STOP $k; sleep 1; kill -KILL $k",
              "wait 2>/dev/null; true",
              "echo $v > res/stopped.pid; echo $k > res/killed.pid",
              "# 4. one more after the kills",
              "bash one.sh after primes primes 20000",
              'sudo journalctl -u wpu-mgrd --since "$since" --no-pager -o cat > res/daemon.log',
              "systemctl is-active wpu-mgrd > res/active.txt"]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default="xilinx@192.168.3.1")
    ap.add_argument("--copies", type=int, default=3)
    a = ap.parse_args()
    cs = cases()
    t0 = time.time()
    want = {name: expect(prog, args, stdin) for name, prog, args, stdin in cs}
    print(f"model: {len(cs)} cases ready ({time.time() - t0:.0f} s)")

    stage = OUT / "stage"
    subprocess.run(["rm", "-rf", str(stage)], check=True)
    (stage / "in").mkdir(parents=True)
    for name, prog, _, stdin in cs:
        (stage / "in" / name).write_bytes(stdin)
        (stage / f"{prog}.wasm").write_bytes(wasm_of(prog).read_bytes())
        (stage / f"{prog}.wasm").chmod(0o755)
    (stage / "run.sh").write_text(board_script(cs, a.copies, 8))
    (stage / "one.sh").write_text(ONE.format(env=" ".join(f"{k}={shlex.quote(v)}" for k, v in ENV.items())))
    subprocess.run(["ssh", a.board, f"rm -rf {REMOTE} && mkdir -p {REMOTE}"], check=True)
    subprocess.run(["rsync", "-a", f"{stage}/", f"{a.board}:{REMOTE}/"], check=True)
    t1 = time.time()
    subprocess.run(["ssh", a.board, f"bash {REMOTE}/run.sh"], check=True, timeout=1800)
    print(f"board: ran in {time.time() - t1:.0f} s")
    res = OUT / "res"
    subprocess.run(["rm", "-rf", str(res)], check=True)
    subprocess.run(["scp", "-q", "-r", f"{a.board}:{REMOTE}/res", str(OUT)], check=True)

    bad: list[str] = []
    n = 0
    for out in sorted(res.glob("*.out")):
        tag, name = out.stem.split("-", 1)
        rc_f = out.with_suffix(".rc")
        if tag.startswith("stop"):
            continue                                  # checked below
        n += 1
        w = want[name]
        rc = int(rc_f.read_text()) if rc_f.exists() else None
        err = out.with_suffix(".err").read_text(errors="replace")
        if "trap" in w:
            if rc != 128 or w["trap"] not in err:
                bad.append(f"{tag} {name}: status {rc}, want the trap {w['trap']}; {err.strip()[-200:]}")
        elif rc != w["code"]:
            bad.append(f"{tag} {name}: status {rc}, want {w['code']}; {err.strip()[-200:]}")
        if out.read_bytes() != bytes.fromhex(w["out"]):
            bad.append(f"{tag} {name}: output differs from the model's ({out})")
    # Ctrl-Z: all but the killed one equal the model; the killed one printed nothing whole
    log = (res / "daemon.log").read_text(errors="replace").splitlines()
    stopped, killed = (res / "stopped.pid").read_text().strip(), (res / "killed.pid").read_text().strip()
    ref = (res / "ref-big.txt").read_bytes()
    if not ref:
        bad.append(f"primes {STOP_N} alone printed nothing")
    for out in sorted(res.glob("stop*-primes.txt")):
        n += 1
        # the killed one: whatever it printed before the kill, a prefix
        if out.read_bytes() != ref and not ref.startswith(out.read_bytes()):
            bad.append(f"{out.stem}: output differs from primes {STOP_N} alone")

    def has(pid: str, what: str) -> bool:
        return any(f"pid {pid} " in ln and what in ln for ln in log)
    if not (has(stopped, ": paused") and has(stopped, ": continued")):
        bad.append(f"the stopped program (pid {stopped}) was not paused and continued")
    if not has(stopped, "ended: kind 0"):
        bad.append(f"the stopped program (pid {stopped}) did not end normally after SIGCONT")
    if not has(killed, "ended: kind 3"):
        bad.append(f"the program killed while stopped (pid {killed}) was not halted")
    swaps = sum(int(ln.rsplit(", ", 1)[1].split()[0]) for ln in log if "ended:" in ln and ln.endswith(" swaps"))
    if swaps == 0:
        bad.append("no swaps: more programs than contexts should have been swapped")
    for ln in log:
        if any(w in ln.lower() for w in ("error", "panick", "failed")):
            bad.append(f"daemon: {ln}")
    if (res / "active.txt").read_text().strip() != "active":
        bad.append("wpu-mgrd is not active at the end")

    print(f"{n} runs checked against the model; {swaps} swaps; {(res / 'time.txt').read_text().strip()}")
    for b in bad:
        print("FAIL", b)
    print("BOARD DAEMON CHECK " + ("FAIL" if bad else "PASS"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
