"""Minimal cycle-accurate AXI4-Lite master for cocotb 2.x testbenches.

Signals are looked up as ``<prefix>awaddr``, ``<prefix>awvalid`` and so on.
The master can delay AW relative to W (and the reverse) and can hold
BREADY/RREADY low for random cycles, so slaves are tested under the channel
orderings and backpressure the AXI spec allows.
"""

from __future__ import annotations

import random

from cocotb.triggers import ReadOnly, RisingEdge


class AxiLiteMaster:
    def __init__(self, dut, clk, prefix: str = "s_axil_", rng: random.Random | None = None,
                 max_delay: int = 0, timeout: int = 1000):
        self.clk = clk
        self.rng = rng or random.Random(0)
        self.max_delay = max_delay
        self.timeout = timeout
        self.s = {n: getattr(dut, prefix + n) for n in (
            "awaddr", "awvalid", "awready", "wdata", "wstrb", "wvalid", "wready",
            "bresp", "bvalid", "bready",
            "araddr", "arvalid", "arready", "rdata", "rresp", "rvalid", "rready")}
        for n in ("awvalid", "wvalid", "bready", "arvalid", "rready"):
            self.s[n].value = 0
        self.s["awaddr"].value = 0
        self.s["wdata"].value = 0
        self.s["wstrb"].value = 0
        self.s["araddr"].value = 0

    def _delay(self) -> int:
        return self.rng.randint(0, self.max_delay) if self.max_delay else 0

    @staticmethod
    def _hi(sig) -> bool:
        return int(sig.value) == 1

    async def write(self, addr: int, data: int, strb: int = 0xF) -> int:
        """Write one word; returns BRESP."""
        s = self.s
        aw_wait, w_wait, b_wait = self._delay(), self._delay(), self._delay()
        aw_done = w_done = False
        s["awaddr"].value = addr
        s["wdata"].value = data
        s["wstrb"].value = strb
        for _ in range(self.timeout):
            s["awvalid"].value = int(not aw_done and aw_wait == 0)
            s["wvalid"].value = int(not w_done and w_wait == 0)
            s["bready"].value = int(aw_done and w_done and b_wait == 0)
            await ReadOnly()
            aw_hs = self._hi(s["awvalid"]) and self._hi(s["awready"])
            w_hs = self._hi(s["wvalid"]) and self._hi(s["wready"])
            b_hs = self._hi(s["bvalid"]) and self._hi(s["bready"])
            resp = int(s["bresp"].value)
            await RisingEdge(self.clk)
            aw_done |= aw_hs
            w_done |= w_hs
            aw_wait = max(aw_wait - 1, 0)
            w_wait = max(w_wait - 1, 0)
            if aw_done and w_done:
                b_wait = max(b_wait - 1, 0)
            if b_hs:
                for n in ("awvalid", "wvalid", "bready"):
                    s[n].value = 0
                return resp
        raise TimeoutError(f"AXI-Lite write to 0x{addr:x} timed out")

    async def read(self, addr: int) -> tuple[int, int]:
        """Read one word; returns (RDATA, RRESP)."""
        s = self.s
        ar_wait, r_wait = self._delay(), self._delay()
        ar_done = False
        s["araddr"].value = addr
        for _ in range(self.timeout):
            s["arvalid"].value = int(not ar_done and ar_wait == 0)
            s["rready"].value = int(ar_done and r_wait == 0)
            await ReadOnly()
            ar_hs = self._hi(s["arvalid"]) and self._hi(s["arready"])
            r_hs = self._hi(s["rvalid"]) and self._hi(s["rready"])
            data, resp = int(s["rdata"].value), int(s["rresp"].value)
            await RisingEdge(self.clk)
            ar_done |= ar_hs
            ar_wait = max(ar_wait - 1, 0)
            if ar_done:
                r_wait = max(r_wait - 1, 0)
            if r_hs:
                s["arvalid"].value = 0
                s["rready"].value = 0
                return data, resp
        raise TimeoutError(f"AXI-Lite read from 0x{addr:x} timed out")
