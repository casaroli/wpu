"""Two cores under one daemon (R4 step C, D-111): `wpu_cores_tb.sv`, the board's two-core
build with one simulated memory. The daemon has a connection to each core (`--sim A,B`) and
keeps the programs' memory in buffers of their own, as on the board.

- two_cores: programs started together run on both cores and end as on the model.
- balance: a core left without programs takes one from the core with two.
- moves: programs, threads and compositions go on moving between the cores while they
  run (WPU_MOVE_EVERY) and end as on the model; every swap-in is read back.
- users: with `--isolate users` (D-113), every program a user of its own, starting, ending and
  moving: in no cycle do both cores have a program's slot open.

    .venv/bin/pytest -q tests/rtl/test_cores.py          (WPU_TESTCASE, WPU_JOBS as test_mgr.py)
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "sw"), str(ROOT / "tests"), str(ROOT / "tests" / "sw"), str(Path(__file__).parent)]

import cocotb  # noqa: E402
from cocotb.triggers import ClockCycles  # noqa: E402

BUILD = ROOT / "build" / "sim" / "cores"
RUN = Path(os.environ.get("WPU_RUN_DIR", BUILD))
IMAGES = BUILD / "wpu"
CORES = 2
# a core as in boards/ultra96v2/wpu/build.tcl with two of them
PARAMS = {"NCTX": 2, "CODE_AW": 23, "STACK_AW": 13, "CSTACK_AW": 10, "GLOBALS_AW": 9, "TABLE_AW": 11,
          "MEM_AW": 26, "CACHE_AW": 9, "IC_AW": 9, "NBP": 1, "NWP": 1, "NKW": 4}
SLOT = ["--slot-len", "40000"]


class Side:
    """Core k's half of the top level, under the names of `wpu_shell_tb`."""

    def __init__(self, dut, k: int):
        self._dut, self._k = dut, k

    def __getattr__(self, name: str):
        h = getattr(self._dut, name)
        return h[self._k] if name.startswith("s_axil_") or name == "o_run" else h


class Daemon:
    """The daemon on both cores, its log, and clients."""

    def __init__(self, dut, ports, env: dict, isolate: str):
        self.dut = dut
        self.sock, self.cache = RUN / "wpu.sock", RUN / "cache"
        self.sock.unlink(missing_ok=True)
        shutil.rmtree(self.cache, ignore_errors=True)
        self.env = client_env()
        self.log: list[str] = []
        self.bad: list = []
        from test_mgr import MGR
        self.mgr = str(MGR)
        self.p = subprocess.Popen([self.mgr, "--sim", ",".join(f"127.0.0.1:{x}" for x in ports), "daemon", "--no-irq",
                                   "--socket", str(self.sock), "--isolate", isolate, *SLOT], stdin=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "WPU_SWAP_CHECK": "1", "WPU_MOVE_WAIT": "120", **env})
        live = open(RUN / "daemon.log", "w")

        def read():
            for ln in self.p.stderr:
                self.log.append(ln.rstrip())
                live.write(ln)
                live.flush()
        threading.Thread(target=read, daemon=True).start()

    def start(self, path, *args) -> subprocess.Popen:
        return subprocess.Popen([self.mgr, "exec", "--stats", str(path), *args], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)

    def until(self, what, seconds: float = 900) -> bool:
        """Wait until `what` (a function of the log) holds."""
        end = time.time() + seconds
        while time.time() < end:
            if what(self.log):
                return True
            time.sleep(0.1)
        self.bad.append(("waited in vain", self.log[-20:]))
        return False

    def spin(self) -> subprocess.Popen:
        """A program that only computes, once it runs."""
        n = sum("started" in ln for ln in self.log)
        p = self.start(IMAGES / "spin.wpu")
        p.stdin.close()
        self.until(lambda log: sum("started" in ln for ln in log) > n)
        return p

    def check(self, name: str, p: subprocess.Popen, want, stdin: bytes = b"") -> None:
        """Program p ends with want = (status or trap name, output, or None for any)."""
        out, err = p.communicate(stdin, timeout=3600)
        err = err.decode()
        self.dut._log.info(f"{name}: exit {p.returncode}; {err.strip()[-170:]}")
        end, text = want
        ok = p.returncode == end if isinstance(end, int) else p.returncode == 128 and end in err
        if not ok or text is not None and out != text:
            self.bad.append((name, p.returncode, out[-300:], err[-300:], want))

    def moved(self) -> int:
        return sum(": moved from core" in ln for ln in self.log)


