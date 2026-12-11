#!/usr/bin/env python3
"""M0 "hello PL" check. Runs ON THE BOARD, as root, in the PYNQ venv:

    sudo bash -c 'source /etc/profile.d/pynq_venv.sh; source /etc/profile.d/xrt_setup.sh; python3 hello_pl.py hello.bit <build_id_hex>'

Loads the overlay, then reads and writes every register of axil_hello through
MMIO and compares with the expected values. Exit status 0 means all passed.
"""

from __future__ import annotations

import random
import sys
import time

from pynq import MMIO, Overlay

ID, VERSION = 0x57505530, 0x00000001
R_ID, R_VERSION, R_BUILD, R_SCRATCH = 0x00, 0x04, 0x08, 0x0C
R_CYC_LO, R_CYC_HI, R_A, R_B, R_SUM = 0x10, 0x14, 0x18, 0x1C, 0x20
M32 = 0xFFFF_FFFF


def main() -> int:
    bit, build_id = sys.argv[1], int(sys.argv[2], 16)
    failures = 0

    def check(name: str, got: int, want: int) -> None:
        nonlocal failures
        ok = got == want
        failures += not ok
        if not ok or name.startswith("!"):
            print(f"  {'ok  ' if ok else 'FAIL'} {name.lstrip('!')}: got 0x{got:08x}, want 0x{want:08x}")

    t0 = time.monotonic()
    ol = Overlay(bit)
    print(f"overlay loaded in {time.monotonic() - t0:.2f} s; IPs: {sorted(ol.ip_dict)}")
    ip = ol.ip_dict["hello_0"]
    base, size = ip["phys_addr"], ip["addr_range"]
    print(f"hello_0 at 0x{base:x}, {size} bytes")
    mm = MMIO(base, size)

    check("!ID", mm.read(R_ID), ID)
    check("!VERSION", mm.read(R_VERSION), VERSION)
    check("!BUILD", mm.read(R_BUILD), build_id)

    rng = random.Random(1)
    n = 10_000
    for _ in range(n):
        v = rng.getrandbits(32)
        mm.write(R_SCRATCH, v)
        check("SCRATCH", mm.read(R_SCRATCH), v)
    for _ in range(n):
        a, b = rng.getrandbits(32), rng.getrandbits(32)
        mm.write(R_A, a)
        mm.write(R_B, b)
        check("SUM", mm.read(R_SUM), (a + b) & M32)
    print(f"  {'ok  ' if failures == 0 else 'FAIL'} {n} SCRATCH round trips and {n} A+B sums")

    def cycles() -> int:
        lo = mm.read(R_CYC_LO)
        return (mm.read(R_CYC_HI) << 32) | lo

    c0, t0 = cycles(), time.monotonic()
    time.sleep(1.0)
    c1, t1 = cycles(), time.monotonic()
    mhz = (c1 - c0) / (t1 - t0) / 1e6
    clk_ok = abs(mhz - 100.0) < 1.0
    failures += not clk_ok
    print(f"  {'ok  ' if clk_ok else 'FAIL'} PL clock measured with the cycle counter: {mhz:.2f} MHz (want 100)")

    n = 20_000
    t0 = time.monotonic()
    for _ in range(n):
        mm.read(R_SCRATCH)
    us = (time.monotonic() - t0) / n * 1e6
    print(f"  info MMIO read from Python: {us:.2f} us each (includes Python overhead)")

    print("PASS" if failures == 0 else f"FAIL ({failures} mismatches)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
