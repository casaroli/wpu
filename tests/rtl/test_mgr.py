"""The native manager (sw/wpu-mgr, D-065) on the simulated shell.

cocotb serves the manager's transport protocol on a local socket (sw/wpu-mgr/src/
transport.rs, `Sim`): register reads and writes through the AXI-Lite shell, and
direct DDR access through a backdoor into tests/rtl/wpu_ddr_sim.sv. That is the
access the board's manager makes in the CMA buffer, so the cache protocol (drain,
then invalidate) runs here as on the board.

- wasi_programs: each WASI program under the native manager prints and exits exactly
  as under the Python model (wpu.wasi.run_model), in three modes: WASI in a worker
  process (D-066; in simulation without the sandbox, every memory access through
  the broker), WASI in the manager (`--inproc`, direct DDR access), and a worker
  with the host port forced (`WPU_MGR_PORT_ONLY`).
- file_system: tests/wasi/files.c in a worker with a preopened directory prints
  exactly what it prints under wasmtime with the same directory preopened, and
  leaves the directory empty (escape attempts included).
- wasi_p2: programs built for wasm32-wasip2 (R3: components; results put in their
  memory by their own cabi_realloc, D-095) print and exit as under the model, and
  files.c as under wasmtime.
- demo: the R1 demo, small (`demo --quick`): seven tenants at once.

    .venv/bin/pytest -q tests/rtl/test_mgr.py
"""

from __future__ import annotations

import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "tests"), str(Path(__file__).parent)]

import cocotb  # noqa: E402
from cocotb.handle import Immediate  # noqa: E402
from cocotb.task import bridge, resume  # noqa: E402
from cocotb.triggers import FallingEdge, Timer  # noqa: E402

from test_shell import BOARD, BUILD_ID, SMALL, _setup  # noqa: E402

# WPU_FPU=0: a core without the float unit (D-107), built beside the other; the images
# made in advance then have software floats
FPU = os.environ.get("WPU_FPU", "1") != "0"
BUILD = ROOT / "build" / "sim" / (("mgr" if FPU else "mgr-nofpu") + "-small" * SMALL)
RUN = Path(os.environ.get("WPU_RUN_DIR", BUILD))    # one simulation's own files
MGR_DIR = ROOT / "sw" / "wpu-mgr"
MGR = MGR_DIR / "target" / "release" / "wpu-mgr"
PROGS = ROOT / "build" / "board" / "wasi"
IMAGES = BUILD / "wpu"

TEXT = b"to be or not to be that is the question whether tis nobler in the mind\n"
# program, argv, stdin
CASES = [
    ("hello", ["hello", "a1"], b"stdin line\n"),
    ("textstats", ["textstats"], TEXT),
    ("primes", ["primes", "1500"], b""),
    ("snoop", ["snoop"], b""),
    ("segments", ["segments"], b""),      # memory.init / data.drop (D-068), ends in a trap
]


class Stream:
    """The connection, with no buffer for what comes in: whether the socket has something
    to read then says whether a request waits. (The client does not wait for the answer to
    a block of no words, so two requests may come together.)"""

    def __init__(self, conn):
        self.conn, self.out = conn, []

    def read(self, n: int) -> bytes:
        return self.conn.recv(n, socket.MSG_WAITALL) if n else b""

    def write(self, b: bytes) -> None:
        self.out.append(b)

    def flush(self) -> None:
        self.conn.sendall(b"".join(self.out))
        self.out.clear()


