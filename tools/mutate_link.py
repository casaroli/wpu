#!/usr/bin/env python3
"""Mutation check of the link between two cores (R4 step E, D-114, docs/r4.md §9).

Takes out or breaks one part of the link after the other, each in a copy of the RTL (build/mutate-link),
and runs what must notice:
- a cache (rtl/core/wpu_mcache.sv): the random test of two caches (tests/rtl/wpu_link_tb.sv) and
  the unbounded proof (formal/wpu_link.sby), both unless it says otherwise. Half a minute each;
- a core (rtl/core/wpu_core.sv): the litmus, ring and notify tests (tests/rtl/test_link.py). A few minutes each.

    .venv/bin/python tools/mutate_link.py [--jobs N] [part of a name ...]      ("cache:" and "core:" name the halves)
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build" / "mutate-link"
CACHE, CORE = "core/wpu_mcache.sv", "core/wpu_core.sv"

# name: (old, new, what need not notice it, with the reason)
CACHES = {
    "writes in any cycle": ("(link_ph && !(p_lk && lk_off && !p_host))", "!(p_lk && lk_off && !p_host)", None),
    "a held link is ignored": ("(link_ph && !(p_lk && lk_off && !p_host))", "link_ph", "proof"),   # (its cores never hold it)
    "no write is taken over": ("assign u_hit   = u_v &&", "assign u_hit   = 1'b0 && u_v &&", None),
    "no order in DDR": ("if (n2 && y_clash) begin dv[i2] <= 1;", "if (n2 && y_clash) begin dv[i2] <= 0;", None),
    "sent before the answer": ("!(n1 && i1 == wb_head) && !(n2 && i2 == wb_head)", "1'b1", None),
    "a matched entry stays open": ("assign lk_shut = wb_shut ||", "assign lk_shut =", None),
    "an entry open in the cycle of the match": ("assign lk_shut = wb_shut || (y_mine && y_h == p_h);", "assign lk_shut = wb_shut;", None),
    "a miss does not wait": ("assign lk_rd   = !p_lk || !lk_same || f_ok;", "assign lk_rd   = 1'b1;", None),
    "a line written while read is kept": ("assign lk_keep = !(f_bad || y_fill);", "assign lk_keep = 1'b1;", None),
    "so in the last cycle": ("assign lk_keep = !(f_bad || y_fill);", "assign lk_keep = !f_bad;", None),
    "bytes into a line being read": ("cs != C_INIT && !(filling && y_line)", "cs != C_INIT", None),
    "the older of two writes wins": ("u_own && byp_v ? u_all & ~byp_be : u_all", "u_all", None),
    "no bypass of a write taken over": ("            if (u_hit) begin                //", "            if (1'b0) begin                //", None),
    "quiet too early": ("assign lk_quiet = !(p_v && p_lk && p_wr) && !w1;", "assign lk_quiet = 1'b1;", "proof"),   # (nothing there asks)
    "more writes under way than the table holds": ("b_out < 8'(LK_OUT)", "1'b1", None),
    "that a write is in DDR is forgotten": ("if (reached(y_done, ds[i])) dv[i] <= 0;",
                                            "if (i == int'(wb_head) && wb_cnt != 0 && reached(y_done, ds[i])) dv[i] <= 0;", None),
}
# name: (old, new, the tests, the litmus programs)
CORES = {
    "a read-modify-write without the link": ("us <= lk_ctx && !(a_ld && sz != 4'd8) ? U_LK : U_MR;", "us <= U_MR;", "litmus", "add,cas,add4"),
    "read too soon after taking the link": ("else if (lk_w) us <= icls", "else us <= icls", "litmus", "add,cas,add_store,add4"),
    "both hold the link": ("hold <= lk_ph && !(li.hold && li.grp == a_grp);", "hold <= lk_ph;", "litmus", "add,cas,add4"),
    "the link let go while it reads": ("us != U_LK && us != U_MR &&", "us != U_LK &&", "ring", ""),
    "the link let go before the write": ("us != U_MR && us != U_MW &&", "us != U_MR &&", "litmus", "add,cas,add4"),
    "an atomic store does not wait": ("U_LQ: if (lk_quiet) begin", "U_LQ: begin", "litmus", "sb,sb_line,sb_xchg,sb_64,sb_fence"),
    "a fence does nothing": ("x_simple = !lk_ctx;", "x_simple = 1;", "litmus", "sb_fence"),
    "an 8-byte store without the link": ("us      <= lk_ctx && sz == 4'd8 ? U_LK : U_MW;", "us      <= U_MW;", "litmus", "tear"),
    "an 8-byte load without the link": ("!(a_ld && sz != 4'd8)", "!a_ld", "litmus", "tear"),
    "a notify only on its own core": ("nr_done <= !lk_ctx;", "nr_done <= 1;", "ring,notify", ""),
    "a notify without the link": ("us      <= lk_ctx ? U_LK : U_NTF;", "us      <= U_NTF;", "ring", ""),
    "its own core always first": ("nr_first <= LINK && nr_seq[0];", "nr_first <= 0;", "notify", ""),
    "the cores strictly in turn": ("nr_seq <= {nr_seq[5:0], nr_seq[6] ^ nr_seq[5]};", "nr_seq <= {6'd0, !nr_seq[0]};", "notify", ""),
    "the other core's timed waits forgotten": ("if (rn_m[c] && st_b[c] == S_WAITING && wt_tm[c]) rn_need <= 1;", ";", "notify", ""),
    "the other core's filter forgotten": ("rn_need <= rn_kw;", "rn_need <= 0;", "notify", ""),
    "the other core's woken not counted": ("n_woken <= n_woken + li.ncnt;", "n_woken <= n_woken;", "notify", ""),
}
RUNS = [(s, *x) for s in range(1, 6) for x in ((20, 0, 0), (60, 0, 0), (8, 0, 0), (60, 0, 1), (20, 200, 1), (8, 200, 0))]


def sh(cmd, cwd=ROOT, timeout=600, **env) -> tuple[int, str]:
    r = subprocess.run(["timeout", str(timeout), *map(str, cmd)], cwd=cwd, env={**os.environ, **env},
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return r.returncode, r.stdout


def copy(name: str, file: str, old: str, new: str) -> Path:
    d = OUT / re.sub(r"\W+", "_", name)
    shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(ROOT / "rtl", d / "rtl")
    txt = (ROOT / "rtl" / file).read_text()
    assert txt.count(old) == 1, (name, old)
    (d / "rtl" / file).write_text(txt.replace(old, new))
    return d


def cache(name: str) -> str:
    old, new, but = CACHES[name]
    d = copy(name, CACHE, old, new)
    rc, out = sh(["verilator", "--binary", "--timing", "-O3", "-Wno-fatal", "-Wno-DECLFILENAME", "--assert", "--x-initial", "unique",
                  "--top-module", "wpu_link_tb", d / "rtl/core/wpu_ram2.sv", d / "rtl" / CACHE, ROOT / "tests/rtl/wpu_link_tb.sv",
                  "-Mdir", d / "obj", "-j", "1"])
    if rc:
        return "FAILED: does not build: " + out[-300:]
    sim = "SURVIVED the random test"
    for s, slow, slowb, hot in RUNS:
        rc, out = sh([d / "obj/Vwpu_link_tb", f"+seed={s}", "+ops=20000", f"+slow={slow}", f"+slowb={slowb}", f"+hot={hot}"], timeout=60)
        if not re.search(r"^link:.* 0 bad$", out, re.M):
            sim = f"caught by the random test (seed {s}, delays {slow}/{slowb or slow}{', hot' if hot else ''})"
            break
    if but == "proof":
        return sim
    shutil.copytree(ROOT / "formal", d / "formal", ignore=lambda _, n: [x for x in n if not x.startswith("wpu_link") or "." not in x])
    rc, out = sh(["sby", "-f", "wpu_link.sby", "prove"], cwd=d / "formal", timeout=900)
    if "DONE (PASS" in out:
        return sim + ", SURVIVED the proof"
    m = re.search(r"failed assertion .*? at (\S+?)[.:]", out)
    return sim + (", and by the proof" if m else ", FAILED: the proof ended otherwise: " + out[-200:])


def core(name: str) -> str:
    old, new, tests, lit = CORES[name]
    d = copy(name, CORE, old, new)
    rc, out = sh([ROOT / ".venv/bin/pytest", "-q", "-p", "no:cacheprovider", "tests/rtl/test_link.py"], timeout=3000, WPU_RTL=str(d / "rtl"),
                 WPU_LINK_BUILD=str(d / "sim"), WPU_TESTCASE=tests, WPU_LITMUS=lit, WPU_N="100", WPU_JOBS="1")
    if rc == 0:
        return "SURVIVED"
    log = "".join(f.read_text(errors="replace") for f in (d / "sim").glob("run-*/sim.log"))
    m = re.findall(r"(?:AssertionError|LINK): ([^\n]*)", log)
    return "caught: " + m[-1][:115] if m else "FAILED: " + out[-300:]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("names", nargs="*")
    args = ap.parse_args()
    todo = [(f"cache: {n}", cache, n) for n in CACHES] + [(f"core: {n}", core, n) for n in CORES]
    todo = [t for t in todo if not args.names or any(p in t[0] for p in args.names)]
    bad = []
    with ThreadPoolExecutor(args.jobs) as ex:
        for (title, _, _), res in zip(todo, ex.map(lambda t: t[1](t[2]), todo)):
            print(f"{title}: {res}", flush=True)
            if "SURVIVED" in res or "FAILED" in res:
                bad.append(title)
    print(f"{len(todo) - len(bad)}/{len(todo)} mutants caught" + (f"; NOT caught: {bad}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
