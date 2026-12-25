#!/usr/bin/env python3
"""Mutation check of the core's safety checks (M2, extended in M4 and M5).

Removes each hardware safety check from rtl/core/wpu_core.sv in turn and runs the
check that must notice: the random-image test (lockstep with the model + the fence's
"ESCAPE" error), a directed cocotb test, or the formal proof. Every mutant must be
caught; a survivor means the check is untested. The core file is always restored.
Do not edit the core or run other simulations while it runs (about 45 minutes).

    .venv/bin/python tools/mutate_core.py [name-substring ...]
"""
import os
import pathlib
import re
import signal
import subprocess
import threading
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
CORE = ROOT / "rtl/core/wpu_core.sv"
RAND = ("cocotb", "random_images")

# name: (how it is caught, (old, new), ...)
M = {
 # ---- instruction checks (the model's traps): lockstep or the fence's ESCAPE
 "push overflow (slow path)": (("cocotb", "host_edited_state"), ("        if (a.sp >= d.stack_limit) trap(TRAP_STACK_OVERFLOW);\n        else begin\n", "        if (1'b0) trap(TRAP_STACK_OVERFLOW);\n        else begin\n")),
 "push overflow (fast)": (RAND, ("wire x_ovf = x_grow && a.sp >= d.stack_limit;", "wire x_ovf = 1'b0;")),
 "pop underflow":    (RAND, ("wire x_uf  = x_pops != 0 && need_fail(a.sp, frame_base, 34'(x_pops));", "wire x_uf  = 1'b0;")),
 "local index":      (RAND, ("if ({1'b0, b} >= 33'(a.nloc)) trap(TRAP_LOCAL_OOB);", "if (1'b0) trap(TRAP_LOCAL_OOB);")),
 "global index":     (RAND, ("if (b >= d.n_globals) trap(TRAP_GLOBAL_OOB);", "if (1'b0) trap(TRAP_GLOBAL_OOB);")),
 "memory bounds":    (RAND, ("if ({1'b0, e} + 34'(sz) > {1'b0, d.mem_bytes})", "if (1'b0)")),
 "table bounds":     (RAND, ("if (tos[31:0] >= d.table_len) trap(TRAP_INDIRECT_OOB);", "if (1'b0) trap(TRAP_INDIRECT_OOB);")),
 "type check":       (RAND, ("else if ({16'd0, tb_rdata[47:32]} != ib) trap(TRAP_INDIRECT_TYPE);", "")),
 "call depth":       (RAND, ("if (!c_tail && a.csp >= d.cstack_limit) trap(TRAP_CALL_DEPTH);", "if (1'b0) trap(TRAP_CALL_DEPTH);")),
 "ENTER landing pad": (RAND, ("if (code_rdata[11:0] != {OPC_ENTER, LEN_64}) trap(TRAP_BAD_CALL_TARGET);", "if (1'b0) trap(TRAP_BAD_CALL_TARGET);")),
 "frame overflow":   (RAND, ("else if ({1'b0, 33'(a.sp)} + {2'b0, code_rdata[63:32]} > 34'(d.stack_limit))", "else if (1'b0)")),
 "branch underflow": (RAND, ("end else if (need_fail(spv, frame_base, 34'(k) + 34'(dr))) begin", "end else if (1'b0) begin")),
 "divide by zero":   (RAND, ("if (y == 0) trap(TRAP_DIV_ZERO);", "if (1'b0) trap(TRAP_DIV_ZERO);")),
 "fuel":             (RAND, ("if (fuel_en && a.fuel == 0) begin", "if (1'b0) begin")),
 "import capability": (RAND, ("if (b >= 32'd64 || !d.import_cap[b[5:0]])", "if (b >= 32'd64)")),
 "null entry":       (RAND, ("if (tb_rdata[31:0] == NULL_PC) trap(TRAP_INDIRECT_NULL);", "if (tb_rdata[31:0] == NULL_PC && 1'b0) trap(TRAP_INDIRECT_NULL);")),
 "code bounds":      (RAND, ("else if (a.pc[1:0] != 0 || {1'b0, a.pc} + 33'd4 > {1'b0, d.code_len})", "else if (a.pc[1:0] != 0)"),
                            ("else if ({1'b0, a.pc} + (w[1:0] == LEN_128 ? 33'd16 : 33'd8)\n                             > {1'b0, d.code_len})", "else if (1'b0)")),
 "code bounds (decode)": (("cocotb", "host_edited_state"), ("else if ({1'b0, a.pc} + (w[1:0] == LEN_128 ? 33'd16 : 33'd8)\n                             > {1'b0, d.code_len})", "else if (1'b0)")),
 "br_table bounds":  (RAND, ("if (ent + 36'd8 > 36'(d.code_len)) trap(TRAP_CODE_OOB);", "if (1'b0) trap(TRAP_CODE_OOB);")),
 # ---- M5: the fast path (fetch ahead, speculative operand reads, tos cache)
 "fetch-ahead bounds": (RAND, ("wire x_pf  = x_simple && x_npc[1:0] == 0 && {1'b0, x_npc} + 33'd4 <= {1'b0, d.code_len};",
                               "wire x_pf  = x_simple && x_npc[1:0] == 0;")),
 "operand read bounds": (RAND, ("end else if (a.sp >= SW'(2) && a.sp - SW'(2) < d.stack_limit) begin",
                                "end else if (1'b1) begin")),
 "tos reload":       (RAND, ("                    tos <= stk_rdata;\n                    if (tr_ret)", "                    if (tr_ret)")),
 "breakpoint after fetch-ahead": (("cocotb", "debug_units"), ("if (from_pf && bp_hit && d.debug_en)", "if (1'b0)")),
 # ---- M5: the pipeline (decode of the next instruction inside U_X)
 "pipeline: forwarding": (("cocotb", "hazards"), ("fw_v <= n_rd && x_sw && n_roff == x_woff;", "fw_v <= 0;")),
 "pipeline: local index": (RAND, ("if ({1'b0, n_b} >= 33'(a.nloc)) n_ok = 0;", "if (1'b0) n_ok = 0;")),
 "pipeline: fuel":   (RAND, ("!(d.debug_en && bp_at(seq_pc)) && !(fuel_en && a.fuel == 64'd1);", "!(d.debug_en && bp_at(seq_pc));")),
 "pipeline: breakpoint": (("cocotb", "debug_units"), ("!(d.debug_en && bp_at(seq_pc)) && !(fuel_en", "!(fuel_en")),
 "pipeline: one globals port": (("cocotb", "hazards"), ("OPC_GLOBAL_GET: if (n_b >= d.n_globals || x_gw) n_ok = 0;", "OPC_GLOBAL_GET: if (n_b >= d.n_globals) n_ok = 0;")),
 "pipeline: stack read fence": (("formal",), ("wire             stk_a_en  = ((sa_req && !sa_we && sa_ok) || (sr_req && sr_ok)) && !stall;",
                                              "wire             stk_a_en  = ((sa_req && !sa_we && sa_ok) || sr_req) && !stall;"),
                                             ("|| (sr_req && !sr_ok) ||", "||"),
                                             ("wire          n_rd   = n_lg || (n_sp >= SW'(2) && n_sp - SW'(2) < d.stack_limit);",
                                              "wire          n_rd   = 1'b1;")),
 "fast store: tos reload": (("cocotb", "hazards"), ("                                sr_req = 1; sr_off = a.sp - SW'(3);\n", "")),
 "fast store: byte enables": (("cocotb", "hazards"), ("ma_we    = 4'((16'd1 << xm_sz) - 16'd1) << xm_e[1:0];", "ma_we    = 4'hF;")),
 "fast load/store: one word": (RAND, ("wire        xm_one = 4'(xm_e[1:0]) + xm_sz <= 4'd4;", "wire        xm_one = 4'(xm_e[1:0]) + xm_sz <= 4'd8;")),
 "fast return: result write": (RAND, ("if (ik == 1) begin sa_req = 1; sa_we = 1; sa_off = a.fp; sa_wdata = tos; end", "if (1'b0) begin sa_req = 1; end")),
 "fast return: tos reload": (("cocotb", "hazards"), ("if (ik == 0 && a.fp != 0 && a.fp - 1'b1 < d.stack_limit) begin", "if (1'b0) begin")),
 "fast call: push only on success": (RAND, ("                U_CF1: if (cf1_ok) begin", "                U_CF1: if (1'b1) begin")),
 "load/store pipeline: sp after load": (("cocotb", "hazards"), ("wire [SW-1:0] n_sp = us == U_LW ? a.sp + 1'b1 :", "wire [SW-1:0] n_sp = us == U_LW ? a.sp :")),
 # ---- M4: contexts, descriptors, debug capability
 "fence: memory":    (("formal",), ("wire             mm_a_en   = ma_req && ma_ok && !i_stall;", "wire             mm_a_en   = ma_req && !i_stall;"),
                                   ("if ({1'b0, e} + 34'(sz) > {1'b0, d.mem_bytes})", "if (1'b0)")),
 "fence: stack":     (("formal",), ("wire             stk_w_en  = sa_req && sa_we && sa_ok && !stall;", "wire             stk_w_en  = sa_req && sa_we && !stall;")),
 "sanitize at load": (("formal",), ("        y.mem_bytes    = (x.mem_bytes > mem_lim(32'hFFFF_FFFF, 32'(y.mem_base)))\n"
                                    "                         ? mem_lim(32'hFFFF_FFFF, 32'(y.mem_base)) : x.mem_bytes;\n", "")),
 "busy context write": (("formal",), ("wire h_ctx_wr  = h_new && h_we && h_isctx && h_ctx_ok && !u_sw && !h_ctx_busy;",
                                      "wire h_ctx_wr  = h_new && h_we && h_isctx && h_ctx_ok && !u_sw;")),
 "fill: no context of its region loads": (("formal",), ("dom_b[c] == sl_dom)) && !f_blk[c];",
                                                        "dom_b[c] == sl_dom));")),
 # ---- VERSION 15: copy and fill (R4 step B, D-106)
 "copy: destination bounds": (("cocotb", "blocks"), ("if (bk_de > d.mem_bytes ||", "if (1'b0 ||")),
 "copy: source bounds": (("cocotb", "blocks"), ("(!bk_fill && !bk_lent && bk_se > d.mem_bytes) ||", "1'b0 ||")),
 "copy: from the end down": (("cocotb", "blocks"), ("bk_down <= !bk_fill && !bk_lent && stk_rdata[31:0] > p1[31:0];", "bk_down <= 1'b0;")),
 "copy: first bytes": (("cocotb", "blocks"), ("(bk_i == 0 ? 4'hF << ea[1:0] : 4'hF)", "4'hF")),
 "copy: last bytes": (("cocotb", "blocks"), ("(bk_i + 5'd1 == bk_dw ? 4'hF >> (2'd3 - bk_end) : 4'hF)", "4'hF")),
 "copy: words read": (("cocotb", "blocks"), ("U_BR: if (bk_i < bk_sw && (!bk_lent || bk_live)) begin", "U_BR: begin")),
 "copy: operands of the rest": (("cocotb", "blocks"), ("bk_w == 2'd0 ? bk_nd : bk_w == 2'd1 ? bk_ns : bk_nn}", "bk_w == 2'd0 ? bk_nd : bk_nn}")),
 "copy: watchpoints": (("cocotb", "blocks"), ("if (bk_i == 0 && wm[4] && !ln_rd) begin wp_pend", "if (1'b0) begin wp_pend")),
 # ---- VERSION 15: lists lent to a callee (D-110)
 "lent: in the caller's memory": (("formal",), ("default: if (gw_bad || gw_e[gw_i[2]] > d.mem_bytes) stop", "default: if (1'b0) stop")),
 "lent: a long list": (("cocotb", "gates"), ("gw_bad        <= gw_len[38:32] != 0;", "gw_bad        <= 0;")),
 "lent: its unit": (("cocotb", "gates"), ("(gw_i[2] ? g_ent[30:28] : g_ent[58:56])", "g_ent[58:56]")),
 "lent: none of the call before": (("formal",), ("                    for (int k = 0; k < 2; k++) begin gw_p[k] <= '0; gw_e[k] <= '0; end\n                    us <= U_G2;",
                                                 "                    us <= U_G2;")),
 "lent: past its end": (("cocotb", "gates"), ("(bk_lent && 34'(bk_lp) + 34'(bk_se) > 34'(bk_le))", "1'b0")),
 "lent: which list": (("cocotb", "gates"), ("bk_le   <= ik[0] ? lw_e1[cur] : lw_e0[cur];", "bk_le   <= lw_e0[cur];"),
                                            ("bk_lp   <= ik[0] ? lw_p1[cur] : lw_p0[cur];", "bk_lp   <= lw_p0[cur];")),
 "lent: the fence": (("formal",), ("bk_live && ma_off >= {1'b0, bk_lp[31:2], 2'b00} && ma_off < bk_le :", "bk_live :"),
                                  ("(bk_lent && 34'(bk_lp) + 34'(bk_se) > 34'(bk_le))", "1'b0")),
 "lent: while the caller waits": (("formal",), ("            bk_live <= g_live;", "            bk_live <= cl_v[cur];")),
 "lent: this callee's caller": (("formal",), ("st_b[cl_from[cur]] == S_CALLING && cl_to[cl_from[cur]] == cur;\n    wire g_back", "st_b[cl_from[cur]] == S_CALLING;\n    wire g_back")),
 "lent: the host's when the caller stops": (("cocotb", "gates"), ("if (ln_rd && !bk_live) lent_host();\n                        else if", "if")),
# ---- VERSION 13: calls through gates (R4 step A, D-105)
 "gate: beyond the program's": (("formal",), ("wire ta_ok = us == U_G0 ? a.hc_idx < d.n_gates : ta_off < d.table_len;",
                                              "wire ta_ok = us == U_G0 ? 1'b1 : ta_off < d.table_len;"),
                                             ("if (us == U_G0 && a.hc_idx < d.n_gates) begin", "if (us == U_G0) begin")),
 "gate: gates beyond the pool": (("formal",), ("        return (33'(v) > room) ? 6'(room) : v;", "        return v;")),
 "gate: no gate":    (("formal",), ("U_G2: if (g_ent[63] && 16'(g_ent[51:48])", "U_G2: if (16'(g_ent[51:48])")),
 "gate: arguments":  (("cocotb", "gates"), ("U_G2: if (g_ent[63] && 16'(g_ent[51:48]) == a.hc_nargs &&", "U_G2: if (g_ent[63] &&")),
 "gate: another tag": (("formal",), ("g_m[c] <= open_b[c] && tag_b[c] == g_ent[47:32] && dom_b[c] == dom_b[cur];",
                                     "g_m[c] <= open_b[c] && dom_b[c] == dom_b[cur];")),
 "gate: another domain": (("formal",), ("g_m[c] <= open_b[c] && tag_b[c] == g_ent[47:32] && dom_b[c] == dom_b[cur];",
                                        "g_m[c] <= open_b[c] && tag_b[c] == g_ent[47:32];")),
 "gate: shut since": (("formal",), ("wire g_enter = g_m[g_to] && open_b[g_to] &&", "wire g_enter = g_m[g_to] &&")),
 "gate: a write shuts it": (("formal",), ("if (!h_ctx_busy) open_b[hctx] <= 0;", "")),
 "gate: OPEN of a stopped context": (("formal",), ("CMD_OPEN: if (!h_ctx_busy && (st_b[hctx] == S_READY ||\n                                                              st_b[hctx] == S_DONE)) begin",
                                                   "CMD_OPEN: if (!h_ctx_busy) begin")),
 "gate: the callee's stack": (("cocotb", "gates"), ("U_GW: if (a.sp >= d.stack_limit) trap(TRAP_STACK_OVERFLOW);",
                                            "U_GW: if (1'b0) trap(TRAP_STACK_OVERFLOW);")),
 "gate: return to a caller that waits": (("formal",), ("wire g_back  = g_live &&", "wire g_back  = cl_v[cur] &&")),
 "gate: return to another domain": (("formal",), ("                   dom_b[cl_from[cur]] == dom_b[cur] &&\n", "")),
 "gate: results":    (("cocotb", "gates"), ("a.sp == SW'(cl_nr[cur]) && may_load", "may_load")),
 "gate: the callee stops": (("formal",), ("if (st_b[c] == S_CALLING && !o_run[cl_to[c]]) st_b[c] <= S_HOSTCALL;", "")),
 "gate: the caller's return point": (("cocotb", "gates"), ("                    rs_b[cur]     <= RS_F0;             // (not as an earlier start left it)\n", "")),
 "HALT of an answered host call marks DBG": (("formal",), ("        end else if (h_halt_go) begin",
                                                         "        end else if (h_halt_go && rs_b[hctx] != RS_HCR) begin")),
 "switch holds host accesses": (("formal",), ("    wire h_mm_go = hm_on || (!sl_sw && !sl_tail);", "    wire h_mm_go = hm_on || !sl_tail;")),
 # VERSION 12 (D-093): the save engine and PORT_DOM
 "engine: its context is busy": (("formal",), ("                              (e_on && e_ctx == hctx);",
                                               "                              1'b0;")),
 "engine: not of a WAITING context": (("formal",), ("!h_ctx_busy && !e_on && st_b[hctx] != S_WAITING && ec_fits;",
                                                   "!h_ctx_busy && !e_on && ec_fits;")),
 "engine: the image out of the code area": (("formal",), ("                           !h_ctx_busy && !e_on && st_b[hctx] != S_WAITING && ec_fits;",
                                                         "                           !h_ctx_busy && !e_on && st_b[hctx] != S_WAITING;")),
 "engine: the stack to its limit": (("formal",), ("    wire [31:0] ec_n0  = ec_top < 32'(hd_s.stack_limit) ? ec_top : 32'(hd_s.stack_limit);",
                                                 "    wire [31:0] ec_n0  = ec_top;")),
 "engine: only where it may": (("formal",), ("    wire e_go = !sl_on || (!sl_go && sl_flushed && !sl_tail && !sl_due) ||",
                                            "    wire e_go = !sl_on || (!sl_go && !sl_tail && !sl_due) ||")),
 "pad's tail: no host word": (("formal",), ("    wire h_mm_go = hm_on || (!sl_sw && !sl_tail);", "    wire h_mm_go = hm_on || !sl_sw;")),
 "pad's tail: no engine word": (("cocotb", "version12"), ("(!sl_go && sl_flushed && !sl_tail && !sl_due) ||", "(!sl_go && sl_flushed) ||")),
 "pad's tail: where it is": (("formal",), ("sl_tq <= sl_runw > SL_TAIL && sl_t >= sl_len - SL_TAIL;", "sl_tq <= sl_runw > SL_TAIL && sl_t >= sl_len;")),
 "engine: waits for a fill word": (("formal",), ("    wire e_use = e_mhold || (e_mreq && e_go && !h_mm && !f_hold);",
                                                "    wire e_use = e_mhold || (e_mreq && e_go && !h_mm);")),
 "engine: saves what it read": (("cocotb", "version12"), ("                            2'd0: e_buf <= stk_b_rdata;",
                                                         "                            2'd0: e_buf <= cs_b_rdata;")),
 "engine: the high word": (("cocotb", "version12"), ("            mm_b_wdata = e_st == E_W1 ? e_buf[63:32] : e_buf[31:0];",
                                                    "            mm_b_wdata = e_buf[31:0];")),
 "engine: a host write beside it": (("cocotb", "version12"), ("            p_b_wdata[p] = (e_pgrant && e_pool == 2'(p)) ? e_buf : {2{b_wdata32}};",
                                                            "            p_b_wdata[p] = e_pgrant ? e_buf : {2{b_wdata32}};")),
 "engine: a host write beside it, proof": (("formal",), ("            p_b_wdata[p] = (e_pgrant && e_pool == 2'(p)) ? e_buf : {2{b_wdata32}};",
                                                        "            p_b_wdata[p] = e_pgrant ? e_buf : {2{b_wdata32}};")),
 "PORT_DOM: drops outside the window": (("formal",), ("    wire pd_drop = hq_region == 4'h8 && port_dom != 0 && sl_on && !hm_on &&\n                   !(sl_go && sl_dom == port_dom);",
                                                     "    wire pd_drop = 1'b0;")),
 "fill alignment":   (("formal",), ("fx_len[hctx]  <= {hd.fill_len[31:2], 2'b00};", "fx_len[hctx]  <= hd.fill_len;")),
 "generation check": (("cocotb", "debug_units"), ("CMD_RESUME: if (!h_ctx_busy && h_wdata[31:16] == gen_b[hctx]) begin", "CMD_RESUME: if (!h_ctx_busy) begin")),
 "BRK capability":   (("cocotb", "debug_units"), ("OPC_BRK: if (d.debug_en) stop(", "OPC_BRK: if (1'b1) stop(")),
 "breakpoint capability": (("cocotb", "debug_units"), ("                    if (bp_hit && d.debug_en && !skip_bp)\n", "                    if (bp_hit && !skip_bp)\n")),
 "step capability":  (("cocotb", "debug_units"), ("wire step_on = d.ctrl[0] && d.debug_en;", "wire step_on = d.ctrl[0];")),
 # ---- R2: atomics, wait and notify (D-075, D-076)
 "atomic alignment": (RAND, ("if ((e[2:0] & 3'(sz - 4'd1)) != 3'd0)\n                        trap(TRAP_UNALIGNED_ATOMIC);\n                    else ", "")),
 "atomic bounds":    (RAND, ("else if (34'(e) + 34'(sz) > 34'(d.mem_bytes))", "else if (1'b0)")),
 "notify: address match": (("formal",), ("here = st_b[c] == S_WAITING && wt_pa[c] == n_pa;", "here = st_b[c] == S_WAITING;")),
 "notify: timed waiters stay": (("formal",), ("n_m[c]  = here && !wt_tm[c];", "n_m[c]  = here;")),
 "notify: oldest first": (("cocotb", "threads"), ("if (j != c && n_m[j] && w_old[j][c]) older = 1;", "")),
 "a wait leaves the core": (("formal",), ("                if (CW'(j) != cur) w_old[j][cur] <= 1'b1;\n            end\n            us <= U_SWITCH;",
                                          "                if (CW'(j) != cur) w_old[j][cur] <= 1'b1;\n            end")),
 # ---- R2, VERSION 10: PARK, grow by region, the notify filter, D-081
 "park: only waits the host hears of": (("formal",), ("h_wdata[31:16] == gen_b[hctx] && st_b[hctx] == S_WAITING && pk_kept;",
                                                     "h_wdata[31:16] == gen_b[hctx] && st_b[hctx] == S_WAITING;")),
 "a waiter ignores STATE": (("formal",), ("end else if (h_off == R_STATE && !h_ctx_busy && st_b[hctx] != S_WAITING) begin",
                                          "end else if (h_off == R_STATE && !h_ctx_busy) begin")),
 "a waiter ignores INVOKE": (("formal",), ("CMD_INVOKE: if (!h_ctx_busy && st_b[hctx] != S_WAITING) begin\n                                    st_b[hctx]   <= S_RUNNING;",
                                           "CMD_INVOKE: if (!h_ctx_busy) begin\n                                    st_b[hctx]   <= S_RUNNING;")),
 "grow: its own region": (("formal",), ("if (mb_base[c] == g_base && g_bytes > mb_bytes[c]) mb_bytes[c] <= g_bytes;",
                                        "if (g_bytes > mb_bytes[c]) mb_bytes[c] <= g_bytes;")),
 "grow: only up": (("formal",), ("if (mb_base[c] == g_base && g_bytes > mb_bytes[c]) mb_bytes[c] <= g_bytes;",
                                 "if (mb_base[c] == g_base) mb_bytes[c] <= g_bytes;"),
                                ("if (h_grow && loaded && d.mem_base == g_base && g_bytes > d.mem_bytes)",
                                 "if (h_grow && loaded && d.mem_base == g_base)")),
 "grow: clamped": (("formal",), ("wire [32:0]       g_bytes = mem_lim(h_wdata, 32'(g_base));",
                                 "wire [32:0]       g_bytes = 33'(h_wdata);")),
 "grow: the loaded context's region": (("formal",), ("if (h_grow && loaded && d.mem_base == g_base && g_bytes > d.mem_bytes)",
                                                     "if (h_grow && loaded && g_bytes > d.mem_bytes)")),
 "notify filter": (("cocotb", "version10"), ("(swait[cur] || n_tm != '0 || n_kw)", "(swait[cur] || n_tm != '0)")),
 "D-081: an unchanged atomic ends the slice": (("cocotb", "version10"),
     ("end else if (quantum != 0 && (q_cnt + 1 >= quantum || a_yld) && others_running) begin",
      "end else if (quantum != 0 && q_cnt + 1 >= quantum && others_running) begin")),
 # ---- VERSION 11: slots and domains (D-089)
 "slots: only the slot's domain": (("formal",), ("(!sl_on || (sl_go && dom_b[c] == sl_dom)) &&",
                                                 "(!sl_on || sl_go) &&")),
 "slots: only in the run window": (("formal",), ("(!sl_on || (sl_go && dom_b[c] == sl_dom)) &&",
                                                 "(!sl_on || dom_b[c] == sl_dom) &&")),
 "slots: the context leaves at the pad": (("cocotb", "version11"), ("        end else if (sl_stop) begin\n",
                                                                   "        end else if (1'b0) begin\n")),
 "slots: the switch empties the caches": (("cocotb", "version11"),
     ("                        mc_inv <= 1; sl_inv <= 1;\n", "                        sl_inv <= 1;\n")),
 "slots: the next domain waits for the switch": (("formal",), ("if (sl_due && sl_flushed && mc_idle && !e_mhold && !hm_on) begin",
                                                               "if (sl_due && mc_idle && !e_mhold && !hm_on) begin")),
 "slots: the switch waits for the caches": (("formal",), ("end else if (sl_inv && mc_idle && ic_idle) begin",
                                                          "end else if (sl_inv) begin")),
 "slots: a fill only in its domain's slots": (("formal",), ("            if (fx_len[c] != 0 && (!sl_on || (sl_go && fx_dom[c] == sl_dom))) begin",
                                                            "            if (fx_len[c] != 0) begin")),
 "domain: written only while stopped": (("formal",), ("else if (h_ctx_wr && h_off == R_DOM) dom_b[hctx] <= h_wdata[3:0];",
                                                      "else if (h_new && h_we && h_isctx && h_ctx_ok && h_off == R_DOM) dom_b[hctx] <= h_wdata[3:0];")),
 "halt now: only out of the core": (("formal",), ("!(loaded && cur == hctx) && rs_b[hctx] != RS_INVOKE;",
                                                  "rs_b[hctx] != RS_INVOKE;")),
 "halt now: not as the core loads it": (("formal",), ("wire h_halt_wait = (us == U_SWITCH || us == U_IDLE) && nxt_v && nxt == hctx;",
                                                      "wire h_halt_wait = 1'b0;")),
 "halt now: a resumed host call stays one": (("cocotb", "version11"),
     ("                                    else if (rs_b[hctx] == RS_HCR) begin\n",
      "                                    else if (1'b0) begin\n")),
}