class Server:
    """The manager's transport protocol, served from a bridge thread. While nobody asks for
    anything it waits `wait` seconds, then runs the clock for `step` cycles."""

    def __init__(self, dut, t, wait: float = 0.002, step: int = 1000):
        self.dut, self.t, self.wait, self.step = dut, t, wait, step
        self.mem = dut.u_ddr.mem
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.requests = 0

    # DDR backdoor: 16-byte entries
    async def _ddr_read(self, off: int, n: int) -> bytes:
        a, b = off >> 4, (off + n + 15) >> 4
        raw = b"".join(int(self.mem[i].value).to_bytes(16, "little") for i in range(a, b))
        return raw[off - 16 * a:off - 16 * a + n]

    async def _ddr_write(self, off: int, data: bytes) -> None:
        a, b = off >> 4, (off + len(data) + 15) >> 4
        raw = bytearray(b"".join(int(self.mem[i].value).to_bytes(16, "little") for i in range(a, b)))
        raw[off - 16 * a:off - 16 * a + len(data)] = data
        # immediate: a deferred write would be lost by the next read-modify-write of the
        # same 16-byte entry (two 4-byte values side by side in one host call)
        for k, i in enumerate(range(a, b)):
            self.mem[i].value = Immediate(int.from_bytes(raw[16 * k:16 * k + 16], "little"))

    async def _idle(self) -> None:
        await Timer(10 * self.step, unit="ns")    # (one wait: ClockCycles is Python at each edge)
        await FallingEdge(self.dut.clk)          # (where every request ends)

    def serve(self) -> None:
        end = time.monotonic() + 30              # the manager failed before connecting
        while not select.select([self.sock], [], [], self.wait)[0]:
            if time.monotonic() > end:
                self.sock.close()
                return
            resume(self._idle)()                 # (another core's server goes on meanwhile)
        conn, _ = self.sock.accept()
        conn.settimeout(None)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        f = Stream(conn)
        t = self.t

        def get(fmt):
            n = struct.calcsize(fmt)
            b = f.read(n)
            if len(b) < n:
                raise EOFError
            return struct.unpack("<" + fmt, b)

        try:
            while True:
                # The board's clock runs also while nobody asks for anything, and the
                # daemon counts on it: with every program waiting for its slot, only the
                # time that passes opens the next one.
                while not select.select([conn], [], [], self.wait)[0]:
                    resume(self._idle)()
                op = f.read(1)
                if not op:
                    break
                self.requests += 1
                if op == b"I":
                    f.write(struct.pack("<QQ", *t.ddr_window(1 << BOARD["MEM_AW"])))
                elif op == b"R":
                    f.write(struct.pack("<I", t.read(get("I")[0])))
                elif op == b"W":
                    a, v = get("II")
                    t.write(a, v)
                    f.write(b"k")
                elif op == b"P":                 # a write with byte enables (D-079)
                    a, v, be = get("III")
                    t.write_be(a, v, be)
                    f.write(b"k")
                elif op == b"B":
                    a, n = get("II")
                    f.write(struct.pack(f"<{n}I", *t.read_block(a, n)))
                elif op == b"K":
                    a, n = get("II")
                    t.write_block(a, list(get(f"{n}I")))
                    f.write(b"k")
                elif op == b"D":
                    off, n = get("QI")
                    f.write(resume(self._ddr_read)(off, n))
                elif op == b"E":
                    off, n = get("QI")
                    resume(self._ddr_write)(off, f.read(n))
                    f.write(b"k")
                elif op == b"S":                    # the timeout in microseconds
                    ctx, us = get("II")
                    f.write(bytes([t.wait_stop(ctx, us / 1e6)]))
                else:
                    raise ValueError(f"bad request {op!r}")
                f.flush()
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()
            self.sock.close()


def _run_mgr(dut, t, args, env=None, opts=()):
    """Run wpu-mgr against the simulation; returns (exit code, stdout, stderr)."""
    srv = Server(dut, t)
    p = subprocess.Popen([str(MGR), "--sim", f"127.0.0.1:{srv.port}", *opts, *args],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env={**os.environ, **(env or {})})
    srv.serve()
    out, err = p.communicate(timeout=60)
    return p.returncode, out, err, srv.requests


def _model(prog: str, argv, stdin: bytes, env: dict | None = None):
    """The same program under the Python model: (status or trap name, output)."""
    from wpu.model import TrapError
    from wpu.wasi import run_model
    from wpu.wasi2 import Wasi2                 # serves preview 1 as well
    out: list[bytes] = []
    w = Wasi2(args=argv, env=env, stdin=stdin, stdout=out.append, stderr=out.append,
             clock=lambda: 1_800_000_000 * 10**9,
             random=lambda n: bytes((37 * i + 11) & 255 for i in range(n)))
    try:
        r = run_model((PROGS / f"{prog}.wasm").read_bytes(), w, max_pages=64)
    except TrapError as e:
        return e.code.name, b"".join(out)
    return r, b"".join(out)


@cocotb.test()
async def wasi_programs(dut):
    t = await _setup(dut)

    def body():
        bad = []
        for mode, opts, env in (("worker", (), {}), ("inproc", ("--inproc",), {}),
                                ("port", (), {"WPU_MGR_PORT_ONLY": "1"})):
            for prog, argv, stdin in CASES:
                (RUN / "stdin").write_bytes(stdin)
                code, out, err, nreq = _run_mgr(
                    dut, t, ["run", "--fixed", "--stats", "--stdin", str(RUN / "stdin"),
                             str(IMAGES / f"{prog}.wpu"), *argv[1:]], env, opts)
                want, want_out = _model(prog, argv, stdin)
                stats = err.decode().strip().splitlines()
                dut._log.info(f"{mode} {prog}: exit {code}, "
                              f"{nreq} requests; {stats[-1] if stats else ''}")
                if isinstance(want, int):
                    if (code, out) != (want, want_out):
                        bad.append((mode, prog, code, out[:300], want_out[:300], err[-300:]))
                elif not (code == 128 and want in err.decode()):   # a trap: exit 128, its name
                    bad.append((mode, prog, code, err[-300:]))
                if mode != "port" and "0 through the host port" not in err.decode():
                    bad.append((mode, prog, "fell back to the host port", err[-300:]))
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


def _wasmtime_files(d: Path) -> bytes:
    import wasmtime
    eng = wasmtime.Engine()
    store = wasmtime.Store(eng)
    cfg = wasmtime.WasiConfig()
    cfg.argv = ["files"]
    cfg.preopen_dir(str(d), "/data")
    out = RUN / "files-wasmtime.txt"
    cfg.stdout_file = cfg.stderr_file = str(out)
    store.set_wasi(cfg)
    linker = wasmtime.Linker(eng)
    linker.define_wasi()
    inst = linker.instantiate(store, wasmtime.Module.from_file(eng, str(PROGS / "files.wasm")))
    try:
        inst.exports(store)["_start"](store)
    except wasmtime.ExitTrap:
        pass
    return out.read_bytes()


