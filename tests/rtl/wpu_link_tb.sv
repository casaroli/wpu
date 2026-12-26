// Two data caches with the link between them (D-114, docs/r4.md §9) on one memory whose two ports
// have random delays, and a referee for every byte read. tests/rtl/test_link.py builds and runs it.
//
// The order of all linked writes is that in which they resolve. A read may give a byte any value the
// byte had from two cycles before the cache took the request (so long a write of the other core
// may travel) until the read ended; after a write of its own core not one from before it. At the end
// caches, memory and referee agree.
`default_nettype none
module wpu_link_tb;
    localparam int MEM_AW = 11, CACHE_AW = 2, WB_N = 4, WA = MEM_AW - 2;
    localparam int LINES = 1 << (MEM_AW - 6);
    int seed = 1, ops = 200000, slow = 20, slowb = 0, hot = 0, watch = -1, from = 0;   // hot: mostly atomics and writes
    logic clk = 0, rst_n = 0;
    always #5 clk = ~clk;

    typedef struct packed {
        logic v; logic [WA-1:0] addr; logic [31:0] data; logic [3:0] be;
        logic clash; logic [4:0] snap, in, done;
    } link_t;
    link_t lk [2];
    logic        a_en [2], a_stall [2], b_req [2], b_done [2], inv [2], idle [2], quiet [2];
    logic [3:0]  a_we [2], b_we [2];
    logic [WA-1:0] a_addr [2], b_addr [2];
    logic [31:0] a_wdata [2], a_rdata [2], b_wdata [2], b_rdata [2];
    logic        hold [2], off [2];
    logic        ph;
    // what each cache does in this cycle
    logic          res_w [2], res_r [2], acc_r [2], p_lk [2];
    logic [WA-1:0] res_a [2], acc_a [2];
    logic [31:0]   res_d [2], res_q [2];
    logic [3:0]    res_be [2];

    // the memory: writes land in any order that keeps those to one line in order, then are answered
    // in order; a read's beats see what has landed
    logic [31:0] mem [1 << WA];
    logic [31:0] cached [2][1 << WA];
    logic        has [2][LINES];

    function automatic int rnd(input int n); return int'($urandom_range(n - 1)); endfunction

    for (genvar k = 0; k < 2; k++) begin : g
        logic [31:0] araddr, awaddr; logic arvalid, arready, rlast, rvalid, rready, awvalid, awready, wvalid, wready, bvalid;
        logic [127:0] rdata, wdata; logic [15:0] wstrb; logic [15:0] err; logic drained, bready;
        wpu_mcache #(.MEM_AW(MEM_AW), .CACHE_AW(CACHE_AW), .WB_N(WB_N), .LINK(1)) u (.clk, .rst_n,
            .a_en(a_en[k]), .a_lk(1'b1), .a_want(a_en[k]), .a_we(a_we[k]), .a_addr(a_addr[k]), .a_wdata(a_wdata[k]),
            .a_rdata(a_rdata[k]), .a_stall(a_stall[k]),
            .b_req(b_req[k]), .b_lk(1'b1), .b_we(b_we[k]), .b_addr(b_addr[k]), .b_wdata(b_wdata[k]),
            .b_done(b_done[k]), .b_rdata(b_rdata[k]),
            .ddr_base(32'd0), .win_size(33'(1 << MEM_AW)), .inv_req(inv[k]), .idle(idle[k]), .drained, .axi_err(err),
            .link_on(1'b1), .link_ph(ph == 1'(k)), .lk_same(1'b1), .lk_off(off[k]), .lk_quiet(quiet[k]),
            .x_v(lk[k].v), .x_addr(lk[k].addr), .x_data(lk[k].data), .x_be(lk[k].be), .x_clash(lk[k].clash),
            .x_snap(lk[k].snap), .x_in(lk[k].in), .x_done(lk[k].done),
            .y_v(lk[1-k].v), .y_addr(lk[1-k].addr), .y_data(lk[1-k].data), .y_be(lk[1-k].be), .y_clash(lk[1-k].clash),
            .y_snap(lk[1-k].snap), .y_in(lk[1-k].in), .y_done(lk[1-k].done),
            .m_araddr(araddr), .m_arvalid(arvalid), .m_arready(arready), .m_rdata(rdata), .m_rresp(2'b00),
            .m_rlast(rlast), .m_rvalid(rvalid), .m_rready(rready), .m_awaddr(awaddr), .m_awvalid(awvalid),
            .m_awready(awready), .m_wdata(wdata), .m_wstrb(wstrb), .m_wvalid(wvalid), .m_wready(wready),
            .m_bresp(2'b00), .m_bvalid(bvalid), .m_bready(bready));
        assign res_w[k] = u.resolve && u.p_wr;  assign res_r[k] = u.resolve && !u.p_wr;
        assign res_a[k] = u.p_addr;             assign res_d[k] = u.p_wdata;
        assign res_be[k] = u.p_we;              assign res_q[k] = u.p_rd;
        assign acc_r[k] = u.acc_a ? a_we[k] == 0 : u.acc_b && b_we[k] == 0;
        assign acc_a[k] = u.n_addr;             assign p_lk[k] = u.p_lk;
        always_comb begin
            for (int l = 0; l < LINES; l++) has[k][l] = 0;
            for (int i = 0; i < 1 << CACHE_AW; i++) if (u.u_tag.mem[i][15]) begin
                has[k][{u.u_tag.mem[i][MEM_AW-CACHE_AW-7:0], CACHE_AW'(i)}] = 1;
                for (int w = 0; w < 16; w++) cached[k][{u.u_tag.mem[i][MEM_AW-CACHE_AW-7:0], CACHE_AW'(i), 4'(w)}] = bank(i, w);
            end
        end
        function automatic logic [31:0] bank(input int i, input int w);
            case (w % 4)
                0: return u.g_bank[0].u_bank.mem[{CACHE_AW'(i), 2'(w / 4)}];
                1: return u.g_bank[1].u_bank.mem[{CACHE_AW'(i), 2'(w / 4)}];
                2: return u.g_bank[2].u_bank.mem[{CACHE_AW'(i), 2'(w / 4)}];
                default: return u.g_bank[3].u_bank.mem[{CACHE_AW'(i), 2'(w / 4)}];
            endcase
        endfunction

        // +watch=LINE [+from=TIME]: what happens to a line, or to the cache line it goes to
        logic yv; always @(posedge clk) yv <= lk[1-k].v;
        always @(posedge clk) if (watch >= 0 && $time >= longint'(from)) begin
            automatic logic [CACHE_AW-1:0] w = CACHE_AW'(watch);
            if (u.resolve && u.p_addr[WA-1:4] == (WA-4)'(watch))
                $display("%0t core %0d %s %h be %h data %h hit %b cap %b byp %b merge %b", $time, k, u.p_wr ? "write" : "read ", u.p_addr,
                         u.p_we, u.p_wr ? u.p_wdata : u.p_rd, u.hit, u.cap_v, u.byp_v && u.byp_addr == u.p_addr, u.wb_merge);
            if (u.u_hit && u.u_addr[WA-1:4] == (WA-4)'(watch))
                $display("%0t core %0d takes %h be %h data %h", $time, k, u.u_addr, u.u_be, u.u_data);
            if (yv && !u.u_hit && u.u_addr[WA-1:4] == (WA-4)'(watch))
                $display("%0t core %0d has not %h, tag %h state %0d", $time, k, u.u_addr, u.tg_b, u.cs);
            if (u.tg_we && u.tg_addr == w && u.cs != 0) $display("%0t core %0d tag %h, filled for %h", $time, k, u.tg_wdata, u.p_addr);
            if (u.cs == 0 && u.init_i == 0) $display("%0t core %0d empties", $time, k);
        end

        // ------------------------------------------------ this port of the memory
        typedef struct { logic [31:0] a; logic [127:0] d; logic [15:0] s; logic landed; } wr_t;
        wr_t q [$]; logic [31:0] qa [$]; logic [143:0] qd [$];
        int rbeat = -1; logic [31:0] ra;
        wire [31:0] sl = k == 1 && slowb != 0 ? slowb : slow;    // this port's delay
        always @(posedge clk) if (rst_n) begin
            if (awvalid && awready) qa.push_back(awaddr);
            if (wvalid && wready) qd.push_back({wstrb, wdata});
            if (qa.size() != 0 && qd.size() != 0) begin
                wr_t n; n.a = qa.pop_front(); {n.s, n.d} = qd.pop_front(); n.landed = 0; q.push_back(n);
            end
            if (q.size() != 0 && rnd(sl) < 4) begin          // one lands
                automatic int i = rnd(q.size()); automatic logic ok = !q[i].landed;
                for (int j = 0; j < i; j++) if (!q[j].landed && q[j].a[31:6] == q[i].a[31:6]) ok = 0;
                if (ok) begin
                    for (int b = 0; b < 16; b++) if (q[i].s[b])
                        mem[{q[i].a[MEM_AW-1:4], 2'(b / 4)}][8 * (b % 4) +: 8] = q[i].d[8 * b +: 8];
                    q[i].landed = 1;
                end
            end
            bvalid <= 0;
            if (q.size() != 0 && q[0].landed && rnd(3) == 0) begin void'(q.pop_front()); bvalid <= 1; end
            awready <= rnd(3) != 0; wready <= rnd(3) != 0;
            if (arvalid && arready) begin ra <= araddr; rbeat <= 0; arready <= 0; end
            else arready <= rbeat < 0 && rnd(3) == 0;
            if (rvalid && rready) begin rvalid <= 0; rlast <= 0; rbeat <= rlast ? -1 : rbeat + 1; end
            else if (!rvalid && rbeat >= 0 && rnd(sl) < 6) begin
                for (int w = 0; w < 4; w++) rdata[32 * w +: 32] <= mem[{ra[MEM_AW-1:6], 2'(rbeat), 2'(w)}];
                rvalid <= 1; rlast <= rbeat == 3;
            end
        end else begin bvalid <= 0; awready <= 0; wready <= 0; arready <= 0; rvalid <= 0; rlast <= 0; end
    end

    // ---------------------------------------------------- the referee
    logic [31:0]  now [1 << WA], prev [2][1 << WA];   // prev[k]: without the other core's last-cycle write
    logic [255:0] may [2][4];
    int reads = 0, writes = 0, bad = 0, unsure = 0, atomics = 0;
    logic [31:0] got [2]; logic rmw [2];                // an atomic's read, its write not yet done
    always @(posedge clk) if (rst_n) begin
        // reads that end now: what they may have seen includes everything until the last cycle
        for (int k = 0; k < 2; k++) if (res_r[k]) begin
            reads++;
            for (int b = 0; b < 4; b++) begin
                if (!may[k][b][res_q[k][8 * b +: 8]]) begin
                    bad++;
                    if (bad < 10) $display("%0t core %0d read %h byte %0d: %h, now %h", $time, k, res_a[k], b,
                                           res_q[k][8 * b +: 8], now[res_a[k]][8 * b +: 8]);
                end
                if ($countones(may[k][b]) > 1) unsure++;
            end
        end
        if (res_w[0] && res_w[1]) begin bad++; $display("%0t two writes in one cycle", $time); end
        for (int k = 0; k < 2; k++) if (acc_r[k])
            for (int b = 0; b < 4; b++) begin
                may[k][b] = '0;
                may[k][b][prev[k][acc_a[k]][8 * b +: 8]] = 1;
                may[k][b][now[acc_a[k]][8 * b +: 8]] = 1;
                rd_a[k] = acc_a[k];
            end
        prev = '{now, now};
        for (int k = 0; k < 2; k++) if (res_w[k]) begin
            writes++;
            // nothing may come between an atomic's read and its write
            if (rmw[k] && res_a[k] == ca[k]) begin
                rmw[k] = 0;
                if (now[ca[k]] !== got[k]) begin
                    bad++; if (bad < 10) $display("%0t core %0d atomic on %h: read %h, was %h at its write", $time, k, ca[k], got[k], now[ca[k]]);
                end
            end
            for (int b = 0; b < 4; b++) if (res_be[k][b]) begin
                now[res_a[k]][8 * b +: 8] = res_d[k][8 * b +: 8];
                prev[k][res_a[k]][8 * b +: 8] = res_d[k][8 * b +: 8];
                for (int j = 0; j < 2; j++) if (rd_a[j] == res_a[k]) begin
                    if (j == k) may[j][b] = '0;            // its own write came before this read
                    may[j][b][res_d[k][8 * b +: 8]] = 1;
                end
            end
        end
    end
    logic [WA-1:0] rd_a [2];

    // ---------------------------------------------------- two cores
    // An address is one of a few lines that share cache lines, so that they meet.
    function automatic logic [WA-1:0] pick();
        automatic int l = rnd(4) != 0 ? rnd(3) : rnd(LINES);
        return WA'({l[MEM_AW-7:0], 4'(rnd(3) != 0 ? rnd(4) : rnd(16))});
    endfunction
    localparam logic [WA-1:0] CNT = WA'(16 * 5);           // four counters: atomics, some writes of the core port
    function automatic logic [WA-1:0] plain(); automatic logic [WA-1:0] a;
        do a = pick(); while (a[WA-1:2] == CNT[WA-1:2]); return a; endfunction
    function automatic logic [WA-1:0] any(); return rnd(12) == 0 ? CNT + WA'(rnd(4)) : plain(); endfunction
    typedef enum { GO, REQ, HOLD, W1, W2, W3, RD, GOT, WR, DONE } st_t;
    st_t st [2]; int left [2]; logic atom [2]; logic [WA-1:0] ca [2]; logic [31:0] inc [2];
    always @(posedge clk) begin
        ph <= !rst_n ? 1'b0 : !ph;
        for (int k = 0; k < 2; k++) begin
            off[k] <= hold[1-k];
            inv[k] <= 0;
            if (!rst_n) begin
                st[k] <= GO; a_en[k] <= 0; b_req[k] <= 0; hold[k] <= 0; left[k] <= ops; a_we[k] <= 0;
            end else begin
                if (b_req[k] ? b_done[k] : (left[k] > 0 && rnd(40) == 0)) begin
                    b_req[k] <= !b_req[k];
                    b_addr[k] <= plain(); b_we[k] <= rnd(2) != 0 ? 4'(1 + rnd(15)) : 4'd0; b_wdata[k] <= $urandom;
                end
                if (rnd(3000) == 0) inv[k] <= 1;
                case (st[k])
                    GO: if (left[k] > 0 && rnd(4) != 0) begin
                        left[k] <= left[k] - 1;
                        if (rnd(hot != 0 ? 3 : 12) == 0) begin ca[k] <= CNT + WA'(hot != 0 ? 0 : rnd(4)); st[k] <= HOLD; end
                        else begin
                            a_en[k] <= 1; a_addr[k] <= any(); a_wdata[k] <= $urandom;
                            a_we[k] <= rnd(5) < (hot != 0 ? 4 : 2) ? 4'(1 + rnd(15)) : 4'd0; st[k] <= REQ;
                        end
                    end
                    REQ: if (!a_stall[k]) begin
                        if (left[k] > 0 && rnd(3) != 0) begin       // the next one at once
                            left[k] <= left[k] - 1;
                            a_addr[k] <= rnd(3) == 0 ? a_addr[k] : any(); a_wdata[k] <= $urandom;
                            a_we[k] <= rnd(5) < (hot != 0 ? 4 : 2) ? 4'(1 + rnd(15)) : 4'd0;
                        end else begin a_en[k] <= 0; st[k] <= GO; end
                    end
                    // an atomic add, as the core does it
                    HOLD: if (ph == 1'(k) && !hold[1-k]) begin hold[k] <= 1; st[k] <= W1; end
                    W1: st[k] <= W2;
                    W2: begin st[k] <= RD; a_en[k] <= 1; a_we[k] <= 0; a_addr[k] <= ca[k]; end
                    RD: if (!a_stall[k]) begin a_en[k] <= 0; st[k] <= GOT; end
                    GOT: if (!a_stall[k]) begin
                        automatic logic [31:0] d = $urandom;
                        if (a_rdata[k] !== now[ca[k]]) begin
                            bad++; $display("%0t core %0d atomic read %h of %h, is %h", $time, k, a_rdata[k], ca[k], now[ca[k]]);
                        end
                        got[k] = a_rdata[k]; rmw[k] = 1;
                        a_en[k] <= 1; a_we[k] <= 4'hF; a_wdata[k] <= a_rdata[k] + d; st[k] <= WR;
                    end
                    WR: if (!a_stall[k]) begin a_en[k] <= 0; st[k] <= DONE; end
                    DONE: if (quiet[k]) begin hold[k] <= 0; st[k] <= GO; atomics++; end
                    default: st[k] <= GO;
                endcase
            end
        end
    end

    int still = 0, last = 0;
    initial begin
        void'($value$plusargs("seed=%d", seed)); void'($value$plusargs("ops=%d", ops)); void'($value$plusargs("slow=%d", slow));
        void'($value$plusargs("slowb=%d", slowb)); void'($value$plusargs("hot=%d", hot));
        void'($value$plusargs("watch=%d", watch)); void'($value$plusargs("from=%d", from));
        void'($urandom(seed));
        for (int i = 0; i < 1 << WA; i++) begin
            automatic logic [31:0] v = $urandom;
            mem[i] = v; now[i] = v;
        end
        prev = '{now, now};
        rmw = '{0, 0};
        repeat (5) @(posedge clk);
        rst_n <= 1;
        while (still < 2000) begin
            @(posedge clk);
            still = left[0] == 0 && left[1] == 0 && st[0] == GO && st[1] == GO && !b_req[0] && !b_req[1] ? still + 1 : 0;
            if ($time / 10 - last > 20000 && reads + writes != 0) begin
                automatic int t = reads + writes; last = int'($time / 10);
                if (t == total) begin bad++; $display("%0t stuck: %p", $time, st); still = 1 << 20; end
                total = t;
            end
        end
        for (int i = 0; i < 1 << WA; i++) begin
            if (mem[i] !== now[i]) begin bad++; if (bad < 20) $display("memory %h: %h, is %h", i, mem[i], now[i]); end
            for (int k = 0; k < 2; k++) if (has[k][i / 16] && cached[k][i] !== now[i]) begin
                bad++; if (bad < 20) $display("cache %0d %h: %h, is %h", k, i, cached[k][i], now[i]);
            end
        end
        $display("link: seed %0d, %0d reads (%0d bytes with a choice), %0d writes, %0d atomics, %0d bad", seed, reads, unsure, writes, atomics, bad);
        $finish;
    end
    int total = 0;
endmodule
`default_nettype wire
