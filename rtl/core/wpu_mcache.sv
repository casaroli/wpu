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
// DDR window (second barrier, set by the manager): only [ddr_base, ddr_base +
// ddr_size) is ever addressed on the AXI master. A request outside it does not reach
// DDR (reads return zero, writes are dropped) and counts in axi_err. ddr_size resets
// to 0 in the core, so nothing reaches DDR before the manager sets the window.
`default_nettype none
module wpu_mcache #(
    parameter int MEM_AW   = 26,      // window bytes = 2**MEM_AW
    parameter int CACHE_AW = 10,      // lines
    parameter int WB_N     = 4        // write-buffer entries (16-byte beats)
) (
    input  wire                 clk,
    input  wire                 rst_n,
    // core
    input  wire                 a_en,
    input  wire                 a_want,     // a_en before the core's fence (see a_stall)
    input  wire  [3:0]          a_we,
    input  wire  [MEM_AW-3:0]   a_addr,     // word address in the window
    input  wire  [31:0]         a_wdata,
    output logic [31:0]         a_rdata,
    output logic                a_stall,
    // host port and fill engine
    input  wire                 b_req,
    input  wire  [3:0]          b_we,
    input  wire  [MEM_AW-3:0]   b_addr,
    input  wire  [31:0]         b_wdata,
    output logic                b_done,
    output logic [31:0]         b_rdata,
    // configuration and status
    input  wire  [31:0]         ddr_base,   // physical, 64-byte aligned
    input  wire  [32:0]         ddr_size,   // bytes, a multiple of 64
    input  wire                 inv_req,    // invalidate every line (pulse)
    output logic                idle,       // nothing pending, DDR current
    output logic                drained,    // every write so far is in DDR (instruction cache)
    output logic [15:0]         axi_err,    // AXI error responses and window misses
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
);
    localparam int WA   = MEM_AW - 2;                 // word address bits
    localparam int TAGW = WA - CACHE_AW - 4;          // tag bits
    localparam int IXW  = CACHE_AW + 2;               // bank index: {line, beat}

    // window: base + size must not pass 4 GiB
    wire [32:0] win_size = (34'(ddr_base) + 34'(ddr_size) <= 34'h1_0000_0000)
                           ? {ddr_size[32:6], 6'd0} : 33'd0;

    typedef enum logic [2:0] { C_INIT, C_RUN, C_DRAIN, C_AR, C_R } cst_t;
    cst_t cs;
    logic [CACHE_AW-1:0] init_i;

    // the request being resolved (taken in the previous cycle)
    logic            p_v, p_host;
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
    logic [15:0]         tg_unused;        // port B and the tag RAM's spare bits
    wire                 unused_tg = ^tg_rdata[14:TAGW];
    /* verilator lint_on UNUSEDSIGNAL */
    wpu_ram2 #(.W(16), .AW(CACHE_AW)) u_tag (.clk,
        .a_en(tg_en), .a_we({2{tg_we}}), .a_addr(tg_addr), .a_wdata(tg_wdata),
        .a_rdata(tg_rdata), .b_en(1'b0), .b_we(2'b0), .b_addr('0), .b_wdata('0),
        .b_rdata(tg_unused));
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

    wire [$clog2(WB_N)-1:0] wb_tail_last = wb_head + ($clog2(WB_N))'(wb_cnt - 1'b1);
    wire [$clog2(WB_N)-1:0] wb_tail_new  = wb_head + ($clog2(WB_N))'(wb_cnt);
    wire  [32:0] wb_off   = 33'({wb_addr[wb_head], 4'd0});
    wire         wb_inwin = wb_off < win_size;
    wire         aw_hs = m_awvalid && m_awready;
    wire         w_hs  = m_wvalid && m_wready;
    wire         wb_pop = wb_cnt != 0 &&
                          ((!wb_inwin) || ((aw_sent || aw_hs) && (w_sent || w_hs)));
    assign       drained = wb_cnt == 0 && b_out == 0;

    assign m_awaddr  = ddr_base + wb_off[31:0];
    assign m_awvalid = wb_cnt != 0 && wb_inwin && !aw_sent;
    assign m_wdata   = wb_data[wb_head];
    assign m_wstrb   = wb_strb[wb_head];
    assign m_wvalid  = wb_cnt != 0 && wb_inwin && !w_sent;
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
                    !(wb_cnt == 1 && (aw_sent || w_sent || aw_hs || w_hs));
    wire wb_room  = wb_cnt < ($clog2(WB_N)+1)'(WB_N);
    wire p_wr     = p_we != 0;
    // p is resolved in this cycle
    wire resolve  = p_v && cs == C_RUN && (cap_v || (p_wr ? (wb_merge || wb_room) : hit));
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
                tg_wdata = 16'(p_tag) | 16'h8000;
            end
        end else if (acc_a || acc_b) begin
            tg_en = 1; tg_addr = n_addr[CACHE_AW+3:4];
            bk_a_en = 1; bk_a_addr = n_addr[IXW+1:2];
        end
        // a write that hits updates its word
        if (resolve && p_wr && !cap_v && hit) begin
            bk_b_en[p_addr[1:0]] = 1; bk_b_we = p_we;
            bk_b_addr = p_addr[IXW+1:2]; bk_b_wdata = p_wdata;
        end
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
            wb_cnt <= wb_cnt + ($clog2(WB_N)+1)'(resolve && p_wr && !wb_merge)
                             - ($clog2(WB_N)+1)'(wb_pop);

            // ---- take a new request
            if (acc_a || acc_b) begin
                p_v     <= 1;
                p_host  <= acc_b;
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
                C_DRAIN: if (drained) cs <= C_AR;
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