@cocotb.test()
async def file_system(dut):
    import shutil
    t = await _setup(dut)

    def body():
        d = RUN / "fsdata"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
        want = _wasmtime_files(d)
        assert not any(d.iterdir())
        code, out, err, nreq = _run_mgr(dut, t, ["run", "--stats", "--dir", f"{d}::/data",
                                                 str(IMAGES / "files.wpu")])
        dut._log.info(f"files: exit {code}, {nreq} requests; {err.decode().strip()[-200:]}")
        assert (code, out) == (0, want), (code, out.decode()[-600:], err.decode()[-400:])
        assert not any(d.iterdir()), list(d.iterdir())

    await bridge(body)()


@cocotb.test()
async def wasi_p2(dut):
    import shutil
    sys.path.insert(0, str(ROOT / "tests" / "sw"))
    t = await _setup(dut)

    def body():
        bad = []
        for mode, opts, env in (("worker", (), {}), ("inproc", ("--inproc",), {}),
                                ("port", (), {"WPU_MGR_PORT_ONLY": "1"})):
            for prog, args, stdin in (("textstats", [], TEXT), ("textstats", [], b""), ("primes", ["60"], b"")):
                if mode != "worker" and not stdin:
                    continue
                (RUN / "stdin").write_bytes(stdin)
                code, out, err, nreq = _run_mgr(
                    dut, t, ["run", "--fixed", "--stats", "--stdin", str(RUN / "stdin"),
                             str(IMAGES / "p2" / f"{prog}.wpu"), *args], env, opts)
                want = _model(f"p2/{prog}", [prog, *args], stdin)
                dut._log.info(f"p2 {mode} {prog}: exit {code}, {nreq} requests; {err.decode().strip()[-200:]}")
                # (the model's output has stderr in it, in order: so has a failure's here)
                if code != want[0] or (code == 0 and out != want[1]):
                    bad.append((mode, prog, code, out[:300], want, err[-400:]))
        # cabi_realloc's own cases (tests/sw/p2_cases.py): it grows the memory, traps,
        # calls an import, gives bad addresses
        from p2_cases import ARGS, CASES, expected, write
        for name, img in write(IMAGES / "p2").items():
            args = ARGS[:20]                 # 21 blocks and argv[0]: two rounds
            code, out, err, nreq = _run_mgr(dut, t, ["run", "--stats", str(img), *args])
            want = CASES[name][2]
            dut._log.info(f"p2 {name}: exit {code}, {nreq} requests; {err.decode().strip()[-200:]}")
            ok = code == want if isinstance(want, int) else code == 128 and want in err.decode()
            if not ok or out != expected(name, [name, *args]):
                bad.append((name, code, want, out[-300:], err[-400:]))
        d = RUN / "fsdata2"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
        want = subprocess.run(["wasmtime", "run", "--dir", f"{d}::/data", str(PROGS / "p2/files.wasm")],
                              capture_output=True)
        assert want.returncode == 0 and not any(d.iterdir())
        code, out, err, nreq = _run_mgr(dut, t, ["run", "--stats", "--dir", f"{d}::/data",
                                                 str(IMAGES / "p2/files.wpu")])
        dut._log.info(f"p2 files: exit {code}, {nreq} requests; {err.decode().strip()[-200:]}")
        if (code, out) != (0, want.stdout):
            bad.append(("files", code, out.decode(), want.stdout.decode(), err[-400:]))
        if any(d.iterdir()):
            bad.append(("files left", list(d.iterdir())))
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


@cocotb.test()
async def demo(dut):
    t = await _setup(dut)

    def body():
        code, out, err, nreq = _run_mgr(dut, t, ["demo", "--quick", str(IMAGES)])
        for ln in out.decode().splitlines():
            dut._log.info(ln)
        assert code == 0 and b"R1 DEMO (native manager) PASS" in out, err[-800:]

    await bridge(body)()


@cocotb.test()
async def daemon(dut):
    """wpu-mgrd and wpu-run (D-069): the daemon on two contexts, four programs at once,
    programs sharing the contexts (`--isolate off`; `daemon_slots`: the core's slots).
    See `_daemon`."""
    await _daemon(dut, ["--isolate", "off"])


@cocotb.test()
async def daemon_slots(dut):
    """`daemon` in the core's slots (VERSION 11, `--isolate slots`, the default): each
    live program a domain, slots of 40,000 cycles, the switch in the daemon's pad (its
    stack limit plus 4,096: 8,192 cycles). Two
    contexts hold two live programs (a context each), so nothing is swapped: the others
    wait for room. The SIGSTOP pause halts a context outside its program's slot too."""
    await _daemon(dut, ["--isolate", "slots", "--slot-len", "40000"], want_swaps=False)