async def _with_daemon(dut, script, env: dict | None = None, isolate: str = "slots"):
    """`script(daemon)` beside a daemon on both cores; returns the daemon after its end."""
    from tests.common.simcore import run_jobs
    from test_mgr import Server
    from test_shell import AxiSim
    sides = [Side(dut, k) for k in range(CORES)]
    for d in sides:
        for s in ("awvalid", "wvalid", "bready", "arvalid", "rready", "awaddr", "araddr", "wdata", "wstrb"):
            getattr(d, "s_axil_" + s).value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 2)
    # (a server that waits holds the simulation up, the other core's too: so never for long)
    srvs = [Server(d, AxiSim(d), wait=0, step=200) for d in sides]
    dm = Daemon(dut, [s.port for s in srvs], env or {}, isolate)

    def go():
        try:
            for _ in range(600):
                if dm.sock.exists():
                    break
                time.sleep(0.1)
            script(dm)
        except Exception as e:          # noqa: BLE001 - reported below
            dm.bad.append(("script", repr(e)))
        finally:
            dm.p.send_signal(signal.SIGTERM)
    th = threading.Thread(target=go)
    th.start()
    await run_jobs([s.serve for s in srvs])
    th.join()
    dm.p.wait(timeout=60)
    dm.open, dm.both = [int(dut.o_open[k].value) for k in range(CORES)], int(dut.o_both.value)
    dut._log.info(f"cycles with a program's slot open: {dm.open}, on both cores at once {dm.both}")
    for ln in dm.log:
        if "swap]" not in ln and "[park]" not in ln:
            dut._log.info(ln)
    dm.bad += [("swap", ln) for ln in dm.log if ln.startswith("[swap]") and not ln.endswith(": ok")]
    dm.bad += [("daemon", ln) for ln in dm.log if "notify filter:" in ln or "panicked" in ln or "did not drain" in ln]
    for b in dm.bad:
        dut._log.error(repr(b))
    assert not dm.bad
    return dm


def client_env() -> dict:
    return {"PATH": os.environ["PATH"], "WPU_SOCKET": str(RUN / "wpu.sock"), "WPU_NO_SANDBOX": "1",
            "XDG_CACHE_HOME": str(RUN / "cache"), "WPU_CONVERTER": str(ROOT / "tools" / "wpu_convert.py")}


def _programs() -> list:
    """(name, path, arguments, stdin, what it comes to)"""
    env = client_env()                          # (hello prints it)
    from test_mgr import PROGS, TEXT, _model
    runs = [("hello.wasm", PROGS / "hello.wasm", ["a1"], b"stdin line\n"),
            ("textstats", IMAGES / "textstats.wpu", [], TEXT),
            ("primes", IMAGES / "primes.wpu", ["300"], b""),
            ("segments", IMAGES / "segments.wpu", [], b""),
            ("p2/textstats", IMAGES / "p2/textstats.wpu", [], TEXT)]
    return [(n, p, a, i, _model(n.removesuffix(".wasm"), [p.name, *a], i, env)) for n, p, a, i in runs]


def _want(want) -> tuple:
    return want if isinstance(want[0], int) else (want[0], None)       # (a trap: its name)


@cocotb.test()
async def two_cores(dut):
    runs = _programs()

    def script(d):
        ps = [(r, d.start(r[1], *r[2])) for r in runs]
        ths = [threading.Thread(target=d.check, args=(n, p, _want(w), i)) for (n, _, _, i, w), p in ps]
        for x in ths:
            x.start()
        for x in ths:
            x.join()
    dm = await _with_daemon(dut, script)
    on = {m[1] for ln in dm.log if "started" in ln and (m := re.search(r" core (\d)", ln))}
    assert on == {"0", "1"}, on
    assert any("2 cores" in ln for ln in dm.log), dm.log[:5]
    assert dm.both > 0                              # (what `users` counts)


