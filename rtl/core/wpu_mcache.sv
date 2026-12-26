// wpu_mcache: linear memory in DDR behind a cache (R1, D-061; docs/core.md §2.4).
//
// The core sees the same port as the old block-RAM pool: 32-bit words, data in the
// cycle after the request. A hit keeps that timing. A read miss, or a write that finds
// the write buffer full, raises a_stall: the core's state machine does not advance in
// that cycle and repeats the cycle when a_stall falls (its RAM requests are reissued,
// which is harmless). A request made in a stalled cycle is not taken; it is made again.
//
// Cache: direct-mapped, 2**CACHE_AW lines of 64 bytes, physically tagged by the offset
// in the DDR window; four 32-bit data banks (one per word of a 128-bit beat). Write-
// through, no allocation on a write miss: DDR is always current once the write buffer
// has drained (`idle`), so host access and, later, sharing stay simple. A write that
// hits also updates the line; a read in the next cycle of the word just written gets
// the new bytes through a bypass.
//
// Port b (host port, fill engine): lower priority than the core; hold b_req until
// b_done. It goes through the same cache, so it is coherent with the core.
//
// The core's word is kept (a_q) until the core's next read resolves: the instruction
// cache may hold the core after this cache has answered, and the host may use port b
// meanwhile (D-067).
//
// The link (LINK, D-114, docs/r4.md §9): the cache of another core on the same DDR, whose
// writes this one takes over, so that threads of one program can run on both cores.
//   Order: with link_on every write of a core resolves in its own cycles of two (link_ph);
//     so both caches see one order of all linked writes.
//   A linked write that resolves in cycle t is on x_* in t+1, looks up the other cache's tags
//     there (port B) and replaces the bytes in t+2 if it hits: a read that the other cache takes in t+2 or
//     later sees it. The other core's own writes resolve in t+1 and t+3, so port B of the banks is free.
//   A write of the other core itself in t+1 is newer: its bytes stay.
//   A line being filled takes no bytes and is not kept if one of its words is written meanwhile.
//   DDR gets the writes to a line in the same order: the other cache answers in t+2 whether it has writes to
//     such a line under way (by a part of the line's address), and up to which one (y_snap). The entry of the
//     write buffer then waits until those are in DDR. An entry that the other core's write matched
//     takes no more words (wb_shut), so entries only ever wait for older ones.
//   A linked read miss first waits for the other core's writes that were under way when it began.
//
// DDR window (second barrier, set by the manager): only [ddr_base, ddr_base +
// win_size) is ever addressed on the AXI master. A request outside it does not reach
// DDR (reads return zero, writes are dropped) and counts in axi_err. win_size resets
// to 0 in the core, so nothing reaches DDR before the manager sets the window.
`default_nettype none
module wpu_mcache #(
    parameter int MEM_AW   = 26,      // window bytes = 2**MEM_AW
    parameter int CACHE_AW = 10,      // lines
    parameter int WB_N     = 4,       // write-buffer entries (16-byte beats)
    parameter bit LINK     = 0,       // the link to another core's cache
    parameter int LK_OUT   = 12       // with LINK: writes sent and not yet in DDR, at most (WB_N more: 16)
) (
    input  wire                 clk,
    input  wire                 rst_n,
    // core
    input  wire                 a_en,
    input  wire                 a_lk,       // of a program on both cores: linked
    input  wire                 a_want,     // a_en before the core's fence (see a_stall)
    input  wire  [3:0]          a_we,
    input  wire  [MEM_AW-3:0]   a_addr,     // word address in the window
    input  wire  [31:0]         a_wdata,
    output logic [31:0]         a_rdata,
    output logic                a_stall,
    // host port and fill engine
    input  wire                 b_req,
    input  wire                 b_lk,
    input  wire  [3:0]          b_we,
    input  wire  [MEM_AW-3:0]   b_addr,
    input  wire  [31:0]         b_wdata,
    output logic                b_done,
    output logic [31:0]         b_rdata,
    // configuration and status
    input  wire  [31:0]         ddr_base,   // physical, 64-byte aligned
    input  wire  [32:0]         win_size,   // bytes, a multiple of 64; the end is at most 4 GiB
    input  wire                 inv_req,    // invalidate every line (pulse)
    output logic                idle,       // nothing pending, DDR current
    output logic                drained,    // every write so far is in DDR (instruction cache)
    output logic [15:0]         axi_err,    // AXI error responses and window misses
    // the link (LINK): x_* to the other cache, y_* from it, all of them registers
    input  wire                 link_on,    // writes keep to this core's cycles
    input  wire                 link_ph,    // this cycle is one of them
    input  wire                 lk_same,    // the other core's writes may be this program's
    input  wire                 lk_off,     // the other core holds the link: no linked write of port a
    output logic                lk_quiet,   // every linked write has reached the other cache
    output logic                x_v,
    output logic [MEM_AW-3:0]   x_addr,
    output logic [31:0]         x_data,
    output logic [3:0]          x_be,
    output logic                x_clash,    // the answer to y_*: such a line is under way,
    output logic [4:0]          x_snap,     // it is in DDR once x_done reaches this
    output logic [4:0]          x_in,       // writes that entered the buffer (mod 32)
    output logic [4:0]          x_done,     // of these in DDR
    input  wire                 y_v,
    input  wire  [MEM_AW-3:0]   y_addr,
    input  wire  [31:0]         y_data,
    input  wire  [3:0]          y_be,
    input  wire                 y_clash,
    input  wire  [4:0]          y_snap,
    input  wire  [4:0]          y_in,
    input  wire  [4:0]          y_done,
    // AXI4 master, 128-bit
    output logic [31:0]         m_araddr,
    output logic                m_arvalid,
    input  wire                 m_arready,
    input  wire  [127:0]        m_rdata,
    input  wire  [1:0]          m_rresp,
    input  wire                 m_rlast,
    input  wire                 m_rvalid,
    output logic                m_rready,
    output logic [31:0]         m_awaddr,
    output logic                m_awvalid,
    input  wire                 m_awready,
    output logic [127:0]        m_wdata,
    output logic [15:0]         m_wstrb,
    output logic                m_wvalid,
    input  wire                 m_wready,
    input  wire  [1:0]          m_bresp,
    input  wire                 m_bvalid,
    output logic                m_bready
`ifdef WPU_LINK_FORMAL
    // formal/wpu_link.sv: a request is taken; one resolves (a write; its word)
    , output logic              f_acc, f_res
    , output logic [MEM_AW-3:0] f_acc_a, f_res_a
    , output logic              f_acc_w, f_res_w
    , output logic [31:0]       f_res_d
    , output logic [3:0]        f_res_be