async def _daemon(dut, iso: list[str], want_swaps: bool = True):
    """wpu-mgrd and wpu-run (D-069): the daemon on two contexts, four programs at once,
    all four live (D-072): hello's stdin comes late, so its blocked read gives its
    context to a waiting program (parked, then swapped back in). One is a .wasm
    converted and cached by the client; each program's output and result as under
    the model. Then two clients killed while
    their programs spin (one of them first stopped with SIGSTOP and continued: its
    context halted and resumed): the daemon halts both contexts and runs the next
    program."""
    import shutil
    import signal
    import threading
    import time
    t = await _setup(dut)
    sock = RUN / "wpu.sock"
    cache = RUN / "cache"
    shutil.rmtree(cache, ignore_errors=True)
    sock.unlink(missing_ok=True)                 # a killed earlier run leaves it
    env = {"PATH": os.environ["PATH"], "WPU_SOCKET": str(sock), "WPU_NO_SANDBOX": "1",
           "XDG_CACHE_HOME": str(cache), "WPU_CONVERTER": str(ROOT / "tools" / "wpu_convert.py")}
    # WPU_DAEMON_RUNS=textstats,primes: only those programs, and no kills (debugging)
    only = [x for x in os.environ.get("WPU_DAEMON_RUNS", "").split(",") if x]
    quick = bool(only)
    runs = [  # path, args, stdin
        (PROGS / "hello.wasm", ["a1"], b"stdin line\n"),
        (IMAGES / "textstats.wpu", [], TEXT),
        (IMAGES / "primes.wpu", ["300"], b""),
        (IMAGES / "segments.wpu", [], b""),
        # WASI 0.2 (R3): its cabi_realloc runs inside host calls, swaps or not
        (IMAGES / "p2/textstats.wpu", [], TEXT),
    ]
    if only:
        runs = [r for r in runs if r[0].stem in only]

    def client(path, args, stdin=b""):
        return subprocess.Popen([str(MGR), "exec", "--stats", str(path), *args], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

    def body():
        srv = Server(dut, t)
        d = subprocess.Popen([str(MGR), "--sim", f"127.0.0.1:{srv.port}", "daemon", "--no-irq",
                              "--contexts", "2", "--alive", "4", "--socket", str(sock), *iso],
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "WPU_SWAP_CHECK": "1"})   # each swap-in read back
        bad = []
        log: list[str] = []

        # WPU_DAEMON_LOG: the daemon's log, as it comes (debugging)
        live = open(os.environ["WPU_DAEMON_LOG"], "w") if os.environ.get("WPU_DAEMON_LOG") else None

        def read_log():
            for ln in d.stderr:
                log.append(ln.rstrip())
                if live:
                    live.write(ln)
                    live.flush()
        threading.Thread(target=read_log, daemon=True).start()

        def clients():
            try:
                for _ in range(600):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                ps = [(r, client(r[0], r[1])) for r in runs]
                res = {}

                def talk(i, r, p):
                    if r[0].name == "hello.wasm":
                        # its stdin read blocks while others wait: parked (D-072)
                        time.sleep(5)
                    res[i] = p.communicate(r[2], timeout=1800)
                ths = [threading.Thread(target=talk, args=(i, r, p)) for i, (r, p) in enumerate(ps)]
                for x in ths:
                    x.start()
                for x in ths:
                    x.join()
                outs = [(r, res[i], p.returncode) for i, (r, p) in enumerate(ps)]
                for (path, args, stdin), (out, err), code in outs:
                    want, want_out = _model(path.stem, [path.name, *args], stdin, env)
                    dut._log.info(f"daemon {path.name}: exit {code}; {err.decode().strip()[-160:]}")
                    if isinstance(want, int):
                        if (code, out) != (want, want_out):
                            bad.append((path.name, code, out[:300], want_out[:300], err[-300:]))
                    elif not (code == 128 and want in err.decode()):
                        bad.append((path.name, code, err[-300:]))
                if quick:
                    return
                if len(list((cache / "wpu").glob("*.wpu"))) != 1:
                    bad.append(("cache", list(cache.iterdir())))
                # killed clients: their contexts are halted and given back
                spins = [client(IMAGES / "spin.wpu", []) for _ in range(2)]
                for p in spins:
                    p.stdin.close()
                # both running (each in its own context), then killed
                for _ in range(3600):
                    if sum("started" in ln for ln in log) == len(runs) + 2:
                        break
                    time.sleep(0.5)
                # one stopped (SIGSTOP) and continued: its context is halted, then
                # resumed. Were it not resumed, it would stay HALTED and end before
                # the kill below.
                spins[0].send_signal(signal.SIGSTOP)
                for _ in range(1200):
                    if any(ln.endswith(": paused") for ln in log):
                        break
                    time.sleep(0.5)
                spins[0].send_signal(signal.SIGCONT)
                for _ in range(1200):
                    if any(ln.endswith(": continued") for ln in log):
                        break
                    time.sleep(0.5)
                if not any(ln.endswith(": continued") for ln in log):
                    bad.append(("pause", [ln for ln in log if "pause" in ln or "contin" in ln]))
                time.sleep(5)
                if sum("ended" in ln for ln in log) != len(runs):
                    bad.append(("ended while paused", [ln for ln in log if "ended" in ln]))
                for p in spins:
                    p.send_signal(signal.SIGKILL)
                    p.wait()
                p = client(IMAGES / "primes.wpu", ["50"])
                out, err = p.communicate(b"", timeout=1800)
                want, want_out = _model("primes", ["primes.wpu", "50"], b"", env)
                dut._log.info(f"daemon after the kills: exit {p.returncode}; {err.decode().strip()[-160:]}")
                if (p.returncode, out) != (want, want_out):
                    bad.append(("after kills", p.returncode, out[:200], err[-300:]))
            except Exception as e:      # noqa: BLE001 - reported below
                bad.append(("clients", repr(e)))
            finally:
                d.send_signal(signal.SIGTERM)

        th = threading.Thread(target=clients)
        th.start()
        srv.serve()
        th.join()
        d.wait(timeout=60)
        for ln in log:
            dut._log.info(ln)
        if not quick and sum("ended: kind 3" in ln for ln in log) != 2:   # K_HALTED, the killed two
            bad.append(("halted", [ln for ln in log if "ended" in ln]))
        # four live programs on two contexts: they were swapped (D-072)
        swaps = [int(m.group(1)) for ln in log if "ended:" in ln and (m := re.search(r", (\d+) swaps\b", ln))]
        bad += [("swap", ln) for ln in log if ln.startswith("[swap]") and not ln.endswith(": ok")]
        if want_swaps and not quick and sum(swaps[:len(runs)]) == 0:
            bad.append(("no swaps", [ln for ln in log if "ended" in ln]))
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


