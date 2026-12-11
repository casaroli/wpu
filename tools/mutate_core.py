#!/usr/bin/env python3
"""Mutation check of the core's safety checks (M2).

Removes each hardware safety check from rtl/core/wpu_core.sv in turn and runs the
random-image test (lockstep with the model + "no escape" assertions). Every mutant
must be caught; a survivor means the check is untested. The core file is always
restored. About 25 minutes.

    .venv/bin/python tools/mutate_core.py
"""
import os, pathlib, re, subprocess, sys
ROOT = pathlib.Path(__file__).resolve().parents[1]; CORE = ROOT / "rtl/core/wpu_core.sv"
orig = CORE.read_text()
M = {
 "push overflow":    ("if (sp >= stack_limit) trap(TRAP_STACK_OVERFLOW);", "if (1'b0) trap(TRAP_STACK_OVERFLOW);"),
 "pop underflow":    ("if (pop_underflow) trap(TRAP_STACK_UNDERFLOW);", "if (1'b0) trap(TRAP_STACK_UNDERFLOW);"),
 "local index":      ("opc == OPC_LOCAL_TEE) && {1'b0, ib} >= 33'(nloc))", "opc == OPC_LOCAL_TEE) && 1'b0)"),
 "global index":     ("ib >= n_globals)\n", "1'b0)\n"),
 "memory bounds":    ("if ({1'b0, e} + 34'(4'd1 << iop[1:0]) > {1'b0, mem_bytes})", "if (1'b0)"),
 "table bounds":     ("if (p0[31:0] >= table_len) trap(TRAP_INDIRECT_OOB);", "if (1'b0) trap(TRAP_INDIRECT_OOB);"),
 "type check":       ("else if ({16'd0, tb_rdata[47:32]} != ib) trap(TRAP_INDIRECT_TYPE);", ""),
 "call depth":       ("if (csp >= cstack_limit) trap(TRAP_CALL_DEPTH);", "if (1'b0) trap(TRAP_CALL_DEPTH);"),
 "ENTER landing pad":("if (code_rdata[11:0] != {OPC_ENTER, LEN_64}) trap(TRAP_BAD_CALL_TARGET);", "if (1'b0) trap(TRAP_BAD_CALL_TARGET);"),
 "frame overflow":   ("else if ({1'b0, 33'(sp)} + {2'b0, code_rdata} > 34'(stack_limit))", "else if (1'b0)"),
 "branch underflow": ("end else if (need_fail(sp, frame_base, 34'(k) + 34'(d))) begin", "end else if (1'b0) begin"),
 "divide by zero":   ("if (b == 0) trap(TRAP_DIV_ZERO);", "if (1'b0) trap(TRAP_DIV_ZERO);"),
 "fuel":             ("if (fuel_en && fuel == 0) begin", "if (1'b0) begin"),
 "import capability":("if (ib >= 32'd64 || !import_cap[ib[5:0]])", "if (ib >= 32'd64)"),
 "null entry":       ("if (tb_rdata[31:0] == NULL_PC) trap(TRAP_INDIRECT_NULL);", "if (tb_rdata[31:0] == NULL_PC && 1'b0) trap(TRAP_INDIRECT_NULL);"),
 "code bounds (check + read gate)": ("if (pc[1:0] != 0 || {1'b0, pc} + 33'd4 > {1'b0, code_len})\n                            trap(TRAP_CODE_OOB);", "if (pc[1:0] != 0)\n                            trap(TRAP_CODE_OOB);",
                      "U_F0: if (pc[1:0] == 0 && {1'b0, pc} + 33'd4 <= {1'b0, code_len}) begin", "U_F0: if (pc[1:0] == 0) begin"),
 "br_table bounds":  ("if (ent + 36'd8 > 36'(code_len)) trap(TRAP_CODE_OOB);", "if (1'b0) trap(TRAP_CODE_OOB);"),
}
res = {}
try:
    for name, pairs in M.items():
        txt = orig
        for a, b in zip(pairs[::2], pairs[1::2]):
            assert txt.count(a) == 1, (name, a)
            txt = txt.replace(a, b)
        CORE.write_text(txt)
        env = dict(os.environ, WPU_TESTCASE="random_images", WPU_RAND_SEEDS="0:1000")
        r = subprocess.run([str(ROOT/".venv/bin/pytest"), "-q", "-s", "tests/rtl/test_core.py"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=1800)
        out = r.stdout + r.stderr
        if r.returncode == 0:
            res[name] = "SURVIVED"
        elif "ESCAPE" in out:
            res[name] = "caught: " + re.search(r"ESCAPE: [^\n]*", out).group(0)
        elif "Mismatch" in out:
            res[name] = "caught: lockstep " + (re.search(r"(commit log differs[^\n]*|model [^\n]*rtl [^\n]*)", out) or re.search("Mismatch[^\n]*", out)).group(0)[:90]
        else:
            res[name] = "FAILED otherwise: " + out[-300:]
        print(f"{name}: {res[name]}", flush=True)
finally:
    CORE.write_text(orig)

survivors = [k for k, v in res.items() if not v.startswith("caught")]
print(f"{len(res) - len(survivors)}/{len(res)} mutants caught" + (f"; NOT caught: {survivors}" if survivors else ""))
sys.exit(1 if survivors else 0)
