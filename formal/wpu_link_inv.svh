// Why the link is right (included by formal/wpu_link.sv): statements about every state, which together
// imply themselves for the next one. For the sizes of wpu_link.sby (CACHE_AW 1, WB_N 2, LK_OUT 2).
//
// A core's writes under way are its slots 0..3: 0 and 1 sent to memory (the oldest first), 2 and 3 in
// the write buffer. L is the watched word's line.
    wire [1:0] L  = wa[WA-1:4];
    wire [3:0] WB = wa[WA-1:2];
    logic [3:0] iv [2], iln [2], iw [2], ild [2], ival [2];   // slot: used; of line L; writes the bit; landed; the value
    logic [4:0] inum [2][4];                                  // its number
    logic [3:0] blk [2][2];                                   // buffer entry j of core k waits for the other's slot s
    logic [1:0] tagm [2][2];                                  // {valid, tag} of a line
    logic [1:0] w;                                            // the watched bit in the cache's banks
    logic [1:0] cached, y_act, y_ln, u_act, fl;               // see below
    logic [1:0] any_u, new_v;                                 // a write of the bit that has not landed; the youngest's value
    logic [1:0] new_s [2];
    // a count of the other core's that something waits for lies from one before x_done to x_in
    wire [4:0] under [2] = '{5'(g[0].u.x_in - g[0].u.x_done + 5'd1), 5'(g[1].u.x_in - g[1].u.x_done + 5'd1)};
    function automatic logic lt5(input logic [4:0] a, b, base);   // a < b, both near base
        logic signed [4:0] x, y;
        x = a - base; y = b - base;
        return x < y;
    endfunction

    for (genvar k = 0; k < 2; k++) begin : gi
        localparam int O = 1 - k;
        wire [1:0] cnt = g[k].u.wb_cnt;
        wire [7:0] bo  = g[k].u.b_out;
        wire       phk = ph == 1'(k);
        logic old_v, old_o; logic [1:0] old_s;
        always_comb begin
            for (int s = 0; s < 2; s++) begin                 // in the memory's port
                inum[k][s] = g[k].u.x_done + 5'(s);
                iv[k][s]   = 8'(s) < bo;
                iln[k][s]  = iv[k][s] && tv_(inum[k][s][3:0]) && th_(inum[k][s][3:0]) == L;
                ild[k][s]  = 3'(s) < g[k].ql;
                if (3'(s) < g[k].qn) begin
                    iw[k][s] = iv[k][s] && g[k].q_is[s]; ival[k][s] = g[k].q_v[s];
                end else begin
                    iw[k][s] = iv[k][s] && g[k].have_a && g[k].have_w && g[k].aw_is && g[k].w_be; ival[k][s] = g[k].w_v;
                end
            end
            for (int j = 0; j < 2; j++) begin                 // in the write buffer
                automatic logic e = g[k].u.wb_head + 1'(j);
                inum[k][2 + j] = g[k].u.x_done + 5'(bo) + 5'(j);
                iv[k][2 + j]   = 2'(j) < cnt;
                iln[k][2 + j]  = iv[k][2 + j] && g[k].u.wb_addr[e][3:2] == L;
                ild[k][2 + j]  = 0;
                iw[k][2 + j]   = iv[k][2 + j] && g[k].u.wb_addr[e] == WB && g[k].u.wb_strb[e][{wa[1:0], 2'b00}];
                ival[k][2 + j] = g[k].u.wb_data[e][{wa[1:0], 5'd0}];
                for (int s = 0; s < 4; s++)
                    blk[k][j][s] = iv[O][s] && (
                        (g[k].u.g_link.dv[e] && lt5(inum[O][s], g[k].u.g_link.ds[e], g[O].u.x_done)) ||
                        (g[k].u.g_link.n1 && g[k].u.g_link.i1 == e) ||
                        (g[k].u.g_link.n2 && g[k].u.g_link.i2 == e && g[O].u.x_clash &&
                         lt5(inum[O][s], g[O].u.x_snap, g[O].u.x_done)));
            end
            // the youngest write of the bit that has not landed
            any_u[k] = 0; new_s[k] = '0; new_v[k] = 0;
            for (int s = 0; s < 4; s++) if (iw[k][s] && !ild[k][s]) begin
                any_u[k] = 1; new_s[k] = 2'(s); new_v[k] = ival[k][s];
            end
            for (int i = 0; i < 2; i++) tagm[k][i] = {g[k].u.u_tag.g_tag.mem[i][15], g[k].u.u_tag.g_tag.mem[i][0]};
            case (wa[1:0])
                2'd0: w[k] = g[k].u.g_bank[0].u_bank.g_data.w[0];
                2'd1: w[k] = g[k].u.g_bank[1].u_bank.g_data.w[0];
                2'd2: w[k] = g[k].u.g_bank[2].u_bank.g_data.w[0];
                2'd3: w[k] = g[k].u.g_bank[3].u_bank.g_data.w[0];
            endcase
            fl[k]     = g[k].u.g_link.filling;
            cached[k] = tagm[k][L[0]] == {1'b1, L[1]} && g[k].u.cs != 0 && !(fl[k] && g[k].u.p_addr[4] == L[0]);
            y_ln[k]   = g[O].u.x_v && g[O].u.x_addr[WA-1:4] == L;
            y_act[k]  = g[O].u.x_v && g[O].u.x_addr == wa && g[O].u.x_be[0];
            u_act[k]  = g[k].u.u_hit && g[k].u.u_addr == wa && g[k].u.u_be[0];
        end
        function automatic logic tv_(input logic [3:0] n); return g[k].u.g_link.tv[n]; endfunction
        function automatic logic [1:0] th_(input logic [3:0] n); return g[k].u.g_link.th[n]; endfunction

        always_comb if (rst_n) begin
            // ---- the counts
            s_cnt:  assert (cnt <= 2 && bo <= 2);
            s_sent: assert (!(g[k].u.aw_sent && g[k].u.w_sent) && (!(g[k].u.aw_sent || g[k].u.w_sent) || (bo < 2 && cnt != 0)));
            s_num:  assert (g[k].u.x_in == g[k].u.x_done + 5'(cnt) + 5'(bo));
            s_aw:   assert (bo + 8'(g[k].u.aw_sent) == 8'(g[k].qn) + 8'(g[k].have_a));
            s_w:    assert (bo + 8'(g[k].u.w_sent) == 8'(g[k].qn) + 8'(g[k].have_w));
            s_ql:   assert (g[k].ql <= g[k].qn && g[k].qn <= 3'd4);
            s_awis: if (g[k].u.aw_sent) assert (g[k].aw_is == (g[k].u.wb_addr[g[k].u.wb_head] == WB));
            s_wis:  if (g[k].u.w_sent) assert (g[k].w_v == g[k].u.wb_data[g[k].u.wb_head][{wa[1:0], 5'd0}] &&
                                               g[k].w_be == g[k].u.wb_strb[g[k].u.wb_head][{wa[1:0], 2'b00}]);
            // ---- the table of the writes under way
            for (int j = 0; j < 2; j++)
                s_tab: if (iv[k][2 + j]) assert (tv_(inum[k][2 + j][3:0]) &&
                                                 th_(inum[k][2 + j][3:0]) == g[k].u.wb_addr[g[k].u.wb_head + 1'(j)][3:2]);
            for (int s = 0; s < 2; s++) begin
                s_tabw: if (iw[k][s]) assert (iln[k][s]);
                s_tabq: if (iv[k][s] && 3'(s) == g[k].qn && g[k].have_a && g[k].aw_is) assert (iln[k][s]);
            end
            // ---- turns: who writes when, and where its write is
            s_ph:   assert (!g[k].u.x_v || !phk);
            s_w1:   assert (g[k].u.g_link.w1 == g[k].u.x_v);
            s_n1:   if (g[k].u.g_link.n1) assert (g[k].u.x_v && !phk && cnt != 0 && g[k].u.g_link.i1 == g[k].u.wb_tail_last &&
                                                  g[k].u.x_addr[WA-1:2] == g[k].u.wb_addr[g[k].u.g_link.i1]);
            s_n2:   if (g[k].u.g_link.n2) assert (phk && !g[k].u.g_link.n1 && cnt != 0 &&
                                                  g[k].u.g_link.i2 == g[k].u.wb_tail_last);
            s_uph:  assert (!g[k].u.g_link.u_v || !phk);
            s_ds:   for (int j = 0; j < 2; j++) if (g[k].u.g_link.dv[g[k].u.wb_head + 1'(j)] && iv[k][2 + j])
                        assert (5'(g[k].u.g_link.ds[g[k].u.wb_head + 1'(j)] - g[O].u.x_done + 5'd1) <= under[O]);
            s_snap: if (g[k].u.g_link.n2) assert (5'(g[O].u.x_snap - g[O].u.x_done + 5'd1) <= under[O]);
            s_go:   if (g[k].u.aw_sent || g[k].u.w_sent)
                        assert (!g[k].u.g_link.dv[g[k].u.wb_head] && !(g[k].u.g_link.n1 && g[k].u.g_link.i1 == g[k].u.wb_head) &&
                                !(g[k].u.g_link.n2 && g[k].u.g_link.i2 == g[k].u.wb_head));
            // ---- the order in DDR: of two writes to line L, one waits for the other
            for (int j = 0; j < 2; j++) if (iln[k][2 + j]) begin
                for (int s = 0; s < 2; s++) o_port: if (iln[O][s]) assert (blk[k][j][s]);
                for (int i = 0; i < 2; i++) o_buf: if (iln[O][2 + i]) assert (blk[k][j][2 + i] != blk[O][i][2 + j]);
                // an entry open for more words is the younger one of all of them
                if (2'(j) == cnt - 2'd1 && !g[k].u.g_link.wb_shut && !y_ln[k])
                    for (int s = 0; s < 4; s++) o_open: if (iln[O][s]) assert (blk[k][j][s]);
                // (within a core the entries are in order: who waits for a younger one waits for the older)
            end
            // ---- the caches: a line held has the last value, or the write that brings it is on its way
            c_tag:  if (g[k].u.p_v && g[k].u.cs == 1 && !g[k].u.cap_v && g[k].u.p_addr[4] == L[0])
                        assert ({g[k].u.tg_rdata[15], g[k].u.tg_rdata[0]} == tagm[k][L[0]]);
            c_init: if (g[k].u.cs == 0) for (int i = 0; i < 2; i++) if (1'(i) < g[k].u.init_i) assert (!tagm[k][i][1]);
            c_y:    if (y_act[k]) assert (now == g[O].u.x_data[0]);
            c_u:    if (cached[k] && u_act[k]) assert (now == g[k].u.u_data[0]);
            c_w:    if (cached[k] && !y_act[k] && !u_act[k]) assert (w[k] == now);
            // ---- a miss
            f_cs:   assert (g[k].u.cs <= 4);
            f_p:    if (fl[k]) assert (g[k].u.p_v && !g[k].u.p_wr && !g[k].u.cap_v && g[k].u.p_lk);
            f_cap:  if (g[k].u.cap_v) assert (g[k].u.cs == 1 && g[k].u.p_v && !g[k].u.p_wr);
            f_dr:   if (g[k].u.cs == 3 || g[k].u.cs == 4) assert (cnt == 0 && bo == 0);
            f_r:    assert (g[k].r_on == (g[k].u.cs == 4));
            f_rn:   if (g[k].r_on) assert (g[k].r_n == g[k].u.beat && g[k].r_is == (g[k].u.p_addr[WA-1:4] == L));
            f_new:  if (g[k].u.g_link.f_new) assert (g[k].u.cs == 2 && !g[k].u.g_link.f_ok && !g[k].u.g_link.f_bad);
            f_okd:  if (g[k].u.cs == 3 || g[k].u.cs == 4) assert (!g[k].u.g_link.f_new);
            f_snp:  if (g[k].u.cs == 2 && !g[k].u.g_link.f_new && !g[k].u.g_link.f_ok)
                        assert (5'(g[k].u.g_link.f_snap - g[O].u.x_done + 5'd1) <= under[O]);
            // the other core's writes to L under way are older than the miss, or it knows
            if (fl[k] && g[k].u.p_addr[WA-1:4] == L && !g[k].u.g_link.f_bad && !y_ln[k] && !g[k].u.g_link.f_new)
                for (int s = 0; s < 4; s++) f_bad: if (iln[O][s])
                    assert (g[k].u.cs == 2 && !g[k].u.g_link.f_ok &&
                            lt5(inum[O][s], g[k].u.g_link.f_snap, g[O].u.x_done));
            if (g[k].u.cs == 4 && g[k].u.p_addr[WA-1:4] == L && !g[k].u.g_link.f_bad && !y_ln[k]) begin
                f_got:  if (g[k].r_got) assert (g[k].r_v == now);
                f_kept: if (g[k].r_n > wa[3:2]) assert (w[k] == now);
            end
            // ---- the referee
            r_on:   assert (g[k].rd_on == (g[k].u.p_v && !g[k].u.p_wr && g[k].u.p_addr == wa));
            r_now:  if (g[k].rd_on) assert (g[k].may[now]);
            r_hit:  if (g[k].rd_on && g[k].u.cs == 1 && !g[k].u.cap_v && g[k].u.hit) assert (g[k].may[g[k].u.rd_byp[0]]);
            r_cap:  if (g[k].rd_on && g[k].u.cap_v) assert (g[k].may[g[k].u.cap[0]]);
            if (g[k].rd_on && fl[k] && !g[k].u.g_link.f_new) begin
                // what may still land after the older writes have is in the referee's set
                for (int s = 0; s < 4; s++) r_new: if (iw[O][s] && !ild[O][s] && !old_(s)) assert (g[k].may[ival[O][s]]);
                r_old:  assert (g[k].may[old_v]);
                r_got:  if (g[k].u.cs == 4 && g[k].r_got && g[k].r_n <= wa[3:2]) assert (g[k].may[g[k].r_v]);
                r_beat: if (g[k].u.cs == 4 && g[k].r_n > wa[3:2]) assert (g[k].may[g[k].u.cap[0]]);
            end
        end
        // the other's slot s is older than this core's miss
        function automatic logic old_(input int s);
            return g[k].u.cs == 2 && !g[k].u.g_link.f_ok && lt5(inum[O][s], g[k].u.g_link.f_snap, g[O].u.x_done);
        endfunction
        // memory's value once the writes older than the miss have landed
        always_comb begin
            old_o = 0; old_s = '0; old_v = mem;
            for (int s = 0; s < 4; s++) if (iw[O][s] && !ild[O][s] && old_(s)) begin old_o = 1; old_s = 2'(s); end
            if (old_o) old_v = ival[O][old_s];
            if (any_u[k] && (!old_o || (new_s[k][1] && blk[k][new_s[k][0]][old_s]))) old_v = new_v[k];
        end
    end
    // ---- never are both cores' writes to one line at the memory
    always_comb if (rst_n) o_both: assert (!(iln[0][1:0] != 0 && iln[1][1:0] != 0));
    // ---- the last value: memory's, or that of the youngest write that has not landed
    always_comb if (rst_n) begin
        if (any_u == 2'b00) v_mem: assert (mem == now);
        if (any_u == 2'b01) v_0: assert (new_v[0] == now);
        if (any_u == 2'b10) v_1: assert (new_v[1] == now);
        if (any_u == 2'b11) v_b: assert ((new_s[0][1] && blk[0][new_s[0][0]][new_s[1]] ? new_v[0] : new_v[1]) == now);
    end
