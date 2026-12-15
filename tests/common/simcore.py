"""Simulation glue: the board's manager (wpu.device) driving rtl/core/wpu_core.sv in cocotb.

`PortSim` is a `wpu.device.Transport` on the core's request/acknowledge host port.
The manager code is synchronous; each context's job runs in a cocotb `bridge` thread
and every bus access goes back to the simulator through `resume`, so several
contexts' jobs run side by side exactly as threads do on the board
(`wpu.device.run_parallel`).

`TraceDemux` splits the simulation commit log (`@<ctx> <line>`) by context, so each
job compares its own lines with its model (lockstep, D-024).
"""

from __future__ import annotations

from pathlib import Path

from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles, Combine, FallingEdge, First, Lock, Timer
from cocotb.utils import get_sim_time

from wpu.device import M32, Transport


class PortSim(Transport):
    """The core's host port, driven from bridge threads (one transaction at a time)."""

    def __init__(self, dut):
        self.dut = dut
        self.clk = dut.clk
        self.lock = Lock()
        self.ops = 0

    def ddr_window(self, win: int) -> tuple[int, int]:
        return 0, win                         # tests/rtl/wpu_ddr_sim.sv at address 0

    async def _xfer(self, we: bool, addr: int, data: int = 0, be: int = 0xF) -> int:
        d = self.dut
        async with self.lock:
            await FallingEdge(self.clk)
            d.h_valid.value = 1
            d.h_we.value = int(we)
            d.h_addr.value = addr
            d.h_wdata.value = data & M32
            d.h_be.value = be
            while True:
                await FallingEdge(self.clk)
                if d.h_ready.value:
                    break
            d.h_valid.value = 0
            v = int(d.h_rdata.value)
        self.ops += 1
        return v

    async def _read_block(self, addr: int, n: int) -> list[int]:
        return [await self._xfer(False, addr + 4 * i) for i in range(n)]

    async def _write_block(self, addr: int, words) -> None:
        for i, w in enumerate(words):
            await self._xfer(True, addr + 4 * i, w)

    async def _wait_stop(self, ctx: int, cycles: int) -> bool:
        end = get_sim_time("ns") + 10 * cycles
        while (int(self.dut.o_run.value) >> ctx) & 1:
            left = end - get_sim_time("ns")
            if left <= 0:
                return False
            await First(self.dut.o_run.value_change, Timer(left, unit="ns"))
        return True

    async def _wait_any(self, mask: int, cycles: int) -> int:
        end = get_sim_time("ns") + 10 * cycles
        while True:
            down = mask & ~int(self.dut.o_run.value)
            left = end - get_sim_time("ns")
            if down or left <= 0:
                return down
            await First(self.dut.o_run.value_change, Timer(left, unit="ns"))

    async def _now(self) -> float:
        return get_sim_time("ns") / 1e9

    # blocking API (wpu.device.Transport)
    def read(self, addr: int) -> int:
        return resume(self._xfer)(False, addr)

    def write(self, addr: int, value: int) -> None:
        resume(self._xfer)(True, addr, value)

    def read_block(self, addr: int, n: int) -> list[int]:
        return resume(self._read_block)(addr, n)

    def write_be(self, addr: int, value: int, be: int) -> None:
        resume(self._xfer)(True, addr, value, be)

    def write_block(self, addr: int, words) -> None:
        resume(self._write_block)(addr, list(words))

    def wait_stop(self, ctx: int, timeout_s: float) -> bool:
        return resume(self._wait_stop)(ctx, int(min(timeout_s, 5.0) * 100e6))

    def wait_any(self, mask: int, timeout_s: float) -> int:
        return resume(self._wait_any)(mask, max(1, int(min(timeout_s, 5.0) * 100e6)))

    def now(self) -> float:
        """Simulated seconds: deadlines (timed waits) follow the simulation's clock."""
        return resume(self._now)()


async def reset(dut, port_signals: bool = True) -> None:
    if port_signals:
        dut.h_valid.value = 0
        dut.h_we.value = 0
        dut.h_addr.value = 0
        dut.h_wdata.value = 0
        dut.h_be.value = 0xF
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 3)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 2)


class TraceDemux:
    """Reads the RTL commit log as it grows and hands each context its own lines."""

    def __init__(self, path: Path | None):
        import threading
        self.f = open(path) if path else None
        self.rest = ""
        self.lines: dict[int, list[str]] = {}
        self.mu = threading.Lock()          # one reader per job thread, one shared file

    def _poll(self) -> None:
        if not self.f:
            return
        data = self.rest + self.f.read()
        cut = data.rfind("\n") + 1
        self.rest = data[cut:]
        for line in data[:cut].splitlines():
            if line.startswith("@"):
                c = int(line[1:line.index(" ")])
                self.lines.setdefault(c, []).append(line)

    def take(self, ctx: int) -> list[str]:
        """The lines of context ctx since the last call."""
        with self.mu:
            self._poll()
            return self.lines.pop(ctx, [])

    def reader(self, ctx: int):
        return lambda: self.take(ctx)


async def run_jobs(fns) -> list:
    """Run blocking manager functions side by side (one bridge thread each)."""
    import cocotb
    tasks = [cocotb.start_soon(bridge(f)()) for f in fns]
    await Combine(*tasks)
    return [t.result() for t in tasks]
