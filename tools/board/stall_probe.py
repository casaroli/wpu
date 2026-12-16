#!/usr/bin/env python3
"""Evidence from a stalled Ultra96, over JTAG, before any reset (docs/hardware/ultra96-v2.md).

In the third hang (docs/r2.md §4) the A53s' memory accesses stalled for six minutes and
the board carried on by itself right after the first JTAG accesses through the AXI port.
This probe first looks without touching memory, then touches one thing at a time and
pings the board after each, so the access that ends a stall can be named. Then it reads
the kernel's log out of DDR (it holds what never reached the console or the journal).

  stall_probe.py [--board 192.168.3.1] [--out DIR] [--wait 20] [--settle 60]

Stages, each logged with the time:
  0  the cores through the debug port (APB-AP, no memory access): power and debug state,
     three sampled PCs each, whether the pipeline advances; then --settle s of pings
  1  OCM                      AXI port, low-power domain, not DDR
  2  CRL_APB                  a low-power-domain register
  3  CRF_APB                  a full-power-domain register
  4  DDR
  5  the WPU's ID register    the PL, through HPM0
  6  the kernel log (DDR), the WPU's registers, the PS's error registers
After each of stages 1..5 it pings for --wait s and records whether the board answers.

The log's physical addresses are this kernel's (5.15.19-xilinx-v2022.1, PYNQ 3.0.1,
LOG_BUF_SHIFT 16, no KASLR), found from the third hang's dump; the parser checks them.
Look up sampled PCs afterwards in /proc/kallsyms (kernel) or the daemon's binary (user).
"""
import argparse
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

XSDB_ENV = os.path.expanduser("~/Xilinx/2025.1/Vivado/settings64.sh")
CORE_DBG = [0x80410000 + 0x100000 * n for n in range(4)]   # A53 debug, in the APB-AP's space
INFOS, NREC, INFO_SZ = 0x015E7E40, 2048, 88                 # struct printk_info[2048]
DESCS, DESC_SZ = 0x01613E40, 24                             # struct prb_desc[2048]
TEXT, TEXT_SZ = 0x016D32E0, 0x10000                         # __log_buf, 64 KiB
STAGES = [("OCM", 0xFFFC0000), ("CRL_APB", 0xFF5E0000), ("CRF_APB", 0xFD1A0044),
          ("DDR", 0x00100000), ("WPU ID", 0xA0000000)]
# Full-power-domain registers read while still stalled, before the DDR read: a register read in that
# domain did not end a stall. DDRC PSTAT has a busy bit per port for reads (0..5) and writes (16..21);
# DBGCAM gives the controller's queue depths and whether its queues are empty.
WPU_STALLED = [("CUR", 0x034), ("SWITCHES", 0x044), ("FILL_BUSY", 0x048), ("CYC_LO", 0x028),
               ("CYC_LO", 0x028), ("SWAIT", 0x078), ("IRQ_PEND", 0x06C)]
STALLED = [("DDRC_STAT", 0xFD070004), ("DDRC_PSTAT", 0xFD0703FC), ("DDRC_DBGCAM", 0xFD070308),
           ("DDRC_DBGSTAT", 0xFD07030C), ("DDRC_PWRCTL", 0xFD070030), ("CCI_STATUS", 0xFD6E000C),
           ("CCI_IMPRECISE", 0xFD6E0010), ("AFI_HP0_ISTS", 0xFD380E00)]
# The DDR AXI performance monitor's ten counters (tools/board/stall/apm.c sets them up;
# `apm start 1:0 1:10 1:9 1:1 1:11 2:0 2:10 2:9 2:1 2:11` counts, for ports 1 and 2, write
# transactions, WLASTs, BVALIDs, read transactions and RLASTs).
STALLED += [(f"APM{i}", 0xFD0B0100 + 16 * i) for i in range(10)]

log_f = None


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    log_f.write(line + "\n")
    log_f.flush()


def xsdb(tcl, out, timeout=300):
    """Run a Tcl script in xsdb (connected, PSU target selected); return its output."""
    script = out / "probe.tcl"
    script.write_text("connect\ntargets -set -filter {name =~ \"PSU\"}\n" + tcl + "\ndisconnect\n")
    r = subprocess.run(["bash", "-c", f"source {XSDB_ENV} >/dev/null 2>&1; xsdb {script}"],
                       capture_output=True, text=True, timeout=timeout)
    keep = [ln for ln in (r.stdout + r.stderr).splitlines()
            if ln.strip() and not ln.startswith(("INFO", "*", "attempting", "  **", "    **"))]
    return "\n".join(keep)


def ping(host):
    return subprocess.run(["ping", "-c", "1", "-W", "1", host], capture_output=True).returncode == 0