@cocotb.test()
async def float_unit(dut):
    """A program that computes floats, through wpu-mgrd and wpu-run, on a core with the
    unit or without it (WPU_FPU=0; D-107, D-108). From its .wasm it runs either way, with
    the model's output: without the unit wpu-run converts it a second time, with
    software floats. An image that needs the unit is refused there, its reason given;
    one with software floats runs on both."""
    import shutil
    import threading
    import time
    t = await _setup(dut)
    sock, cache = RUN / "wpu.sock", RUN / "cache"
    shutil.rmtree(cache, ignore_errors=True)
    sock.unlink(missing_ok=True)
    conv = ROOT / "tools" / "wpu_convert.py"
    env = {"PATH": os.environ["PATH"], "WPU_SOCKET": str(sock), "WPU_NO_SANDBOX": "1",
           "XDG_CACHE_HOME": str(cache), "WPU_CONVERTER": str(conv)}
    wasm = PROGS / "textstats.wasm"
    img = {f: RUN / f"textstats-{f}.wpu" for f in ("unit", "soft")}
    for f, p in img.items():
        subprocess.run([sys.executable, str(conv), "--floats", f, str(wasm), "-o", str(p)], check=True,
                       stdout=subprocess.DEVNULL)
    want, out = _model("textstats", ["textstats"], TEXT)
    bad = []

    def body():
        srv = Server(dut, t)
        d = subprocess.Popen([str(MGR), "--sim", f"127.0.0.1:{srv.port}", "daemon", "--no-irq", "--contexts", "2",
                              "--alive", "2", "--socket", str(sock), "--isolate", "off"],
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        log: list[str] = []
        threading.Thread(target=lambda: log.extend(ln.rstrip() for ln in d.stderr), daemon=True).start()

        def clients():
            try:
                for _ in range(600):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                # the .wasm twice: converted, then from the cache
                for i, p in enumerate((wasm, wasm, img["unit"], img["soft"])):
                    c = subprocess.run([str(MGR), "exec", "--stats", str(p)], input=TEXT, capture_output=True,
                                       env=env, timeout=1800)
                    err = c.stderr.decode()
                    dut._log.info(f"{p.name}: exit {c.returncode}; {err.strip()[-160:]}")
                    if p == img["unit"] and not FPU:
                        ok = c.returncode not in (0, 128) and not c.stdout and "--floats soft" in err
                    else:
                        ok = (c.returncode, c.stdout) == (want, out)
                    if not ok:
                        bad.append((p.name, c.returncode, c.stdout[-200:], err[-300:]))
                    if (n := len(list((cache / "wpu").glob("*.wpu")))) != (1 if FPU else 2):
                        bad.append(("conversions", i, n))
            except Exception as e:      # noqa: BLE001 - reported below
                bad.append(("clients", repr(e)))
            finally:
                d.terminate()
        th = threading.Thread(target=clients)
        th.start()
        srv.serve()
        th.join()
        d.wait(timeout=60)
        for ln in log:
            dut._log.info(ln)

    await bridge(body)()
    assert not bad, bad


def comp_daemon(dut, t, d: Path, progs: dict, bad: list):
    """What `compositions` and `gate_calls` share: a daemon with compositions run one
    after another, then some at once, on few contexts. progs: name -> (its end, its
    output, its calls between programs), with name.wpu in d. `gates`: name -> how many of
    a lone composition's calls the core has to have made itself; "0": it may make none."""
    import threading
    import time
    sock = d / "wpu.sock"
    env = {"PATH": os.environ["PATH"], "WPU_SOCKET": str(sock), "WPU_NO_SANDBOX": "1"}

    def daemon(iso, alone, beside, contexts=2, gates=None):
        sock.unlink(missing_ok=True)    # (the clients wait for this daemon's)
        srv = Server(dut, t)
        sock.unlink(missing_ok=True)    # (the one before: clients wait for this daemon's)
        log: list[str] = []
        p = subprocess.Popen([str(MGR), "--sim", f"127.0.0.1:{srv.port}", "daemon", "--no-irq", "--contexts", str(contexts),
                              "--alive", "2", "--socket", str(sock), *iso], stdin=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, text=True, env={**os.environ, "WPU_SWAP_CHECK": "1"} | ({"WPU_GATES": "0"} if gates == "0" else {}))
        threading.Thread(target=lambda: log.extend(ln.rstrip() for ln in p.stderr), daemon=True).start()

        def run(name):
            c = subprocess.run([str(MGR), "exec", "--stats", str(d / f"{name}.wpu")], stdin=subprocess.DEVNULL,
                               capture_output=True, env=env, timeout=1800)
            end, out, calls = progs[name]
            err = c.stderr.decode()
            dut._log.info(f"composition {name}: exit {c.returncode}; {err.strip()[-120:]}")
            ok = c.returncode == end if isinstance(end, int) else c.returncode == 128 and end in err
            if not ok or c.stdout != out:
                bad.append((name, c.returncode, c.stdout, err[-300:], progs[name]))

        def clients():
            try:
                for _ in range(600):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                for name in alone:
                    run(name)
                # two at a time, on the same two contexts
                ths = [threading.Thread(target=run, args=(n,)) for n in beside]
                for x in ths:
                    x.start()
                for x in ths:
                    x.join()
            except Exception as e:      # noqa: BLE001 - reported below
                bad.append(("clients", repr(e)))
            finally:
                p.terminate()
        th = threading.Thread(target=clients)
        th.start()
        srv.serve()
        th.join()
        p.wait(timeout=60)
        for ln in log:
            if "swap]" not in ln and "[park]" not in ln:
                dut._log.info(ln)
        bad.extend(("swap", ln) for ln in log if ln.startswith("[swap]") and not ln.endswith(": ok"))
        bad.extend(("swap", ln) for ln in log if "not swapped out" in ln)
        ends = [(int(m.group(1)), int(m.group(2))) for ln in log
                if (m := re.search(r"(\d+) calls between programs, (\d+) made by the core", ln))]
        # (the daemon counts post-returns and destructors too, and a call the core made
        # and the manager finished counts twice)
        want = [progs[n][2] for n in alone]
        if len(ends) != len(alone) + len(beside) or any(sum(e) < w for e, w in zip(ends, want)):
            bad.append(("calls between programs", want, ends))
        for n, (_, core) in zip(alone, ends):
            if core if gates == "0" else core < (gates or {}).get(n, 0):
                bad.append(("calls made by the core", n, core, progs[n][2]))
    return daemon


@cocotb.test()
async def compositions(dut):
    """Compositions (R3 step B, D-098) under the daemon: programs of one component
    call each other through the client. Each ends as on the model; the ones over
    random types compare both memories (compose_cases.py). Two contexts, so programs
    of a composition are swapped (one has three), alone and beside another: programs
    sharing the contexts, then in the core's slots (as `daemon_slots`)."""
    import shutil
    sys.path.insert(0, str(ROOT))
    from tests.sw import compose_cases as cc
    sys.path.insert(0, str(ROOT / "tests" / "sw"))
    import p3_cases
    import p3_compose
    from wpu import compose
    t = await _setup(dut)
    d = RUN / "comp"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    progs = {}
    p3 = p3_cases.all_cases() | p3_compose.all_cases(slow=100)     # (the clients' clock is the host's)
    for name, (data, *want) in (cc.all_cases(range(-len(cc.EDGES), 6)) | p3).items():
        progs[name] = want
        (d / f"{name}.wpu").write_bytes(compose.file_bytes(data))

    bad: list = []
    daemon = comp_daemon(dut, t, d, progs, bad)

    def body():
        side = ["resource", "stream", "resource"]
        daemon(["--isolate", "off"], [x for x in progs if x not in p3], side)
        daemon(["--isolate", "slots", "--slot-len", "40000"], ["type-1", "trap"], side)
        # WASI 0.3's rules (R3 step C)
        daemon(["--isolate", "off"], list(p3), ["p3-timers", "resource", "p3-task-wait"])
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


@cocotb.test()
async def gate_calls(dut):
    """Calls the core makes itself between a composition's programs (R4 step A, D-105)
    under the daemon: functions of values, and of lists and strings that the callee copies
    itself (D-110), over random types, and three programs in a chain with host calls and a trap inside such calls. Each ends as on the model.
    Alone with a context for every program, nearly every call is the core's; with two
    contexts and others beside, programs are halted and swapped out in the middle of
    them and the manager finishes the calls, and what is left of a copy. At last the
    core makes no call, and every copy is the manager's."""
    import shutil
    sys.path.insert(0, str(ROOT))
    from tests.sw import compose_cases as cc
    from wpu import compose
    t = await _setup(dut)
    d = RUN / "gates"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    progs, least = {}, {}
    for name, (data, *want) in cc.gate_cases().items():
        progs[name] = want
        # (a program of lists: some of its functions take what only the client copies)
        ims = [im.direct for p in compose.link(data).progs for im in p.imports if im.kind == "call"]
        least[name] = 0.8 * want[2] * sum(ims) / len(ims) - 4 * ("list" in name)
        (d / f"{name}.wpu").write_bytes(compose.file_bytes(data))
    bad: list = []
    daemon = comp_daemon(dut, t, d, progs, bad)

    def body():
        side = ["chainlong", "lists1", "chain", "chaintrap", "lists2"]
        daemon(["--isolate", "off"], list(progs), side, contexts=3, gates=least)
        daemon(["--isolate", "off"], ["chain", "chaintrap"], side)
        daemon(["--isolate", "slots", "--slot-len", "40000"], ["chain", "values2", "lists0"], side, contexts=3)
        daemon(["--isolate", "off"], [x for x in progs if "list" in x], [], gates="0")
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


def _work(i: int) -> int:
    x = i
    for _ in range(16):
        x = (x * 6364136223846793005 + 1442695040888963407) & (1 << 64) - 1
    return x >> 40


def only_one() -> bool:
    """WPU_THREADS_ONLY: `daemon_threads` runs only some programs (debugging)."""
    return bool(os.environ.get("WPU_THREADS_ONLY"))


@cocotb.test()
async def daemon_threads(dut):
    """Threads through wpu-mgrd and wpu-run (R2 phase 3, D-080) on two contexts: the
    threaded programs of tests/sw/daemon_threads.py (waits kept and parked, timed
    waits, notifies the host finishes, memory.grow, the thread limit, a thread's exit
    and trap, _start returning) and pthreads (C, wasi-libc), each alone, then four at
    once. More threads than contexts: they queue, swap and park while they wait."""
    import shutil
    import signal
    import threading
    import time
    sys.path.insert(0, str(ROOT / "tests" / "sw"))
    from daemon_threads import PROGRAMS, write
    t = await _setup(dut)
    sock = RUN / "wpu-threads.sock"
    cache = RUN / "cache-threads"
    shutil.rmtree(cache, ignore_errors=True)
    sock.unlink(missing_ok=True)
    wasm = write(RUN / "threads")
    env = {"PATH": os.environ["PATH"], "WPU_SOCKET": str(sock), "WPU_NO_SANDBOX": "1",
           "XDG_CACHE_HOME": str(cache), "WPU_CONVERTER": str(ROOT / "tools" / "wpu_convert.py")}
    pth = ROOT / "build" / "board" / "wasi" / "pthreads.wasm"
    n_items = 60
    want_pth = (f"3 threads, {n_items} items ({n_items} by the workers): "
                f"sum {sum(_work(i) for i in range(n_items))}, correct\n").encode()

    def client(path, args=()):
        return subprocess.Popen([str(MGR), "exec", "--stats", str(path), *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

    def check(name, p, bad):
        out, err = p.communicate(timeout=3600)
        dut._log.info(f"threads {name}: exit {p.returncode}; {err.decode().strip()[-200:]}")
        if name == "pthreads":
            if (p.returncode, out) != (0, want_pth):
                bad.append((name, p.returncode, out[-300:], err[-300:]))
            return
        _, code, msg = PROGRAMS[name]
        if p.returncode != code or msg not in err.decode():
            bad.append((name, p.returncode, out[-200:], err[-300:]))

    def body():
        srv = Server(dut, t)
        d = subprocess.Popen([str(MGR), "--sim", f"127.0.0.1:{srv.port}", "daemon", "--no-irq",
                              "--contexts", "2", "--alive", "4", "--socket", str(sock),
                              "--isolate", "off"],   # programs share the contexts (D-089)
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "WPU_SWAP_CHECK": "1"})
        bad = []
        log: list[str] = []

        def read_log():
            for ln in d.stderr:
                log.append(ln.rstrip())
        threading.Thread(target=read_log, daemon=True).start()

        def clients():
            try:
                for _ in range(600):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                # WPU_THREADS_ONLY=a,b: only those (pthreads among them), each alone
                only = [x for x in os.environ.get("WPU_THREADS_ONLY", "").split(",") if x]
                order = ["t_timed", "t_return", "t_exit", "t_exit_parked", "t_trap", "t_timed_notify",
                         "t_wake", "t_grow", "t_many", "t_spin_notify"]
                for name in order:
                    if only and name not in only:
                        continue
                    t0 = time.time()
                    check(name, client(wasm[name]), bad)
                    dut._log.info(f"threads {name}: {time.time() - t0:.0f} s")
                if only and "pthreads" not in only:
                    pass
                elif pth.exists():
                    check("pthreads", client(pth, ["3", str(n_items)]), bad)
                else:
                    dut._log.warning(f"no {pth}: make it (wasi-sdk) to run pthreads here")
                # four at once: more threads than contexts, two programs' threads mixed
                both = [] if only else ["t_wake", "t_grow", "t_many", "t_timed_notify"]
                ps = [(n, client(wasm[n])) for n in both]
                for n, p in ps:
                    check(n, p, bad)
            except Exception as e:      # noqa: BLE001 - reported below
                bad.append(("clients", repr(e)))
            finally:
                d.send_signal(signal.SIGTERM)

        th = threading.Thread(target=clients)
        th.start()
        srv.serve()
        th.join()
        d.wait(timeout=60)
        for ln in log:
            dut._log.info(ln)
        bad += [("swap", ln) for ln in log if ln.startswith("[swap]") and not ln.endswith(": ok")]
        bad += [("filter", ln) for ln in log if "notify filter:" in ln]   # entries left over
        ended = [ln for ln in log if "ended:" in ln]
        if not only_one() and not any("waits kept" in ln and " 0 waits kept" not in ln for ln in ended):
            bad.append(("no wait was kept", ended))
        for b in bad:
            dut._log.error(repr(b))
        assert not bad

    await bridge(body)()


def test_mgr_verilator():
    from cocotb_tools.runner import get_results, get_runner
    BUILD.mkdir(parents=True, exist_ok=True)
    subprocess.run(["make", "-s", "wasi-progs"], cwd=ROOT, check=True)
    conv = [sys.executable, str(ROOT / "tools" / "wpu_convert.py"), "--floats", "unit" if FPU else "soft"]
    subprocess.run([*conv,
                    *[str(PROGS / f"{p}.wasm")
                      for p in sorted({c[0] for c in CASES} | {"spin", "files"})],
                    "-o", str(IMAGES)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([*conv,
                    *[str(PROGS / "p2" / f"{p}.wasm") for p in ("textstats", "primes", "files")],
                    "-o", str(IMAGES / "p2")], check=True, stdout=subprocess.DEVNULL)
    cargo = os.environ.get("CARGO", str(Path.home() / ".cargo" / "bin" / "cargo"))
    subprocess.run([cargo, "build", "-q", "--release"], cwd=MGR_DIR, check=True)
    runner = get_runner("verilator")
    runner.build(
        sources=[ROOT / "rtl/core/wpu_isa_pkg.sv", ROOT / "rtl/core/wpu_ram2.sv",
                 ROOT / "rtl/core/wpu_mcache.sv", ROOT / "rtl/core/wpu_icache.sv",
                 ROOT / "rtl/core/wpu_fpu.sv",
                 ROOT / "rtl/core/wpu_core.sv", ROOT / "rtl/shell/axi/axil_wpu.sv",
                 ROOT / "tests/rtl/wpu_ddr_sim.sv", ROOT / "tests/rtl/wpu_shell_tb.sv"],
        hdl_toplevel="wpu_shell_tb",
        parameters=dict(BOARD, BUILD_ID=BUILD_ID, FPU=int(FPU)),
        build_args=["-Wall", "-Wno-DECLFILENAME", "--assert", "-O3", "--timing",
                    "--timescale", "1ns/1ps", "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD,
        always=True,
    )


    # each test in a simulation of its own, WPU_JOBS at once (the longest first), its
    # log in build/sim/mgr/run-TEST/sim.log; WPU_TESTCASE=a,b picks some
    assert sorted(TESTS) == sorted(re.findall(r"@cocotb.test\(\)\nasync def (\w+)", Path(__file__).read_text()))
    names = [x for x in os.environ.get("WPU_TESTCASE", "").split(",") if x] or TESTS
    jobs = int(os.environ.get("WPU_JOBS", min(3, max(1, (os.cpu_count() or 2) - 1))))

    def one(name: str) -> str | None:
        run = BUILD / f"run-{name}"
        run.mkdir(exist_ok=True)
        (run / "results.xml").unlink(missing_ok=True)
        r = get_runner("verilator")
        try:
            r.test(hdl_toplevel="wpu_shell_tb", hdl_toplevel_lang="verilog", test_module="test_mgr",
                   test_dir=Path(__file__).parent, build_dir=BUILD, test_filter=rf"\.{name}$", extra_env={"WPU_RUN_DIR": str(run)},
                   results_xml=str(run / "results.xml"), log_file=run / "sim.log")
        except SystemExit:
            log = (run / "sim.log").read_text(errors="replace").splitlines()
            return f"{name}:\n" + "\n".join([ln[:1000] for ln in log if "ERROR" in ln][:20] or log[-20:])
        if get_results(run / "results.xml")[0] != 1:        # (a name that matches none runs none)
            return f"{name}: not one test ran"
        return None

    with ThreadPoolExecutor(jobs) as ex:
        bad = [e for e in ex.map(one, names) if e]
    assert not bad, "\n".join(bad)


# every cocotb test above, the longest first
TESTS = ["daemon_threads", "daemon", "daemon_slots", "wasi_programs", "compositions", "gate_calls", "wasi_p2",
         "file_system", "float_unit", "demo"]
