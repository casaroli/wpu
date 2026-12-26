// Formal properties of wpu_core (M4, M5), included under `ifdef FORMAL (formal/wpu_core.sby).
// The RAMs are replaced by formal/wpu_ram2_any.sv (any contents); the host port is
// unconstrained (any sequence of reads and writes). Proved by k-induction, i.e. for
// every reachable state, not only within a bounded number of cycles.
//
//  P1 memory isolation: every access the core makes to a RAM is inside the active
//     context's region [base, base + limit) of that pool.
//  P2 the active descriptor is sane: base + limit within the pool, for every pool;
//     linear memory stays inside the window and out of the code area, so no guest
//     store reaches code (D-067, D-069).
//     (The caches' AXI masters stay inside the DDR window, the instruction cache inside
//     its code area: p_axi_ar, p_axi_w in wpu_mcache, p_ic_ar in wpu_icache.)
//  P3 the guest cannot change its own descriptor: while a context is in the core, the
//     active descriptor and the context number never change, but for a grow of its
//     linear-memory region by the host (P8), which only raises its size.
//  P4 descriptor protection: a context's descriptor in the bank changes only by a host
//     write to that context, and only while the context is neither RUNNING nor in the
//     core; so does where its linear memory starts (P8).
//  P5 context separation: a context's architectural state and state code change only
//     by the host (writes, commands) or while that context itself is in the core; the
//     one exception is a notify waking a WAITING context (P7), which only makes it
//     RUNNING. Its wait registers change only while it is in the core.
//  P6 the fill engine writes only inside the linear-memory region of the context it
//     was started for, and the core never loads a context whose linear memory starts
//     there while the fill runs (VERSION 11: nothing else waits for a fill; before, no
//     context started until every fill had ended).
//  P7 wait and notify (R2, D-076, D-078): a WAITING context is never in the core; a
//     wait's address lies in the waiter's linear-memory region; a notify wakes only a
//     WAITING context without a timeout whose address is the notify's, which lies in
//     the notifier's region (so a program wakes only waiters on its own memory). A
//     context leaves WAITING only by a notify or WAKE (to RUNNING) or PARK (to HALTED,
//     VERSION 10), and PARK only while a notify on its address reaches the host (the
//     address in the filter, or the context's SWAIT bit set).
//  P8 grow by region (VERSION 10, D-080): a context's linear-memory size changes only
//     by a host write to that context while it is neither RUNNING nor in the core, or
//     by a grow of its own region (a GROW whose context's memory starts where its
//     does), which only raises it, to the size the grow gives.
//  P9 slots (VERSION 11, D-089): with SLOTS on, the core loads a context only of the
//     slot's domain and only in the slot's run window, and a context in the core while
//     a domain runs is of that domain; the slot's domain changes only after a switch,
//     during which nothing is in the core and both caches are emptied; the fill starts
//     a word only in its domain's run window; a context's domain changes only by a
//     host write while it is neither RUNNING nor in the core. A context in the core is
//     RUNNING but in the cycle it leaves (the host's HALT of one out of the core never
//     reaches one in it).
//  P10 the save engine and PORT_DOM (VERSION 12, D-093): the engine copies only
//     between the regions its context had at the command and that context's image
//     [IMG, IMG + its size), which lies in the window out of the code area; its context
//     is never RUNNING, WAITING or in the core meanwhile, nor its regions changed; with
//     slots on it starts a word only in the pad once the switch is done or in its
//     context's domain's run window; the memory cache's port b has one user at a time.
//     With PORT_DOM set and slots on, a host access to linear memory starts only in
//     that domain's run window.
//  P11 calls through gates (VERSION 13, D-105): besides an INVOKE, a context that was
//     READY or DONE starts only while it is open, by a context in the core of its own
//     domain, through a gate in that context's own gates that names its tag, and at
//     that gate's entry. It is opened only by the host's OPEN, or by its return to its
//     caller. A CALLING context runs again only by the return of the context it called,
//     and becomes HOSTCALL when that one stops otherwise, or by HALT; each waits for one
//     callee that no other waits for. (Its arguments and result are
//     moved by the core through the fence of the context they belong to: P1.)
//  P12 lent windows (VERSION 15, D-110): the one access of the core to memory that is not
//     the active context's is a read, by a LENT_COPY, inside a window that the gate of
//     the call the context is in lends it; the window lies in the linear memory of the
//     caller, and that caller waits for this context in CALLING (it did in the cycle
//     before, in which the host could not write its registers).
//  P13 the link (VERSION 16, D-114; the task prove_link, where the other core may send
//     anything in any cycle, so P1 to P12 hold whatever it does): a notify of the other
//     core wakes only a WAITING context without a timeout, and only one that waits at the
//     address the notify gave; this core asks for its own notify only with an address in
//     its active context's region. A context's GROUP changes only as its descriptor does
//     (P4), and what the core tells the other of it is the active context's. (What the
//     caches make of each other's writes: formal/wpu_link.sby.)

    logic f_past = 1'b0;
    always_ff @(posedge clk) f_past <= 1'b1;
    always_comb if (!f_past) assume (!rst_n);              // start in reset

    // the core enters a callee through a gate, or goes back to its caller (VERSION 13)
    wire f_enter = !stall && loaded && us == U_GC && g_enter;
    wire f_back  = !stall && loaded && us == U_GR && g_back;

    logic f_st_ok;                                          // every context's state is one
    always_comb begin
        f_st_ok = 1;
        for (int c = 0; c < NCTX; c++) if (st_b[c] > S_CALLING) f_st_ok = 0;
    end

    // ---- invariants the proofs rely on ----------------------------------------------
    always_comb if (rst_n) begin
        inv_cur: assert (32'(cur) < NCTX);
        inv_idle: assert (loaded == (us != U_IDLE));     // the FSM runs only with a context
        // the window registers (D-069): within 2**MEM_AW, the code area inside it
        inv_win:      assert (win_top <= WIN_MAX);
        inv_win_size: assert (win_size == fit_of(ddr_base, ddr_size) && ddr_size[5:0] == 0 && ddr_base[5:0] == 0);
        inv_code_off: assert (34'(code_off) + 34'(CODE_SZ) <= 34'(WIN_MAX));
        inv_us:   assert (us <= U_SWITCH);              // a valid state encoding
        inv_st:   assert (f_st_ok);
        // a blocking wait (wt_go) goes from its read straight to its push and retire
        // (which clears wt_go); a trap at the push leaves it to the switch, stopped
        if (loaded && wt_go) begin
            inv_wt_go: assert (us == U_APUSH || (us == U_SWITCH && st_b[cur] != S_RUNNING));
        end
        // the address an atomic computed lies in the active region (U_AA checked it),
        // on the whole way from U_AA to its retire (a fence, which has none, goes
        // straight to U_LQ with nothing to push)
        if (loaded && (wt_go || us == U_NTF ||
                       (is_atom && (us == U_MR || us == U_MW || us == U_APUSH || us == U_LK ||
                                    (us == U_LQ && at_push))))) begin
            inv_n_pa: assert (34'(n_pa) >= 34'(d.mem_base) &&
                              34'(n_pa) < 34'(d.mem_base) + 34'(d.mem_bytes));
        end
    end

    // ---- P1 + P2 -----------------------------------------------------------------
    always_comb if (rst_n) begin
        if (code0_a_en) begin
            p1_code0: assert (34'(code_phys0) >= 34'(d.code_base) &&
                              34'(code_phys0) < 34'(d.code_base) + 34'(d.code_len));
        end
        if (code1_a_en) begin
            p1_code1: assert (34'(code_phys1) >= 34'(d.code_base) &&
                              34'(code_phys1) < 34'(d.code_base) + 34'(d.code_len));
        end
        if (stk_a_en) begin                       // core reads (port A)
            p1_stack: assert (34'(sr_req ? stk_rphys : stk_phys) >= 34'(d.stack_base) &&
                              34'(sr_req ? stk_rphys : stk_phys) <
                              34'(d.stack_base) + 34'(d.stack_limit));
        end
        if (stk_w_en) begin                       // core writes (port B)
            p1_stack_w: assert (34'(stk_phys) >= 34'(d.stack_base) &&
                                34'(stk_phys) < 34'(d.stack_base) + 34'(d.stack_limit));
        end
        // the two read requests never coincide (port A has one address)
        p1_stack_one_read: assert (!(sr_req && sa_req && !sa_we));
        if (cs_a_en) begin
            p1_cstack: assert (34'(cs_phys) >= 34'(d.cstack_base) &&
                               34'(cs_phys) < 34'(d.cstack_base) + 34'(d.cstack_limit));
        end
        if (gl_a_en) begin
            p1_globals: assert (34'(gl_phys) >= 34'(d.globals_base) &&
                                34'(gl_phys) < 34'(d.globals_base) + 34'(d.n_globals));
        end
        if (tb_a_en) begin
            p1_table: assert (34'(tb_phys) >= 34'(d.table_base) &&
                              34'(tb_phys) < 34'(d.table_base) + 34'(d.table_len) +
                                             (us == U_G0 ? 34'(d.n_gates) : 34'd0));
        end
        if (mm_a_en && !ln_rd) begin
            p1_mem: assert (34'(mm_phys) >= 34'(d.mem_base) &&
                            34'(mm_phys) < 34'(d.mem_base) + 34'(d.mem_bytes));
        end
        // the core touches the RAMs only with a context loaded
        p1_loaded: assert (loaded || !(code0_a_en || code1_a_en || stk_a_en || stk_w_en || cs_a_en || gl_a_en ||
                                       tb_a_en || mm_a_en));
        if (loaded) begin
            p2_code:    assert (34'(d.code_base) + 34'(d.code_len) <= 34'(1) << CODE_AW);
            p2_stack:   assert (34'(d.stack_base) + 34'(d.stack_limit) <= 34'(1) << STACK_AW);
            p2_cstack:  assert (34'(d.cstack_base) + 34'(d.cstack_limit) <= 34'(1) << CSTACK_AW);
            p2_globals: assert (34'(d.globals_base) + 34'(d.n_globals) <= 34'(1) << GLOBALS_AW);
            p2_table:   assert (34'(d.table_base) + 34'(d.table_len) + 34'(d.n_gates) <= 34'(1) << TABLE_AW);
            // (an empty region may start anywhere: no access passes its fence)
            p2_mem:     assert (d.mem_bytes == 0 ||
                                34'(d.mem_base) + 34'(d.mem_bytes) <= 34'(lo_top) ||
                                (34'(d.mem_base) >= 34'(code_off) + 34'(CODE_SZ) &&
                                 34'(d.mem_base) + 34'(d.mem_bytes) <= 34'(win_top)));
        end
    end

    // ---- P3 ------------------------------------------------------------------------
    // a context leaves the core only through U_SWITCH, or a call through a gate and its
    // return (u_sw); while it stays, its descriptor
    // and number are constant, but for its memory's size, which a grow of its region
    // raises (P8)
    desc_t f_d_nm;                                // d without the size
    always_comb begin f_d_nm = d; f_d_nm.mem_bytes = '0; end
    always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
        if ($past(loaded) && !$past(u_sw)) begin
            p3_stays:      assert (loaded);
            p3_cur:        assert (cur == $past(cur));
            p3_descriptor: assert (f_d_nm == $past(f_d_nm));
            if (d.mem_bytes != $past(d.mem_bytes)) begin
                p3_grow: assert ($past(h_grow) && $past(g_base) == d.mem_base &&
                                 d.mem_bytes == $past(g_bytes) &&
                                 d.mem_bytes > $past(d.mem_bytes));
            end
        end
    end

    // ---- P4 + P5 -------------------------------------------------------------------
    // a notify on context c's wait address would reach the host (P7: PARK)
    logic [NCTX-1:0] f_kept;
    always_comb for (int c = 0; c < NCTX; c++) begin
        f_kept[c] = swait[c];
        for (int i = 0; i < NKW; i++) if (kw_v[i] && kw_pa[i] == wt_pa[c]) f_kept[c] = 1;
    end
    for (genvar c = 0; c < NCTX; c++) begin : g_ctx
        wire host_here = h_new && h_isctx && h_ctx_ok && hctx == CW'(c);
        always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
            if (dbank[c] != $past(dbank[c]) || mb_base[c] != $past(mb_base[c])) begin
                p4_desc_by_host: assert ($past(host_here && h_we) &&
                                         $past(st_b[c]) != S_RUNNING &&
                                         !($past(loaded) && $past(cur) == CW'(c)));
            end
            if (dom_b[c] != $past(dom_b[c])) begin
                p9_dom_by_host: assert ($past(host_here && h_we) &&
                                        $past(st_b[c]) != S_RUNNING &&
                                        !($past(loaded) && $past(cur) == CW'(c)));
            end
            // an immediate HALT of a context whose host call was answered (VERSION
            // 11): back to HOSTCALL, its results still to push, with DBG HALT, which a
            // host call proper never has, so the manager does not answer it twice
            if ($past(h_halt_go && hctx == CW'(c) && rs_b[c] == RS_HCR)) begin
                p9_halt_answered: assert (st_b[c] == S_HOSTCALL &&
                                          abank[c].dbg == {4'd0, DBG_HALT});
            end
            if (mb_bytes[c] != $past(mb_bytes[c])) begin
                p8_mem: assert (($past(host_here && h_we) && $past(h_desc_wr) &&
                                 $past(st_b[c]) != S_RUNNING &&
                                 !($past(loaded) && $past(cur) == CW'(c))) ||
                                ($past(h_grow) && $past(g_base) == mb_base[c] &&
                                 mb_bytes[c] == $past(g_bytes) &&
                                 mb_bytes[c] > $past(mb_bytes[c])));
            end
            if (abank[c] != $past(abank[c])) begin
                p5_arch: assert ($past(host_here && h_we) ||
                                 ($past(loaded) && $past(cur) == CW'(c)));
            end
            if (st_b[c] != $past(st_b[c])) begin
                p5_state: assert ($past(host_here && h_we) ||
                                  ($past(loaded) && $past(cur) == CW'(c)) ||
                                  ($past(n_wake) && $past(n_oi) == CW'(c) &&
                                   $past(st_b[c]) == S_WAITING && st_b[c] == S_RUNNING) ||
                                  ($past(rn_wake) && $past(rn_i) == CW'(c) &&
                                   $past(st_b[c]) == S_WAITING && st_b[c] == S_RUNNING) ||
                                  ($past(f_enter) && $past(g_to) == CW'(c) && st_b[c] == S_RUNNING) ||
                                  ($past(f_back) && $past(cl_from[cur]) == CW'(c) &&
                                   $past(st_b[c]) == S_CALLING && st_b[c] == S_RUNNING) ||
                                  ($past(st_b[c]) == S_CALLING && st_b[c] == S_HOSTCALL &&
                                   !$past(o_run[cl_to[c]])));
            end
            if (wt_pa[c] != $past(wt_pa[c]) || wt_tm[c] != $past(wt_tm[c])) begin
                p5_wait: assert ($past(loaded) && $past(cur) == CW'(c));
            end
            // leaving WAITING: a notify or WAKE (RUNNING), PARK (HALTED) and only with
            // the wait's address kept by the filter or the context's SWAIT bit set (a
            // notify on it then reaches the host); nothing else
            if ($past(st_b[c]) == S_WAITING && st_b[c] != S_WAITING) begin
                p7_leave: assert (($past(n_wake) && $past(n_oi) == CW'(c) && st_b[c] == S_RUNNING) ||
                                  ($past(rn_wake) && $past(rn_i) == CW'(c) && st_b[c] == S_RUNNING) ||
                                  ($past(h_wake) && $past(hctx) == CW'(c) && st_b[c] == S_RUNNING) ||
                                  ($past(h_park) && $past(hctx) == CW'(c) && st_b[c] == S_HALTED));
                if (st_b[c] == S_HALTED) begin
                    p7_park_kept: assert ($past(f_kept[c]));
                end
            end
            // entering WAITING: only from the core, at an address in the waiter's region
            if (st_b[c] == S_WAITING && $past(st_b[c]) != S_WAITING) begin
                p7_wait_self:      assert ($past(loaded) && $past(cur) == CW'(c));
                p7_wait_in_region: assert (34'(wt_pa[c]) >= 34'($past(d.mem_base)) &&
                                           34'(wt_pa[c]) <
                                           34'($past(d.mem_base)) + 34'($past(d.mem_bytes)));
            end
            // a context running in the core is never written by the host
            if ($past(loaded) && $past(cur) == CW'(c) && !$past(u_sw) &&
                abank[c] != $past(abank[c])) begin
                p5_no_host_write_while_in_core: assert (0);
            end
        end
    end

    // ---- P7 ------------------------------------------------------------------------
    // The age matrix orders the waiters (w_old[i][j]: i waited before j): irreflexive,
    // and among WAITING contexts total, antisymmetric and transitive, so exactly one
    // matching waiter is the oldest (each wait makes the waiter the youngest).
    for (genvar i = 0; i < NCTX; i++) begin : g_age
        always_comb if (rst_n) begin
            inv_w_irrefl: assert (!w_old[i][i]);
        end
        for (genvar j = 0; j < NCTX; j++) begin : g_j
            if (j != i) begin : g_ij
                always_comb if (rst_n && st_b[i] == S_WAITING && st_b[j] == S_WAITING) begin
                    inv_w_total: assert (w_old[i][j] != w_old[j][i]);
                end
                for (genvar k = 0; k < NCTX; k++) begin : g_k
                    if (k != i && k != j) begin : g_ijk
                        always_comb if (rst_n && st_b[i] == S_WAITING && st_b[j] == S_WAITING &&
                                        st_b[k] == S_WAITING && w_old[i][j] && w_old[j][k]) begin
                            inv_w_trans: assert (w_old[i][k]);
                        end
                    end
                end
            end
        end
    end
    always_comb if (rst_n) begin
        if (loaded && !u_sw) begin
            p7_not_scheduled: assert (st_b[cur] != S_WAITING);
        end
        if (n_wake) begin
            p7_wake_waiting:   assert (st_b[n_oi] == S_WAITING && n_oi != cur);
            p7_wake_untimed:   assert (!wt_tm[n_oi]);
            p7_wake_match:     assert (wt_pa[n_oi] == n_pa);
            p7_wake_in_region: assert (34'(wt_pa[n_oi]) >= 34'(d.mem_base) &&
                                       34'(wt_pa[n_oi]) < 34'(d.mem_base) + 34'(d.mem_bytes));
        end
    end

    // ---- P6 ------------------------------------------------------------------------
    // the core loads a context this cycle (U_IDLE, or a switch to another or to cur
    // again after it left)
    wire f_load = !stall && nxt_v &&
                  (us == U_IDLE || (us == U_SWITCH && !(nxt == cur && st_b[cur] == S_RUNNING)));
    // ... or in a call through a gate (VERSION 13)
    wire f_loads = f_load || f_enter || f_back;
    // each context's fill (VERSION 11): within the region its context had at the FILL,
    // and no context of that region is loaded while it runs
    for (genvar c = 0; c < NCTX; c++) begin : g_fill
        desc_t f_desc;                            // the descriptor at the FILL (sanitized)
        always_ff @(posedge clk)
            if (h_new && h_isctx && h_ctx_ok && h_we && h_off == R_CMD && h_wdata[7:0] == CMD_FILL &&
                !u_sw && !h_ctx_busy && hctx == CW'(c) && fx_len[c] == 0)
                f_desc <= sanitize(bank(hctx));
        always_comb if (rst_n && f_past && fx_len[c] != 0) begin
            inv_f_aligned:  assert (fx_len[c][1:0] == 2'b00);
            inv_f_desc:     assert (34'(f_desc.mem_base) + 34'(f_desc.mem_bytes) <= 34'(1) << MEM_AW);
            inv_f_base:     assert (fx_base[c] == f_desc.mem_base);
            if (f_loads) begin
                p6_no_load: assert (mb_base[ld_n] != fx_base[c]);
            end
            p6_in_region:   assert (34'(fx_addr[c]) >= 34'(f_desc.mem_base) &&
                                    34'(fx_addr[c]) + 34'(fx_len[c]) <= 34'(f_desc.mem_base) +
                                                                        34'(f_desc.mem_bytes));
        end
    end

    // ---- P9 ------------------------------------------------------------------------
    always_comb if (rst_n && f_past) begin
        inv_in_core_running: assert (!loaded || us == U_SWITCH || st_b[cur] == S_RUNNING);
        inv_sl_go:  assert (!sl_go || sl_run);
        inv_sl_inv: assert (!(sl_inv && sl_flushed));    // a switch asks, then it is done
        inv_f_hold: assert (!f_hold || (32'(f_sel) < NCTX && fx_len[f_sel] != 0));
        if (sl_on && sl_run) begin
            inv_sl_run: assert (!sl_inv && !sl_flushed);
        end
        inv_sl_idx: assert (5'(sl_idx) < 5'd16 && sched_n >= 5'd1 && sched_n <= 5'd16);
        if (sl_on && f_loads) begin
            p9_load_dom: assert (dom_b[ld_n] == sl_dom);
            p9_load_go:  assert (sl_go);
        end
        if (sl_on && sl_run && loaded) begin
            p9_in_core: assert (dom_b[cur] == sl_dom);
        end
        if (sl_on && (sl_inv || sl_flushed)) begin
            p9_switch_empty: assert (!loaded);
        end
        if (sl_on && f_use && !f_hold) begin
            p9_fill: assert (sl_go && fx_dom[f_cur] == sl_dom);
        end
        // the switch's length depends on no one's traffic: no host DDR access starts
        // in it (one already in the cache ends)
        if (sl_on && !sl_go && !sl_flushed && mm_b_en && !f_use && !e_use) begin
            p9_host_held: assert (hm_on);
        end
        if (sl_on && !sl_go && !sl_flushed && e_use) begin
            p9_engine_held: assert (e_mhold);
        end
        // nor in the pad's tail, so the next slot starts on its grid
        if (sl_tail && mm_b_en) begin
            p9_tail: assert (f_use || (e_use ? e_mhold : hm_on));
        end
        if (sl_on && !sl_go && !sl_due && sl_runw > SL_TAIL && sl_t > sl_len - SL_TAIL) begin
            p9_tail_at: assert (sl_tail);
        end
        if (sl_on && !sl_go && sl_due && e_use) begin
            p9_due: assert (e_mhold);
        end
    end
    always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
        if ($past(sl_on) && sl_on && sl_dom != $past(sl_dom)) begin
            p9_switch: assert ($past(sl_flushed) && !$past(loaded));
        end
    end
    // the switch empties both caches: it is done only once each has walked every line
    // in a walk that started after the switch asked (one already under way may have
    // passed lines filled since). f_*s: a walk started since the ask; f_*w: it ended.
    logic f_ms, f_mw, f_is, f_iw;
    always_ff @(posedge clk) begin
        if (!rst_n || (sl_on && !sl_go && !sl_flushed && !loaded && !sl_inv)) begin
            f_ms <= 0; f_mw <= 0; f_is <= 0; f_iw <= 0;
        end else begin
            if (3'(u_mem.cs) == 3'd0 && u_mem.init_i == '0) f_ms <= 1;
            if (3'(u_mem.cs) == 3'd0 && u_mem.init_i == '1 && f_ms) f_mw <= 1;
            if (3'(u_code.cs) == 3'd0 && u_code.init_i == '0) f_is <= 1;
            if (3'(u_code.cs) == 3'd0 && u_code.init_i == '1 && f_is) f_iw <= 1;
        end
    end
    always_comb if (rst_n && f_past && sl_on && sl_flushed) begin
        p9_switch_emptied: assert (f_mw && f_iw);
    end
    // while the switch waits: each cache has walked, walks (from its first line), or
    // has the switch's request still to start
    always_comb if (rst_n && f_past && sl_on && sl_inv) begin
        inv_sl_mwalk: assert (f_mw || (3'(u_mem.cs) == 3'd0 && (f_ms || u_mem.init_i == '0)) ||
                              (!f_ms && (mc_inv || u_mem.inv_pend)));
        inv_sl_iwalk: assert (f_iw || (3'(u_code.cs) == 3'd0 && (f_is || u_code.init_i == '0)) ||
                              (!f_is && (mc_inv || u_code.inv_all_p)));
    end

    // ---- P10 -----------------------------------------------------------------------
    desc_t f_edesc;                               // the engine's context's, at the command
    always_ff @(posedge clk) if (e_start) f_edesc <= sanitize(bank(hctx));
    desc_t f_ecur;
    assign f_ecur = sanitize(bank(e_ctx));
    // slots of the regions before the current one, and the image's offset now
    logic [35:0] f_epre, f_eoff, f_etot;
    always_comb begin
        f_epre = '0;
        for (int p = 0; p < 4; p++) if (2'(p) < e_pool) f_epre = f_epre + 36'(e_n[p]);
        f_etot = 36'(e_n[0]) + 36'(e_n[1]) + 36'(e_n[2]) + 36'(e_n[3]);
        f_eoff = ((f_epre + 36'(e_i)) << 3) + ((e_st == E_W1 || e_st == E_R1) ? 36'd4 : 36'd0) +
                 ((e_ld && e_st == E_P) ? 36'd8 : 36'd0);
    end
    always_comb if (rst_n && f_past) begin
        inv_e_one:  assert (!(e_mhold && f_hold) && !(e_mhold && hm_on) && !(f_hold && hm_on));
        if (e_mhold) begin
            inv_e_hold: assert (e_on && e_mreq);
        end
        if (e_on) begin
            inv_e_ctx:  assert (32'(e_ctx) < NCTX);
            inv_e_st:   assert (e_st <= E_R1 && (e_ld ? (e_st != E_L && e_st != E_W0 && e_st != E_W1)
                                                      : (e_st != E_R0 && e_st != E_R1)));
            inv_e_i:    assert (e_st == E_NEXT ? e_i <= e_n[e_pool] : e_i < e_n[e_pool]);
            inv_e_n:    assert (e_n[0] <= 32'(f_edesc.stack_limit) && e_n[1] <= 32'(f_edesc.cstack_limit) &&
                                e_n[2] <= f_edesc.n_globals &&
                                e_n[3] <= f_edesc.table_len + 32'(f_edesc.n_gates));
            inv_e_base: assert (e_sb == f_edesc.stack_base && e_cb == f_edesc.cstack_base &&
                                e_gb == f_edesc.globals_base && e_tb == f_edesc.table_base);
            // (in the address's width: an image may end at the window's top)
            inv_e_addr: assert (e_addr == MEM_AW'(36'(e_lo) + f_eoff) && 36'(e_lo) + f_eoff <= 36'(e_hi));
            inv_e_hi:   assert (36'(e_hi) == 36'(e_lo) + (f_etot << 3));
            p10_image:  assert (e_hi <= lo_top ||
                                (34'(e_lo) >= 34'(code_off) + 34'(CODE_SZ) && e_hi <= win_top));
            // the context stays out of the core, its regions as they were
            p10_out:    assert (st_b[e_ctx] != S_RUNNING && st_b[e_ctx] != S_WAITING &&
                                st_b[e_ctx] != S_CALLING && !open_b[e_ctx] &&
                                !(loaded && cur == e_ctx));
            p10_desc:   assert (f_ecur.stack_base == f_edesc.stack_base &&
                                f_ecur.stack_limit == f_edesc.stack_limit &&
                                f_ecur.cstack_base == f_edesc.cstack_base &&
                                f_ecur.cstack_limit == f_edesc.cstack_limit &&
                                f_ecur.globals_base == f_edesc.globals_base &&
                                f_ecur.n_globals == f_edesc.n_globals &&
                                f_ecur.table_base == f_edesc.table_base &&
                                f_ecur.table_len == f_edesc.table_len &&
                                f_ecur.n_gates == f_edesc.n_gates);
        end
        // its words: inside the image; with slots on, only where it may
        if (e_use) begin
            p10_ddr: assert (33'(e_addr) >= e_lo && 34'(e_addr) + 34'd4 <= 34'(e_hi));
        end
        if (sl_on && e_use && !e_mhold) begin
            p10_slot: assert ((!sl_go && sl_flushed) || (sl_go && sl_dom == dom_b[e_ctx]));
        end
        // its slots: inside the context's regions
        if (e_pgrant) begin
            case (e_pool)
                2'd0: p10_stack:   assert (34'(stk_b_addr) >= 34'(f_edesc.stack_base) &&
                                           34'(stk_b_addr) < 34'(f_edesc.stack_base) + 34'(f_edesc.stack_limit));
                2'd1: p10_cstack:  assert (34'(cs_b_addr) >= 34'(f_edesc.cstack_base) &&
                                           34'(cs_b_addr) < 34'(f_edesc.cstack_base) + 34'(f_edesc.cstack_limit));
                2'd2: p10_globals: assert (34'(gl_b_addr) >= 34'(f_edesc.globals_base) &&
                                           34'(gl_b_addr) < 34'(f_edesc.globals_base) + 34'(f_edesc.n_globals));
                default: p10_table: assert (34'(tb_b_addr) >= 34'(f_edesc.table_base) &&
                                            34'(tb_b_addr) < 34'(f_edesc.table_base) + 34'(f_edesc.table_len) +
                                                             34'(f_edesc.n_gates));
            endcase
        end
        // a host write to a pool carries the host's word, whatever the engine does in
        // another pool in the same cycle
        if (hs == 2'd1 && hq_we) begin
            if (hq_region == 4'h2 && stk_b_en) begin
                p10_host_stk: assert (stk_b_addr == hq_addr[STACK_AW+2:3] && p_b_wdata[0] == {2{hq_wdata}});
            end
            if (hq_region == 4'h3) begin
                p10_host_cs: assert (cs_b_en && cs_b_addr == hq_addr[CSTACK_AW+2:3] && p_b_wdata[1] == {2{hq_wdata}});
            end
            if (hq_region == 4'h4) begin
                p10_host_gl: assert (gl_b_en && gl_b_addr == hq_addr[GLOBALS_AW+2:3] && p_b_wdata[2] == {2{hq_wdata}});
            end
            if (hq_region == 4'h5) begin
                p10_host_tb: assert (tb_b_en && tb_b_addr == hq_addr[TABLE_AW+2:3] && p_b_wdata[3] == {2{hq_wdata}});
            end
        end
        // PORT_DOM: a host access to linear memory starts only in its domain's window
        if (sl_on && port_dom != 0 && hs == 2'd1 && hq_region == 4'h8 && mm_b_en && !f_use &&
            !e_use && !hm_on) begin
            p10_port_dom: assert (sl_go && sl_dom == port_dom);
        end
    end

    // ---- P11 -----------------------------------------------------------------------
    // the gate the active context's call uses, as the table pool gave it (the entry of
    // its import, P1), and the entry a callee is to start at
    logic [63:0] f_gate;
    logic        f_g1;
    always_ff @(posedge clk) if (!stall) begin
        f_g1 <= us == U_G0 && tb_a_en;
        if (us == U_G1) f_gate <= tb_rdata;
    end
    wire f_gcall = us == U_G2 || us == U_GA || us == U_GL || us == U_GC;
    for (genvar c = 0; c < NCTX; c++) begin : g_call
        wire f_host = h_new && h_isctx && h_ctx_ok && h_we && hctx == CW'(c);
        always_comb if (rst_n && f_past) begin
            if (open_b[c]) begin
                inv_open: assert ((st_b[c] == S_READY || st_b[c] == S_DONE) && !cl_v[c] &&
                                  !(loaded && cur == CW'(c) && us != U_SWITCH));
            end
            if (cl_v[c]) begin
                inv_from: assert (32'(cl_from[c]) < NCTX && cl_from[c] != CW'(c));
            end
            if (st_b[c] == S_CALLING) begin
                inv_calling: assert (32'(cl_to[c]) < NCTX && cl_to[c] != CW'(c) &&
                                     !(loaded && cur == CW'(c)));
                // while its callee is live they belong together
                if (o_run[cl_to[c]]) begin
                    inv_link: assert (cl_v[cl_to[c]] && cl_from[cl_to[c]] == CW'(c));
                end
            end
            // (g_m is a cycle old: what it says holds while the context stays open)
            if (loaded && (us == U_GA || us == U_GL || us == U_GC) && g_m[c] && open_b[c]) begin
                inv_g_m: assert (tag_b[c] == g_ent[47:32] && dom_b[c] == dom_b[cur] && CW'(c) != cur);
            end
        end
        always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
            // a context with nothing to do starts by INVOKE, or by a call of its domain
            // that names it, at the gate's entry with no frame
            if ($past(st_b[c] == S_READY || st_b[c] == S_DONE) && st_b[c] == S_RUNNING) begin
                p11_enter: assert ($past(f_host && h_off == R_CMD && h_wdata[7:0] == CMD_INVOKE) ||
                                   ($past(f_enter && g_to == CW'(c) && open_b[c] &&
                                          f_gate[63] && f_gate[47:32] == tag_b[c] &&
                                          dom_b[cur] == dom_b[c] && st_b[cur] == S_RUNNING) &&
                                    cur == CW'(c) && c_target == {8'd0, $past(f_gate[23:0])} &&
                                    c_ret == HOST_RET && c_invoke && !c_tail &&
                                    a.sp == 0 && a.fp == 0 && a.nloc == 0 && a.csp == 0));
            end
            // opened by OPEN, or by its return to the caller that waits for it
            if (open_b[c] && !$past(open_b[c])) begin
                p11_open: assert ($past(f_host && h_off == R_CMD && h_wdata[7:0] == CMD_OPEN) ||
                                  $past(f_back && cur == CW'(c)));
            end
            // its tag and domain stay while it is open
            if (open_b[c] && $past(open_b[c])) begin
                p11_open_keeps: assert (tag_b[c] == $past(tag_b[c]) && dom_b[c] == $past(dom_b[c]));
            end
            // a caller runs again only by its own callee's return, which leaves that open
            if ($past(st_b[c]) == S_CALLING && st_b[c] != S_CALLING) begin
                p11_back: assert (($past(f_back && cl_from[cur] == CW'(c) && cl_to[c] == cur &&
                                         dom_b[cur] == dom_b[c]) && st_b[c] == S_RUNNING &&
                                   cur == CW'(c)) ||
                                  (st_b[c] == S_HOSTCALL &&
                                   ($past(!o_run[cl_to[c]]) ||
                                    $past(f_host && h_off == R_CMD && h_wdata[7:0] == CMD_HALT))));
            end
            // it does not wait for one that has stopped
            if (st_b[c] == S_CALLING && $past(st_b[c]) == S_CALLING) begin
                p11_live: assert ($past(o_run[cl_to[c]]));
            end
        end
        for (genvar k = 0; k < NCTX; k++) if (k != c) begin : g_two
            always_comb if (rst_n && f_past && st_b[c] == S_CALLING && st_b[k] == S_CALLING &&
                            o_run[cl_to[c]] && o_run[cl_to[k]]) begin
                p11_one: assert (cl_to[c] != cl_to[k]);
            end
        end
    end
    always_comb if (rst_n && f_past) begin
        if (f_gcall) begin
            inv_g_ent: assert (g_ent == f_gate);
            inv_g_n:   assert (us == U_G2 || (g_ent[63] && 16'(g_ent[51:48]) == a.hc_nargs));
        end
        if (us == U_G1) begin
            inv_g1: assert (f_g1);
        end
        if (us == U_GC || us == U_GA || us == U_GL) begin
            inv_g_to: assert (us == U_GA || 32'(g_to) < NCTX);
        end
        if (us == U_GR) begin
            inv_gr: assert (cl_v[cur] && 32'(cl_from[cur]) < NCTX);
        end
    end

    // ---- P12 -----------------------------------------------------------------------
    wire [CW-1:0] f_ldr = cl_from[cur];           // who lends to the active context
    always_comb if (rst_n && f_past) begin
        // the active descriptor's memory is the bank's (a word-aligned base)
        if (loaded) begin
            inv_d_mem: assert (d.mem_base == {mb_base[cur][MEM_AW-1:2], 2'b00} &&
                               d.mem_bytes <= mb_bytes[cur]);
        end
        // the windows on their way: none until read, each checked before the next
        if (us == U_G2 || us == U_GA || (us == U_GL && gw_i == 3'd0)) begin
            inv_gw_none: assert (gw_p[0] == 0 && gw_e[0] == 0);
        end
        if (us == U_G2 || us == U_GA || (us == U_GL && gw_i <= 3'd4)) begin
            inv_gw_none1: assert (gw_p[1] == 0 && gw_e[1] == 0);
        end
        if (us == U_GL && gw_i[1:0] == 2'd3) begin
            inv_gw_order: assert (33'(gw_p[gw_i[2]]) <= gw_e[gw_i[2]]);
        end
        if (us == U_GL && gw_i[1:0] != 2'd0) begin
            inv_gw_some: assert (gw_a != 0);
        end
        if ((us == U_GL && gw_i[2]) || us == U_GC) begin
            inv_gw0: assert (33'(gw_p[0]) <= gw_e[0] && gw_e[0] <= d.mem_bytes);
        end
        if (us == U_GC) begin
            inv_gw1: assert (33'(gw_p[1]) <= gw_e[1] && gw_e[1] <= d.mem_bytes);
        end
        if (loaded && bk_lent && bk_live && (us == U_B1 || us == U_B2 || us == U_BR)) begin
            inv_bk_from: assert (32'(f_ldr) < NCTX && f_ldr != cur && cl_v[cur] &&
                                 cl_to[f_ldr] == cur);
            inv_bk_win:  assert (bk_lb == {mb_base[f_ldr][MEM_AW-1:2], 2'b00} &&
                                 33'(bk_lp) <= bk_le && bk_le <= mb_bytes[f_ldr] &&
                                 34'(bk_lb) + 34'(bk_le) <= 34'(1) << MEM_AW);
            inv_bk_lw:   assert (bk_lb == lw_b[cur] &&
                                 ((bk_lp == lw_p0[cur] && bk_le == lw_e0[cur]) ||
                                  (bk_lp == lw_p1[cur] && bk_le == lw_e1[cur])));
        end
        if (mm_a_en && ln_rd) begin
            p12_read:   assert (ma_we == 4'd0 && bk_live);
            p12_window: assert (34'(mm_phys) >= 34'(lw_b[cur]) + 34'({bk_lp[31:2], 2'b00}) &&
                                34'(mm_phys) < 34'(lw_b[cur]) + 34'(bk_le) &&
                                ((bk_lp == lw_p0[cur] && bk_le == lw_e0[cur]) ||
                                 (bk_lp == lw_p1[cur] && bk_le == lw_e1[cur])));
            p12_caller: assert (34'(mm_phys) >= 34'(mb_base[f_ldr][MEM_AW-1:2]) << 2 &&
                                34'(mm_phys) < 34'(mb_base[f_ldr]) + 34'(mb_bytes[f_ldr]));
        end
    end
    always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
        if (loaded && us != U_SWITCH && bk_live && $past(loaded) && $past(cur) == cur && !$past(u_sw)) begin
            p12_waits: assert ($past(g_live));
        end
    end
    for (genvar c = 0; c < NCTX; c++) begin : g_lent
        always_comb if (rst_n && f_past) begin
            inv_mb_word: assert (mb_base[c][1:0] == 2'b00);
        end
        always_comb if (rst_n && f_past && st_b[c] == S_CALLING && o_run[cl_to[c]]) begin
            inv_lw: assert (lw_b[cl_to[c]] == {mb_base[c][MEM_AW-1:2], 2'b00} &&
                            33'(lw_p0[cl_to[c]]) <= lw_e0[cl_to[c]] && lw_e0[cl_to[c]] <= mb_bytes[c] &&
                            33'(lw_p1[cl_to[c]]) <= lw_e1[cl_to[c]] && lw_e1[cl_to[c]] <= mb_bytes[c]);
            // (and in the window: the caller's size was cut to it as it was loaded)
            inv_lw_top: assert (34'(lw_b[cl_to[c]]) + 34'(lw_e0[cl_to[c]]) <= 34'(1) << MEM_AW &&
                                34'(lw_b[cl_to[c]]) + 34'(lw_e1[cl_to[c]]) <= 34'(1) << MEM_AW);
        end
        always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n)) begin
            // a caller's memory stays where it is, and only grows
            if ($past(st_b[c]) == S_CALLING) begin
                p12_stays: assert (mb_base[c] == $past(mb_base[c]) && mb_bytes[c] >= $past(mb_bytes[c]));
            end
        end
    end

    // ---- P13 -----------------------------------------------------------------------
    logic [MEM_AW-1:0] f_rn_pa;                   // the address of the other core's notify
    always_ff @(posedge clk) if (!rn_on) f_rn_pa <= li.npa;
    always_comb if (rst_n && f_past) begin
        if (!LINK) begin
            inv_lk_off: assert (us != U_LK && us != U_LQ && !rn_on && !nr_req && !hold &&
                                (us != U_NTF || nr_done));
        end
        if (nr_req) begin                         // it asks until it has the answer
            inv_nr: assert (!nr_done && n_left != 0 && (nr_first || n_m == '0));
        end
        if (rn_wake) begin
            p13_wake: assert (st_b[rn_i] == S_WAITING && !wt_tm[rn_i] && wt_pa[rn_i] == f_rn_pa &&
                              !(loaded && !u_sw && cur == rn_i));
        end
        if (nr_req) begin
            p13_ask: assert (loaded && us == U_NTF && 34'(n_pa) >= 34'(d.mem_base) &&
                             34'(n_pa) < 34'(d.mem_base) + 34'(d.mem_bytes));
        end
        if (loaded) begin
            p13_group: assert (a_grp == grp_b[cur]);
        end
    end
    for (genvar c = 0; c < NCTX; c++) begin : g_grp
        always_comb if (rst_n && f_past && rn_on && rn_m[c] && st_b[c] == S_WAITING) begin
            inv_rn_m: assert (wt_pa[c] == f_rn_pa);
        end
        always_ff @(posedge clk) if (f_past && rst_n && $past(rst_n) && grp_b[c] != $past(grp_b[c])) begin
            p13_group_by_host: assert ($past(h_new && h_isctx && h_ctx_ok && h_we && hctx == CW'(c)) &&
                                       $past(st_b[c]) != S_RUNNING &&
                                       !($past(loaded) && $past(cur) == CW'(c)));
        end
    end

    // ---- reachability (cover task): the proofs are not vacuous ----------------------
`ifdef COVER_LK
    always_ff @(posedge clk) if (rst_n) begin                     // the cover_link task
        c_lk_wake: cover (rn_wake);                                  // the other core's notify wakes
        c_lk_ask:  cover (nr_req && li.nack && li.ncnt == 5'd1);     // this core's, and the answer
        c_lk_rmw:  cover (loaded && us == U_LQ && lk_quiet && at_push);  // a write of an atomic has arrived
    end
`elsif COVER_R2
    always_ff @(posedge clk) if (rst_n) begin                     // the cover_r2 task
        c_wake:   cover (n_wake);                                    // a notify that wakes
        c_park:   cover (h_park);                                    // a waiter parked
        c_enter:  cover (f_enter);                                   // a call through a gate
        c_shut:   cover (!stall && loaded && us == U_GA && g_m == '0);  // a gate's program is not open: the host's call
        c_back:   cover (f_back);                                    // and its return to the caller
        c_grow:   cover (h_grow && loaded && d.mem_base == g_base &&
                         g_bytes > d.mem_bytes);                     // a grow reaches the core
    end
`else
    always_ff @(posedge clk) if (rst_n) begin
        c_store:  cover (mm_a_en && ma_we != 0);                    // a guest store
        c_switch: cover (us == U_SWITCH && loaded && nxt_v && nxt != cur &&
                         st_b[cur] == S_RUNNING);                   // preemption by quantum
        c_two:    cover (st_b[0] == S_RUNNING && st_b[1] == S_RUNNING && loaded);
        c_fill:   cover (f_pend != 0 && loaded);                     // a fill beside a guest
        c_wait:   cover (st_b[0] == S_WAITING && !wt_tm[0]);         // a wait that blocks
        c_slot:   cover (sl_on && sl_go && loaded && sl_dom != 0);  // a domain's slot (VERSION 11)
        c_halt:   cover (h_halt_go);                                // HALT out of the core
        c_save:   cover (e_use && !e_ld && e_pool == 2'd1);          // the engine saves a call stack (VERSION 12)
        c_beside: cover (e_pgrant && e_ld && e_pool == 2'd1 && hs == 2'd1 && hq_we && hq_region == 4'h2);   // a host write to a pool beside the engine in another
        c_load:   cover (e_pgrant && e_ld && e_pool == 2'd0);        // and loads a stack slot
        c_pd:     cover (pd_miss);                                   // PORT_DOM drops an access
        c_sltail: cover (sl_tail && sl_flushed && h_mm && !hm_on);   // a host access waits out the pad's tail
    end
`endif