def watch(host, seconds):
    """Ping once a second for `seconds`; the elapsed time of the first answer, or None."""
    t0 = time.time()
    while time.time() - t0 < seconds:
        if ping(host):
            return time.time() - t0
        time.sleep(max(0.0, 1 - (time.time() - t0) % 1))
    return None


TCL_RD = 'proc rd {ap a} { if {[catch {mrd -force -arm-ap $ap -value $a} v]} { return "ERR" }; ' \
         'return [format 0x%08x $v] }\n'


def stage0(out):
    tcl = TCL_RD
    for n, b in enumerate(CORE_DBG):
        tcl += (f'set s "core {n}: EDPRSR=[rd 1 {b + 0x314:#x}] EDSCR=[rd 1 {b + 0x088:#x}] PC"\n'
                f'foreach k {{1 2 3}} {{ set lo [rd 1 {b + 0x0A0:#x}]; set hi [rd 1 {b + 0x0AC:#x}]; '
                f'append s " $hi:$lo"; after 100 }}\n'
                f'catch {{mwr -force -arm-ap 1 {b + 0x090:#x} 0x8}}\n'
                f'after 200\n'
                f'append s " | EDSCR 200 ms after clearing PipeAdv=[rd 1 {b + 0x088:#x}]"\n'
                f'puts $s\n')
    return xsdb(tcl, out)


def read_log(out):
    tcl = ""
    for name, a, n in (("infos", INFOS, NREC * INFO_SZ), ("descs", DESCS, NREC * DESC_SZ), ("text", TEXT, TEXT_SZ)):
        tcl += f"mrd -force -arm-ap 0 -bin -file {out / (name + '.bin')} {a:#x} {n // 4:#x}\n"
    xsdb(tcl, out)
    return parse_log(out)


def parse_log(out, last=80):
    infos = (out / "infos.bin").read_bytes()
    descs = (out / "descs.bin").read_bytes()
    text = (out / "text.bin").read_bytes()
    recs = []
    for i in range(NREC):
        seq, ts, tlen, _fac, fl, cid = struct.unpack_from("<QQHBBI", infos, i * INFO_SZ)
        if seq % NREC != i or tlen > 1024:
            continue
        sv, begin, nxt = struct.unpack_from("<QQQ", descs, i * DESC_SZ)
        if (begin >> 16) == (nxt >> 16):
            off = begin & (TEXT_SZ - 1)
        elif (begin >> 16) + 1 == (nxt >> 16):
            off = 0                                    # the block wrapped to the ring's start
        else:
            continue
        if off + 8 + tlen > TEXT_SZ:
            continue
        bid = struct.unpack_from("<Q", text, off)[0]
        if bid != sv & 0x3FFFFFFFFFFFFFFF:
            continue                                   # overwritten or not finalized
        who = f"CPU{cid & 0x7FFFFFFF}" if cid & 0x80000000 else f"pid {cid}"
        recs.append((seq, ts / 1e9, fl >> 5, who, text[off + 8:off + 8 + tlen].decode(errors="replace")))
    recs.sort()
    if len(recs) < 10 or any(b[0] != a[0] + 1 for a, b in zip(recs[-10:], recs[-9:])):
        return "the log buffer is not where this kernel keeps it (another kernel?): see the .bin files"
    return "\n".join(f"{ts:12.6f} {seq:5d} L{lv} {who:12} {t}" for seq, ts, lv, who, t in recs[-last:])


def regs(out):
    tcl = TCL_RD + 'set B 0xA0000000\nset s "WPU:"\n'
    for n, o in (("ID", 0x000), ("VERSION", 0x004), ("CYC_LO", 0x028), ("CUR", 0x034), ("SWITCHES", 0x044),
                 ("FILL_BUSY", 0x048), ("MCACHE", 0x058), ("IRQ_EN", 0x068), ("IRQ_PEND", 0x06C), ("SWAIT", 0x078)):
        tcl += f'append s " {n}=[rd 0 {0xA0000000 + o:#x}]"\n'
    tcl += "puts $s\n"
    for c in range(8):
        r = 0xA0001000 + 0x100 * c
        tcl += f'set s "ctx {c}:"\n'
        for n, o in (("STATE", 0x08), ("TRAP", 0x0C), ("PC", 0x20), ("MEM", 0x58), ("HC_KIND", 0x68),
                     ("WAIT_PA", 0xB0), ("MEM_BASE", 0xD4)):
            tcl += f'append s " {n}=[rd 0 {r + o:#x}]"\n'
        tcl += "puts $s\n"
    tcl += 'set s "PS:"\n'
    for n, a in (("PMU_ERR1", 0xFFD80530), ("PMU_ERR2", 0xFFD80540), ("CCI_IMPRECISE", 0xFD6E0010),
                 ("CCI_STATUS", 0xFD6E000C), ("AFI_HP0_ISTS", 0xFD380E00), ("DDRC_STAT", 0xFD070004),
                 ("CRF_PLL_STATUS", 0xFD1A0044), ("USB1_PORTSC0", 0xFE300420)):
        tcl += f'append s " {n}=[rd 0 {a:#x}]"\n'
    tcl += "puts $s\n"
    return xsdb(tcl, out)