class Timeout(Exception):
    pass


def kill_session(sid: int) -> None:
    """SIGKILL every process of session sid: the command and all it started. Not
    only its process group: sby starts each engine (smtbmc, the solver) in a group
    of its own, and killing the group alone left them running."""
    for d in pathlib.Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if os.getsid(int(d.name)) == sid:
                    os.kill(int(d.name), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def sh(cmd, cwd, env=None, timeout=3600, stop=None) -> tuple[int | None, str]:
    """Run cmd in a session of its own. If a line of its output matches stop, kill
    the session there (returncode None). On timeout kill it (the simulator and
    solvers too, not only pytest or sby) and raise Timeout."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, start_new_session=True)
    lines: list[str] = []
    done = threading.Event()
    hit = threading.Event()

    def read():
        for line in p.stdout:
            lines.append(line)
            if stop and re.search(stop, line):
                hit.set()
                break
        done.set()

    t = threading.Thread(target=read, daemon=True)
    t.start()
    try:
        if not done.wait(timeout):
            raise Timeout("".join(lines[-200:]))    # (what it did last)
    except BaseException:
        kill_session(p.pid)
        p.wait()
        raise
    if hit.is_set():
        kill_session(p.pid)
        p.wait()
        return None, "".join(lines)
    return p.wait(), "".join(lines)


def run(how) -> str:
    try:
        return check(how)
    except Timeout as e:
        log = ROOT / "build" / "mutant-timeout.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text(str(e))
        return f"FAILED otherwise: timed out (a hang the catcher does not report); its last lines: {log}"


def check(how) -> str:
    if how[0] == "formal":
        # the first failed assertion (base case: a trace; induction: not inductive)
        # means the proof cannot pass: stop there, as the solver may take long to
        # finish the other half
        _, out = sh(["sby", "-f", "wpu_core.sby", "prove"], ROOT / "formal",
                    timeout=4 * 3600,       # (minutes alone, over an hour on a busy host)
                    stop=r"Assert failed in wpu_core:")
        if "DONE (PASS" in out:
            return "SURVIVED"
        m = re.search(r"Assert failed in wpu_core: (\S+)", out)
        return f"caught: formal {m.group(1)}" if m else "FAILED otherwise: " + out[-300:]
    env = dict(os.environ, WPU_TESTCASE=how[1], WPU_RAND_SEEDS="0:1000")
    rc, out = sh([str(ROOT / ".venv/bin/pytest"), "-q", "-s", "tests/rtl/test_core.py"],
                 ROOT, env)
    if rc == 0:
        return "SURVIVED"
    if "ESCAPE" in out:
        return "caught: " + re.search(r"ESCAPE[^\n]*", out).group(0)[:100]
    if "Mismatch" in out:
        m = re.search(r"(commit log differs[^\n]*|Mismatch[^\n]*)", out)
        return "caught: lockstep " + m.group(0)[:90]
    if "AssertionError" in out:
        return f"caught: {how[1]} " + re.search(r"AssertionError[^\n]*", out).group(0)[:90]
    return "FAILED otherwise: " + out[-300:]


def main() -> int:
    orig, st = CORE.read_text(), CORE.stat()
    pick = sys.argv[1:]
    res = {}
    try:
        for name, (how, *pairs) in M.items():
            if pick and not any(p in name for p in pick):
                continue
            txt = orig
            for a, b in pairs:
                assert txt.count(a) == 1, (name, a)
                txt = txt.replace(a, b)
            CORE.write_text(txt)
            res[name] = run(how)
            print(f"{name}: {res[name]}", flush=True)
    finally:
        CORE.write_text(orig)
        # its time too: `make` would build the bitstream again for a newer file
        os.utime(CORE, ns=(st.st_atime_ns, st.st_mtime_ns))
    survivors = [k for k, v in res.items() if not v.startswith("caught")]
    print(f"{len(res) - len(survivors)}/{len(res)} mutants caught"
          + (f"; NOT caught: {survivors}" if survivors else ""))
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