@cocotb.test()
async def balance(dut):
    """Two programs on core 0, one on core 1 that is killed: one of the two moves there. Then
    both cores have one: neither moves again."""
    from test_mgr import _model
    want = _model("primes", ["primes.wpu", "1500"], b"")

    def script(d):
        a = d.spin()                                # (core 0)
        b = d.spin()                                # (core 1)
        c = d.start(IMAGES / "primes.wpu", "1500")  # (core 0: the first of equals)
        d.until(lambda log: sum("started" in ln for ln in log) == 3)
        b.kill()
        b.wait()
        d.until(lambda log: any(": moved from core 0 to 1" in ln for ln in log))
        d.check("primes", c, want)
        a.kill()
        a.wait()
    dm = await _with_daemon(dut, script)
    assert dm.moved() == 1, [ln for ln in dm.log if "moved" in ln]


def _moving(names, programs, moves=0):
    """A script: each of `names` alone and moving, then all at once; then again one by one until there
    were `moves` moves (a program moves only when the other core has room: how often is chance)."""
    def script(d):
        def run(n):
            path, args, stdin, want = programs[n]
            d.check(n, d.start(path, *args), _want(want), stdin)
        for n in names:
            run(n)
        ths = [threading.Thread(target=run, args=(n,)) for n in names]
        for x in ths:
            x.start()
        for x in ths:
            x.join()
        for n in names * 3:
            if d.moved() >= moves:
                break
            run(n)
    return script


@cocotb.test()
async def moves(dut):
    programs = {n: (p, a, i, w) for n, p, a, i, w in _programs()}
    dm = await _with_daemon(dut, _moving(list(programs), programs, 11), {"WPU_MOVE_EVERY": "2"})
    assert dm.moved() > 10, dm.moved()


@cocotb.test()
async def users(dut):
    programs = {n: (p, a, i, w) for n, p, a, i, w in _programs()}
    dm = await _with_daemon(dut, _moving(list(programs), programs, 6), {"WPU_MOVE_EVERY": "2", "WPU_EACH_A_USER": "1"},
                            isolate="users")
    assert dm.moved() > 5, dm.moved()
    assert min(dm.open) > 0 and dm.both == 0, (dm.open, dm.both)


@cocotb.test()
async def moves_threads(dut):
    from daemon_threads import PROGRAMS, write
    wasm = write(RUN / "threads")
    names = ["t_timed", "t_exit_parked", "t_timed_notify", "t_wake", "t_grow", "t_many", "t_share", "t_spin_notify"]
    programs = {n: (wasm[n], [], b"", (PROGRAMS[n][1], None)) for n in names}
    dm = await _with_daemon(dut, _moving(names, programs), {"WPU_MOVE_EVERY": "2"})
    assert dm.moved() > 10, dm.moved()


@cocotb.test()
async def spread(dut):
    """Threads of one program on both cores (R4 step E): alone it goes there, and is as right as on one; it
    makes room when another program comes, and goes back there when that ended."""
    from daemon_threads import PROGRAMS, write
    wasm = write(RUN / "threads")

    def script(d):
        def both(n):
            return lambda log: sum("to cores 0 and 1" in ln for ln in log) >= n
        for n in ("t_wake", "t_timed_notify", "t_grow", "t_many", "t_exit", "t_exit_parked", "t_trap", "t_share"):
            d.check(n, d.start(wasm[n]), (PROGRAMS[n][1], None))
        n = sum("to cores 0 and 1" in ln for ln in d.log)
        p = d.start(wasm["t_share"])
        d.until(both(n + 1))
        x = d.spin()                                # another program: the one with threads makes room
        d.until(lambda log: any("from cores 0 and 1 to core" in ln for ln in log))
        x.kill()
        x.wait()
        d.check("t_share, beside another", p, (0, None))
    dm = await _with_daemon(dut, script)
    assert sum("to cores 0 and 1" in ln for ln in dm.log) >= 3, [ln for ln in dm.log if "to core" in ln]