def main():
    global log_f
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--board", default="192.168.3.1")
    ap.add_argument("--out", default=f"build/hangs/{time.strftime('%Y%m%d-%H%M%S')}")
    ap.add_argument("--wait", type=int, default=20, help="seconds of pings after each access")
    ap.add_argument("--settle", type=int, default=60, help="seconds of pings after stage 0")
    ap.add_argument("--parse", help="only decode a directory's saved log dump")
    ap.add_argument("--stages", help="NAME=ADDR,... single AXI reads to try in order instead of "
                    "the default (OCM, CRL_APB, CRF_APB, DDR, WPU ID); a WPU memory address, "
                    "0xA8000000 + n, makes the WPU read DDR over HP0. NAME=ADDR:VALUE writes "
                    "VALUE instead (only to a word known to hold VALUE; a write the stall holds leaves "
                    "the JTAG AXI port in error, so the stages after it fail, and the reset must go "
                    "through the DAP target)")
    a = ap.parse_args()
    if a.parse:
        print(parse_log(Path(a.parse)))
        return
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    log_f = open(out / "probe.log", "a")
    log(f"stall probe, board {a.board}, evidence in {out}")
    log(f"board answers ping: {ping(a.board)}")
    log("stage 0: the cores through the debug port (no memory access)")
    for ln in stage0(out).splitlines():
        log("  " + ln)
    t = watch(a.board, a.settle)
    log(f"  after {a.settle} s of pings: {'answered at %.0f s' % t if t is not None else 'no answer'}")
    released = t is not None
    if not released:
        tcl = TCL_RD + "".join(f'puts "{n}=[rd 0 {a:#x}]"\n' for n, a in STALLED * 2)
        log("  still stalled; full-power-domain state, read twice: " + " ".join(xsdb(tcl, out).split()))
        # the WPU's registers answer without DDR; if its slave is holding a transaction
        # for the A53, these reads wait behind it (and time out)
        tcl = TCL_RD + "".join(f'puts "{n}=[rd 0 {0xA0000000 + o:#x}]"\n' for n, o in WPU_STALLED)
        tcl += "".join(f'puts "ctx{c}=[rd 0 {0xA0001008 + 0x100 * c:#x}]"\n' for c in range(8))
        try:
            log("  the WPU, still stalled: " + " ".join(xsdb(tcl, out, timeout=60).split()))
        except subprocess.TimeoutExpired:
            log("  the WPU, still stalled: no answer in 60 s (its slave is busy)")
    stages = STAGES
    if a.stages:
        stages = [(n, v) for n, v in (x.split("=") for x in a.stages.split(","))]
    for k, (name, spec) in enumerate(stages, 1):
        if isinstance(spec, int):
            addr, val = spec, None
        else:
            addr, _, val = spec.partition(":")
            addr, val = int(addr, 0), (int(val, 0) if val else None)
        t0 = time.time()
        tcl = TCL_RD + (f"puts [rd 0 {addr:#x}]" if val is None else
                        f"if {{[catch {{mwr -force -arm-ap 0 {addr:#x} {val:#x}}} e]}} {{puts ERR}} else {{puts {val:#010x}}}")
        try:
            v = xsdb(tcl, out, timeout=60).strip().splitlines()
        except subprocess.TimeoutExpired:
            v = ["no answer in 60 s"]
        what = "read" if val is None else "write"
        log(f"stage {k}: {what} {name} at {addr:#010x} = {v[-1] if v else '?'} ({time.time() - t0:.1f} s with xsdb)")
        if released:
            continue
        t = watch(a.board, a.wait)
        log(f"  then: {'board answered after %.0f s' % t if t is not None else 'no answer in %d s' % a.wait}")
        released = t is not None
    log("stage 6: the WPU and PS registers, then the kernel log out of DDR")
    for ln in regs(out).splitlines():
        log("  " + ln)
    klog = read_log(out)
    (out / "kernel.log").write_text(klog + "\n")
    log(f"kernel log: {out / 'kernel.log'} (last lines below)")
    for ln in klog.splitlines()[-25:]:
        log("  " + ln)
    log(f"board answers ping: {ping(a.board)}")


if __name__ == "__main__":
    sys.exit(main())