`endif
);
    localparam int WA   = MEM_AW - 2;                 // word address bits
    localparam int TAGW = WA - CACHE_AW - 4;          // tag bits
    localparam int IXW  = CACHE_AW + 2;               // bank index: {line, beat}

    typedef enum logic [2:0] { C_INIT, C_RUN, C_DRAIN, C_AR, C_R } cst_t;
    cst_t cs;
    logic [CACHE_AW-1:0] init_i;

    // the request being resolved (taken in the previous cycle)
    logic            p_v, p_host, p_lk;
    logic [3:0]      p_we;
    logic [WA-1:0]   p_addr;
    logic [31:0]     p_wdata;
    logic            cap_v;                // p resolves with cap (after a line fill)
    logic            inv_pend;             // invalidate requested, not yet started
    logic [31:0]     cap;
    logic [1:0]      beat;
    // bypass: the word written by a hit in the previous cycle
    logic            byp_v;
    logic [WA-1:0]   byp_addr;
    logic [31:0]     byp_d;
    logic [3:0]      byp_be;

    // ---------------------------------------------------------------- RAMs
    // tags: {valid, tag}, port A only
    logic                tg_en, tg_we;
    logic [CACHE_AW-1:0] tg_addr;
    logic [15:0]         tg_wdata, tg_rdata;
    /* verilator lint_off UNUSEDSIGNAL */
    logic [15:0]         tg_b;             // port B: the other core's writes
    wire                 unused_tg = ^{tg_rdata[14:TAGW], tg_b, y_v, y_addr, y_data, y_be, y_clash, y_snap,
                                       y_in, y_done, link_on, link_ph, lk_same, lk_off, a_lk, b_lk};
    /* verilator lint_on UNUSEDSIGNAL */
    wpu_ram2 #(.W(16), .AW(CACHE_AW)) u_tag (.clk,
        .a_en(tg_en), .a_we({2{tg_we}}), .a_addr(tg_addr), .a_wdata(tg_wdata),
        .a_rdata(tg_rdata), .b_en(LINK && y_v), .b_we(2'b0), .b_addr(y_addr[CACHE_AW+3:4]), .b_wdata('0),
        .b_rdata(tg_b));
    // data banks: port A reads requests and writes line fills, port B writes hits
    logic            bk_a_en;
    logic [3:0]      bk_a_we;
    logic [IXW-1:0]  bk_a_addr;
    logic [127:0]    bk_a_wdata;
    logic [31:0]     bk_rdata [4];
    logic [3:0]      bk_b_en;
    logic [3:0]      bk_b_we;
    logic [IXW-1:0]  bk_b_addr;
    logic [31:0]     bk_b_wdata;
    for (genvar k = 0; k < 4; k++) begin : g_bank
        logic [31:0] unused_b;
        wpu_ram2 #(.W(32), .AW(IXW)) u_bank (.clk,
            .a_en(bk_a_en), .a_we({4{bk_a_we[k]}}), .a_addr(bk_a_addr),
            .a_wdata(bk_a_wdata[32*k +: 32]), .a_rdata(bk_rdata[k]),
            .b_en(bk_b_en[k]), .b_we(bk_b_we), .b_addr(bk_b_addr), .b_wdata(bk_b_wdata),
            .b_rdata(unused_b));
    end

    // ---------------------------------------------------------------- write buffer
    logic [WA-3:0]   wb_addr [WB_N];       // beat address (16 bytes)
    logic [127:0]    wb_data [WB_N];
    logic [15:0]     wb_strb [WB_N];
    logic [$clog2(WB_N):0] wb_cnt;
    logic [$clog2(WB_N)-1:0] wb_head;
    logic            aw_sent, w_sent;
    logic [7:0]      b_out;                // writes sent, response not yet back
    logic            lk_send;              // the link lets the head go
    logic            lk_shut;              // nor may p join the last entry
    logic            lk_wr;                // p, a write, may resolve
    logic            lk_rd;                // a miss may read DDR
    logic            lk_keep;              // and its line is kept
    logic            u_hit;                // the other core's write replaces bytes in this cycle
    logic [WA-1:0]   u_addr;
    logic [31:0]     u_data;
    logic [3:0]      u_be;                 // without the bytes that this core wrote since

    wire [$clog2(WB_N)-1:0] wb_tail_last = wb_head + ($clog2(WB_N))'(wb_cnt - 1'b1);
    wire [$clog2(WB_N)-1:0] wb_tail_new  = wb_head + ($clog2(WB_N))'(wb_cnt);
    wire  [32:0] wb_off   = 33'({wb_addr[wb_head], 4'd0});
    wire         wb_inwin = wb_off < win_size;
    wire         aw_hs = m_awvalid && m_awready;
    wire         w_hs  = m_wvalid && m_wready;
    wire         wb_pop = wb_cnt != 0 &&
                          (!wb_inwin ? lk_send && (!LINK || b_out == 0)
                                     : (aw_sent || aw_hs) && (w_sent || w_hs));
    assign       drained = wb_cnt == 0 && b_out == 0;

    assign m_awaddr  = ddr_base + wb_off[31:0];
    assign m_awvalid = wb_cnt != 0 && wb_inwin && !aw_sent && lk_send;
    assign m_wdata   = wb_data[wb_head];
    assign m_wstrb   = wb_strb[wb_head];
    assign m_wvalid  = wb_cnt != 0 && wb_inwin && !w_sent && lk_send;
    assign m_bready  = 1'b1;

    // ---------------------------------------------------------------- resolve p
    wire [TAGW-1:0]      p_tag  = p_addr[WA-1:CACHE_AW+4];
    wire [CACHE_AW-1:0]  p_line = p_addr[CACHE_AW+3:4];
    wire                 hit    = tg_rdata[15] && tg_rdata[TAGW-1:0] == p_tag;
    wire [31:0]          bk_out = bk_rdata[p_addr[1:0]];
    wire [31:0]          rd_byp;
    for (genvar k = 0; k < 4; k++) begin : g_byp
        assign rd_byp[8*k +: 8] = (byp_v && byp_addr == p_addr && byp_be[k])
                                  ? byp_d[8*k +: 8] : bk_out[8*k +: 8];
    end
    // merge into the last buffered beat when it is not being sent
    wire wb_merge = wb_cnt != 0 && wb_addr[wb_tail_last] == p_addr[WA-1:2] &&
                    !(wb_cnt == 1 && (aw_sent || w_sent || aw_hs || w_hs)) && !lk_shut;
    wire wb_room  = wb_cnt < ($clog2(WB_N)+1)'(WB_N);
    wire p_wr     = p_we != 0;
    // p is resolved in this cycle
    wire resolve  = p_v && cs == C_RUN && (cap_v || (p_wr ? (wb_merge || wb_room) && lk_wr : hit));
    wire run_free = cs == C_RUN && (!p_v || resolve) && !inv_pend;
    wire acc_a    = run_free && a_en;
    logic b_taken;                          // the host's request is in flight
    wire acc_b    = run_free && !a_en && b_req && !b_taken;
    wire [WA-1:0] n_addr = acc_a ? a_addr : b_addr;

    // Whether the core must wait does not ask the fence's bounds check, only whether the
    // cache takes a request now: every enable in the core waits for a_stall, and the check
    // is the end of its longest path. A request that the fence blocks (never in a correct
    // core) may wait, but is not taken.
    assign a_stall = (p_v && !p_host && !resolve) || (a_want && !run_free);
    wire [31:0] p_rd = cap_v ? cap : rd_byp;
    logic [31:0] a_q;                       // the core's last word
    wire a_res = resolve && !p_host && !p_wr;
    assign a_rdata = a_res ? p_rd : a_q;
    assign b_rdata = p_rd;
    assign b_done  = resolve && p_host;
    // (not while an invalidate is asked for or waits to start: VERSION 11's switch
    // waits for idle after asking)
    assign idle    = cs == C_RUN && !p_v && drained && !b_taken && !inv_pend && !inv_req;

    // line fill: AXI read of the 64-byte line of p
    wire [32:0] ar_off = 33'({p_addr[WA-1:4], 6'd0});
    wire        ar_in  = ar_off < win_size;
    assign m_araddr  = ddr_base + ar_off[31:0];
    assign m_arvalid = cs == C_AR && ar_in;
    assign m_rready  = cs == C_R;

    // ---------------------------------------------------------------- RAM ports
    always_comb begin
        tg_en = 0; tg_we = 0; tg_addr = '0; tg_wdata = '0;
        bk_a_en = 0; bk_a_we = '0; bk_a_addr = '0; bk_a_wdata = '0;
        bk_b_en = '0; bk_b_we = '0; bk_b_addr = '0; bk_b_wdata = '0;
        if (cs == C_INIT) begin
            tg_en = 1; tg_we = 1; tg_addr = init_i;
        end else if (cs == C_R) begin
            bk_a_en = m_rvalid; bk_a_we = 4'hF; bk_a_addr = {p_line, beat};
            bk_a_wdata = m_rdata;
            if (m_rvalid && m_rlast) begin
                tg_en = 1; tg_we = 1; tg_addr = p_line;
                tg_wdata = 16'(p_tag) | {lk_keep, 15'd0};
            end
        end else if (acc_a || acc_b) begin
            tg_en = 1; tg_addr = n_addr[CACHE_AW+3:4];
            bk_a_en = 1; bk_a_addr = n_addr[IXW+1:2];
        end
        // a write that hits updates its word
        if (resolve && p_wr && !cap_v && hit) begin
            bk_b_en[p_addr[1:0]] = 1; bk_b_we = p_we;
            bk_b_addr = p_addr[IXW+1:2]; bk_b_wdata = p_wdata;
        end else if (u_hit) begin
            bk_b_en[u_addr[1:0]] = 1; bk_b_we = u_be;
            bk_b_addr = u_addr[IXW+1:2]; bk_b_wdata = u_data;
        end
    end

    // ---------------------------------------------------------------- the link
    if (LINK) begin : g_link
        localparam int HW = (WA - 4 > 8) ? 8 : WA - 4;  // of a line's address, to compare
        // writes under way, by the low bits of their number: in the buffer or sent
        logic          tv [16];
        logic [HW-1:0] th [16];
        // for each entry of the buffer: the other core's writes it waits for
        logic          dv [WB_N];
        logic [4:0]    ds [WB_N];
        // new entries whose answer is not here yet: made one and two cycles ago
        logic                    n1, n2;
        logic [$clog2(WB_N)-1:0] i1, i2;
        logic          w1;                      // a linked write resolved in the last cycle
        logic          wb_shut;                 // the last entry takes no more words
        logic          u_v;                     // the other core's write, in the banks' cycle
        logic [3:0]    u_all;                   // its bytes
        logic          u_own;                   // to the word of p, which may have resolved after it
        logic          f_new, f_bad;            // a miss: its first cycle; its line was written
        logic          f_ok;                    // the other core's writes before it are in DDR
        logic [4:0]    f_snap;
        wire           enter = resolve && p_wr && !wb_merge;
        wire           done  = m_bvalid || (wb_pop && !wb_inwin);
        wire [HW-1:0]  p_h   = p_addr[4 +: HW];
        wire [HW-1:0]  y_h   = y_addr[4 +: HW];
        wire           y_mine = y_v && lk_same;
        logic          clash;
        always_comb begin
            clash = 0;
            for (int i = 0; i < 16; i++) if (tv[i] && th[i] == y_h) clash = 1;
        end
        wire filling = cs == C_DRAIN || cs == C_AR || cs == C_R;
        wire y_line  = y_addr[CACHE_AW+3:4] == p_line;
        wire y_fill  = y_v && filling && y_line && y_addr[WA-1:CACHE_AW+4] == p_tag;
        // Is write `want` in DDR? At most 16 are under way, so this is right in every cycle until it
        // first says yes; whoever asks remembers that.
        function automatic logic reached(input logic [4:0] n, input logic [4:0] want);
            logic [4:0] d;
            d = n - want;
            return !d[4];
        endfunction
        assign lk_wr   = !link_on || (link_ph && !(p_lk && lk_off && !p_host));
        assign lk_shut = wb_shut || (y_mine && y_h == p_h);
        assign lk_send = !(n1 && i1 == wb_head) && !(n2 && i2 == wb_head) &&
                         !dv[wb_head] && (aw_sent || w_sent || b_out < 8'(LK_OUT));
        assign lk_rd   = !p_lk || !lk_same || f_ok;
        assign lk_keep = !(f_bad || y_fill);
        assign lk_quiet = !(p_v && p_lk && p_wr) && !w1;
        // a write of this core in the last cycle is newer (if it hit: byp has it)
        assign u_be    = u_own && byp_v ? u_all & ~byp_be : u_all;
        assign u_hit   = u_v && tg_b[15] && tg_b[TAGW-1:0] == u_addr[WA-1:CACHE_AW+4];
        always_ff @(posedge clk) begin
            x_v    <= resolve && p_wr && p_lk && link_on;
            x_addr <= p_addr; x_data <= p_wdata; x_be <= p_we;
            w1     <= resolve && p_wr && p_lk && link_on;
            n1 <= enter && p_lk && link_on; i1 <= wb_tail_new;
            n2 <= n1;                       i2 <= i1;
            // the answer to y_*
            x_clash <= y_mine && clash;
            x_snap  <= x_in;
            // y_* into the banks: not into a line being filled or emptied
            u_v    <= y_v && cs != C_INIT && !(filling && y_line);
            u_addr <= y_addr; u_data <= y_data; u_all <= y_be;
            u_own  <= p_addr == y_addr;
            for (int i = 0; i < WB_N; i++) if (reached(y_done, ds[i])) dv[i] <= 0;
            if (enter) begin
                x_in <= x_in + 1'b1;
                tv[x_in[3:0]] <= 1; th[x_in[3:0]] <= p_h;
                dv[wb_tail_new] <= 0;
            end
            if (done) begin x_done <= x_done + 1'b1; tv[x_done[3:0]] <= 0; end
            if (n2 && y_clash) begin dv[i2] <= 1; ds[i2] <= y_snap; end
            if (enter) wb_shut <= 0;
            else if (y_mine && wb_cnt != 0 && wb_addr[wb_tail_last][2 +: HW] == y_h) wb_shut <= 1;
            // a miss
            f_new <= cs == C_RUN && p_v && !resolve && !p_wr;
            if (f_new) f_snap <= y_in;
            f_ok <= !f_new && filling && (f_ok || reached(y_done, f_snap));
            if (cs == C_RUN) f_bad <= 0;
            else if (y_fill) f_bad <= 1;
            if (!rst_n) begin
                x_v <= 0; w1 <= 0; n1 <= 0; n2 <= 0; x_clash <= 0; u_v <= 0; wb_shut <= 0;
                x_in <= '0; x_done <= '0; f_new <= 0; f_bad <= 0; f_ok <= 0;
                for (int i = 0; i < 16; i++) tv[i] <= 0;
                for (int i = 0; i < WB_N; i++) dv[i] <= 0;
            end
        end
    end else begin : g_link
        assign {lk_send, lk_shut, lk_wr, lk_rd, lk_keep, lk_quiet} = 6'b101111;
        assign {u_hit, u_addr, u_data, u_be} = '0;
        assign {x_v, x_addr, x_data, x_be, x_clash, x_snap, x_in, x_done} = '0;
    end

    // ---------------------------------------------------------------- sequential
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            cs <= C_INIT; init_i <= '0;
            p_v <= 0; cap_v <= 0; byp_v <= 0; b_taken <= 0; inv_pend <= 0;
            wb_cnt <= '0; wb_head <= '0; aw_sent <= 0; w_sent <= 0; b_out <= '0;
            axi_err <= '0;
        end else begin
            byp_v <= 0;
            if (inv_req) inv_pend <= 1;
            // ---- write buffer: send the head, count responses
            if (wb_pop) begin
                wb_head <= wb_head + 1'b1;
                aw_sent <= 0; w_sent <= 0;
                if (!wb_inwin) axi_err <= axi_err + 1'b1;
            end else begin
                if (aw_hs) aw_sent <= 1;
                if (w_hs)  w_sent  <= 1;
            end
            b_out <= b_out + 8'(wb_pop && wb_inwin) - 8'(m_bvalid);
            if (m_bvalid && m_bresp != 2'b00) axi_err <= axi_err + 1'b1;

            // ---- resolve p
            if (a_res) a_q <= p_rd;
            if (resolve) begin
                p_v   <= 0;
                cap_v <= 0;
                if (p_host) b_taken <= 0;
                if (p_wr) begin
                    logic [15:0]  s;
                    logic [127:0] dd;
                    s  = 16'(p_we) << {p_addr[1:0], 2'b00};
                    dd = 128'(p_wdata) << {p_addr[1:0], 5'b00000};
                    if (wb_merge) begin
                        for (int k = 0; k < 16; k++)
                            if (s[k]) wb_data[wb_tail_last][8*k +: 8] <= dd[8*k +: 8];
                        wb_strb[wb_tail_last] <= wb_strb[wb_tail_last] | s;
                    end else begin
                        wb_addr[wb_tail_new] <= p_addr[WA-1:2];
                        wb_data[wb_tail_new] <= dd;
                        wb_strb[wb_tail_new] <= s;
                    end
                    if (hit && !cap_v) begin
                        byp_v <= 1; byp_addr <= p_addr; byp_d <= p_wdata; byp_be <= p_we;
                    end
                end
            end
            if (u_hit) begin                // (never with a write of this core's own)
                byp_v <= 1; byp_addr <= u_addr; byp_d <= u_data; byp_be <= u_be;
            end
            wb_cnt <= wb_cnt + ($clog2(WB_N)+1)'(resolve && p_wr && !wb_merge)
                             - ($clog2(WB_N)+1)'(wb_pop);

            // ---- take a new request
            if (acc_a || acc_b) begin
                p_v     <= 1;
                p_host  <= acc_b;
                p_lk    <= acc_a ? a_lk : b_lk;
                p_we    <= acc_a ? a_we : b_we;
                p_addr  <= n_addr;
                p_wdata <= acc_a ? a_wdata : b_wdata;
                if (acc_b) b_taken <= 1;
            end

            // ---- states
            case (cs)
                C_INIT: begin
                    init_i <= init_i + 1'b1;
                    if (init_i == '1) cs <= C_RUN;
                end
                C_RUN: begin
                    if (p_v && !resolve && !p_wr) cs <= C_DRAIN;      // read miss
                    else if (inv_pend && !p_v) begin
                        init_i <= '0; inv_pend <= 0; cs <= C_INIT;
                    end
                end
                // a read miss waits until every buffered write is in DDR
                C_DRAIN: if (drained && lk_rd) cs <= C_AR;
                C_AR: begin
                    if (!ar_in) begin                   // outside the window: zero
                        cap <= '0; cap_v <= 1; cs <= C_RUN;
                        axi_err <= axi_err + 1'b1;
                    end else if (m_arready) begin
                        beat <= '0; cs <= C_R;
                    end
                end
                C_R: if (m_rvalid) begin
                    if (beat == p_addr[3:2]) cap <= m_rdata[32 * p_addr[1:0] +: 32];
                    if (m_rresp != 2'b00) axi_err <= axi_err + 1'b1;
                    beat <= beat + 1'b1;
                    if (m_rlast) begin cap_v <= 1; cs <= C_RUN; end
                end
                default: cs <= C_INIT;
            endcase
        end
    end

`ifdef WPU_LINK_FORMAL
    assign {f_acc, f_acc_a, f_acc_w} = {acc_a || acc_b, n_addr, acc_a ? a_we != 0 : b_we != 0};
    assign {f_res, f_res_a, f_res_w, f_res_be} = {resolve, p_addr, p_wr, p_we};
    assign f_res_d = p_wr ? p_wdata : p_rd;
`endif

`ifdef FORMAL
    // the AXI master addresses only the window (whole lines and beats inside it)
    always_comb begin
        if (rst_n && m_arvalid) begin
            p_axi_ar: assert (34'(m_araddr) >= 34'(ddr_base) &&
                              34'(m_araddr) + 34'd64 <= 34'(ddr_base) + 34'(win_size));
        end
        if (rst_n && (m_awvalid || m_wvalid)) begin
            p_axi_w: assert (34'(m_awaddr) >= 34'(ddr_base) &&
                             34'(m_awaddr) + 34'd16 <= 34'(ddr_base) + 34'(win_size));
        end
    end
`endif
endmodule
`default_nettype wire