@cocotb.test()
async def moves_compositions(dut):
    from tests.sw import compose_cases as cc
    from wpu import compose
    d = RUN / "comp"
    d.mkdir(exist_ok=True)
    programs = {}
    for name, (data, *want) in cc.gate_cases().items():
        if name in ("chain", "chainlong", "chaintrap", "lists1", "values2"):
            (d / f"{name}.wpu").write_bytes(compose.file_bytes(data))
            programs[name] = (d / f"{name}.wpu", [], b"", (want[0], want[1]))
    dm = await _with_daemon(dut, _moving(list(programs), programs), {"WPU_MOVE_EVERY": "2"})
    assert dm.moved() > 10, dm.moved()


# every test above, the longest first
TESTS = ["moves_threads", "spread", "moves_compositions", "moves", "users", "two_cores", "balance"]


def test_cores_verilator():
    from cocotb_tools.runner import get_results, get_runner
    from test_mgr import MGR_DIR, PROGS
    BUILD.mkdir(parents=True, exist_ok=True)
    subprocess.run(["make", "-s", "wasi-progs"], cwd=ROOT, check=True)
    conv = [sys.executable, str(ROOT / "tools" / "wpu_convert.py"), "--floats", "unit"]
    for sub, progs in (("", ("textstats", "primes", "segments", "spin")), ("p2", ("textstats",))):
        subprocess.run([*conv, *[str(PROGS / sub / f"{p}.wasm") for p in progs], "-o", str(IMAGES / sub)],
                       check=True, stdout=subprocess.DEVNULL)
    cargo = os.environ.get("CARGO", str(Path.home() / ".cargo" / "bin" / "cargo"))
    subprocess.run([cargo, "build", "-q", "--release"], cwd=MGR_DIR, check=True)
    get_runner("verilator").build(
        sources=[ROOT / f"rtl/core/{f}.sv" for f in ("wpu_isa_pkg", "wpu_ram2", "wpu_mcache", "wpu_icache", "wpu_fpu",
                                                      "wpu_core")]
        + [ROOT / "rtl/shell/axi/axil_wpu.sv", ROOT / "tests/rtl/wpu_ddr_ports_sim.sv", ROOT / "tests/rtl/wpu_cores_tb.sv"],
        hdl_toplevel="wpu_cores_tb", parameters=dict(PARAMS, CORES=CORES),
        build_args=["-Wall", "-Wno-DECLFILENAME", "--assert", "-O3", "--timing", "--timescale", "1ns/1ps",
                    "--x-assign", "unique", "--x-initial", "unique"],
        build_dir=BUILD, always=True)
    assert sorted(TESTS) == sorted(re.findall(r"@cocotb.test\(\)\nasync def (\w+)", Path(__file__).read_text()))
    names = [x for x in os.environ.get("WPU_TESTCASE", "").split(",") if x] or TESTS
    jobs = int(os.environ.get("WPU_JOBS", min(3, max(1, (os.cpu_count() or 2) - 1))))

    def one(name: str) -> str | None:
        run = BUILD / f"run-{name}"
        run.mkdir(exist_ok=True)
        (run / "results.xml").unlink(missing_ok=True)
        try:
            get_runner("verilator").test(
                hdl_toplevel="wpu_cores_tb", hdl_toplevel_lang="verilog", test_module="test_cores",
                test_dir=Path(__file__).parent, build_dir=BUILD, test_filter=rf"\.{name}$",
                extra_env={"WPU_RUN_DIR": str(run)}, results_xml=str(run / "results.xml"), log_file=run / "sim.log")
        except SystemExit:
            log = (run / "sim.log").read_text(errors="replace").splitlines()
            return f"{name}:\n" + "\n".join([ln[:1000] for ln in log if "ERROR" in ln][:20] or log[-20:])
        if get_results(run / "results.xml")[0] != 1:
            return f"{name}: not one test ran"
        return None

    with ThreadPoolExecutor(jobs) as ex:
        bad = [e for e in ex.map(one, names) if e]
    assert not bad, "\n".join(bad)
