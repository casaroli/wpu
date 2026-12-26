// The link between two caches (D-114, docs/r4.md §9): rtl/core/wpu_mcache.sv twice, a memory with a
// port for each that takes any time for everything, and one watched bit of memory at an address that
// the solver chooses. Any requests from both cores, any delays.
//
//   order   both cores' writes never resolve in the same cycle
//   read    a read of the watched bit gives a value the bit had since two cycles before the cache took the
//           request, and none from before a write of its own core
//   settled once nothing is under way, memory holds the last value written, and so does each cache that has
//           the line (by a read that hits)
//   sbs     as `read` for the first cycles after a write: another core sees it two cycles later
`default_nettype none
module wpu_link #(
    parameter int MEM_AW = 8, CACHE_AW = 1, WB_N = 2, LK_OUT = 2
) (
    input wire clk
);
    localparam int WA = MEM_AW - 2;
    logic rst_n = 0;
    always_ff @(posedge clk) rst_n <= 1;

    // chosen once, during reset (read_slang ignores anyconst; a register without any other input is optimized away)
    (* anyseq *) wire [WA-1:0] any_wa;
    (* anyseq *) wire any_m0;
    logic [WA-1:0] wa;                        // the watched word, and a bit of it
    logic mem0;                               // the bit at the start
    always_ff @(posedge clk) if (!rst_n) begin wa <= any_wa; mem0 <= any_m0; end
    wire [4:0] wb = 5'd0;                     // (bytes are alike: byte 0)
    (* anyseq *) wire [1:0] a_en, a_hold0, b_new;
    logic ph;
    always_ff @(posedge clk) ph <= rst_n ? !ph : 1'b0;

    typedef struct packed {
        logic v; logic [WA-1:0] addr; logic [31:0] data; logic [3:0] be;
        logic clash; logic [4:0] snap, in, done;
    } link_t;
    link_t lk [2];
    logic [1:0] acc, acc_w, res, res_w, idle;
    logic [WA-1:0] acc_a [2], res_a [2];
    logic [1:0] res_v, res_hit;                // the watched bit's value; it is written
    logic [1:0] m_v [2];                       // what the memory's port has under way
    logic mem;                                 // the watched bit in memory
    logic now, was [2];                        // the last value; the same two cycles ago but for own writes
    logic now1;                                // now, without the write of the last cycle
    logic by;                                  // who wrote last
    logic [1:0] land, land_v;

    for (genvar k = 0; k < 2; k++) begin : g
        (* anyseq *) wire [WA-1:0] any_addr, any_baddr;
        (* anyseq *) wire [31:0] any_wd, any_bd;
        (* anyseq *) wire [3:0] any_we, any_bwe;
        (* anyseq *) wire any_inv;
        // port b holds its request until it is done
        logic b_req; logic [WA-1:0] b_addr; logic [31:0] b_wd; logic [3:0] b_we; logic b_done;
        always_ff @(posedge clk)
            if (!rst_n) b_req <= 0;
            else if (b_req) begin if (b_done) b_req <= 0; end
            else if (b_new[k]) begin b_req <= 1; b_addr <= any_baddr; b_wd <= any_bd; b_we <= any_bwe; end

        logic [31:0] araddr, awaddr; logic arvalid, arready, rlast, rvalid, rready, awvalid, awready, wvalid, wready, bvalid;
        logic [127:0] rdata, wdata; logic [15:0] wstrb;
        logic a_stall; logic [31:0] rd, brd, res_d; logic [3:0] res_be; logic [15:0] err; logic drained, bready, quiet;
        wpu_mcache #(.MEM_AW(MEM_AW), .CACHE_AW(CACHE_AW), .WB_N(WB_N), .LINK(1), .LK_OUT(LK_OUT)) u (.clk, .rst_n,
            .a_en(a_en[k]), .a_lk(1'b1), .a_want(a_en[k]), .a_we(any_we), .a_addr(any_addr), .a_wdata(any_wd),
            .a_rdata(rd), .a_stall,
            .b_req, .b_lk(1'b1), .b_we, .b_addr, .b_wdata(b_wd), .b_done, .b_rdata(brd),
            .ddr_base(32'd0), .win_size(33'(1 << MEM_AW)), .inv_req(any_inv && rst_n), .idle(idle[k]), .drained, .axi_err(err),
            .link_on(1'b1), .link_ph(ph == 1'(k)), .lk_same(1'b1), .lk_off(1'b0), .lk_quiet(quiet),
            .x_v(lk[k].v), .x_addr(lk[k].addr), .x_data(lk[k].data), .x_be(lk[k].be), .x_clash(lk[k].clash),
            .x_snap(lk[k].snap), .x_in(lk[k].in), .x_done(lk[k].done),
            .y_v(lk[1-k].v), .y_addr(lk[1-k].addr), .y_data(lk[1-k].data), .y_be(lk[1-k].be), .y_clash(lk[1-k].clash),
            .y_snap(lk[1-k].snap), .y_in(lk[1-k].in), .y_done(lk[1-k].done),
            .m_araddr(araddr), .m_arvalid(arvalid), .m_arready(arready), .m_rdata(rdata), .m_rresp(2'b00),
            .m_rlast(rlast), .m_rvalid(rvalid), .m_rready(rready), .m_awaddr(awaddr), .m_awvalid(awvalid),
            .m_awready(awready), .m_wdata(wdata), .m_wstrb(wstrb), .m_wvalid(wvalid), .m_wready(wready),
            .m_bresp(2'b00), .m_bvalid(bvalid), .m_bready(bready),
            .f_acc(acc[k]), .f_acc_a(acc_a[k]), .f_acc_w(acc_w[k]), .f_res(res[k]), .f_res_a(res_a[k]),
            .f_res_w(res_w[k]), .f_res_d(res_d), .f_res_be(res_be));
        assign res_v[k] = res_d[wb];
        assign res_hit[k] = res[k] && res_a[k] == wa && (!res_w[k] || res_be[0]);

        // ---- this port of the memory. Writes: address and data in any order, up to 4 under way,
        // each lands at any time (in order: only those to the watched bit matter), then is answered
        (* anyseq *) wire any_aw, any_w, any_land, any_b, any_ar, any_r, any_take;
        (* anyseq *) wire [127:0] any_rd;
        logic have_a, have_w, aw_is, w_v, w_be;
        logic [3:0] q_is, q_v; logic [2:0] qn, ql;     // entries, of these landed; the oldest is entry 0
        assign awready = any_aw && !have_a; assign wready = any_w && !have_w;
        wire enter = have_a && have_w && qn != 3'd4;
        wire lands = any_land && ql != qn;
        assign bvalid = any_b && ql != 0;
        assign land[k] = lands && q_is[ql[1:0]]; assign land_v[k] = q_v[ql[1:0]];
        always_ff @(posedge clk) if (!rst_n) begin
            have_a <= 0; have_w <= 0; qn <= 0; ql <= 0;
        end else begin
            if (awvalid && awready) begin have_a <= 1; aw_is <= awaddr[MEM_AW-1:4] == wa[WA-1:2]; end
            else if (enter) have_a <= 0;
            if (wvalid && wready) begin have_w <= 1; w_v <= wdata[{wa[1:0], wb}]; w_be <= wstrb[{wa[1:0], 2'b00}]; end
            else if (enter) have_w <= 0;
            for (int i = 0; i < 4; i++) begin
                automatic logic [2:0] j = 3'(i) + 3'(bvalid);
                if (enter && j == qn) begin q_is[i] <= aw_is && w_be; q_v[i] <= w_v; end
                else if (j < 3'd4) begin q_is[i] <= q_is[j[1:0]]; q_v[i] <= q_v[j[1:0]]; end
            end
            qn <= qn + 3'(enter) - 3'(bvalid); ql <= ql + 3'(lands) - 3'(bvalid);
        end
        // ---- reads: the watched bit is taken from the memory at any time between address and beat
        logic r_on, r_is, r_got, r_v; logic [1:0] r_n;
        assign arready = any_ar && !r_on;
        assign rvalid = r_on && any_r && r_got; assign rlast = r_n == 2'd3;
        always_comb begin
            rdata = any_rd;
            if (r_is && r_n == wa[3:2]) rdata[{wa[1:0], wb}] = r_v;
        end
        always_ff @(posedge clk) if (!rst_n) begin r_on <= 0; r_got <= 0; end
        else begin
            if (arvalid && arready) begin r_on <= 1; r_n <= 0; r_got <= 0; r_is <= araddr[MEM_AW-1:6] == wa[WA-1:4]; end
            if (r_on && !r_got && any_take) begin r_got <= 1; r_v <= mem; end
            if (rvalid && rready) begin r_n <= r_n + 1'b1; if (rlast) r_on <= 0; end
        end

        // ---- the referee: what a read of the watched bit under way may give
        logic rd_on; logic [1:0] may;
        always_ff @(posedge clk) if (!rst_n) begin rd_on <= 0; may <= '0; end
        else begin
            if (acc[k]) begin
                rd_on <= acc_a[k] == wa && !acc_w[k];
                // now, and before the other core's write of the last cycle; this cycle's writes below
                may <= (2'b01 << now) | (2'b01 << was[k]);
            end else if (res[k]) rd_on <= 0;
            for (int j = 0; j < 2; j++) if (res_hit[j] && res_w[j]) begin
                if (j == k) may <= 2'b01 << res_v[j];
                else if (acc[k]) may <= (2'b01 << now) | (2'b01 << was[k]) | (2'b01 << res_v[j]);
                else may <= may | (2'b01 << res_v[j]);
            end
        end
        always_comb if (rst_n && rd_on && res[k]) begin
            read: assert (!res_w[k] && res_hit[k] && may[res_v[k]]);
        end
        always_ff @(posedge clk) was[k] <= !rst_n ? any_m0 : res_hit[k] && res_w[k] ? res_v[k] : now;
        assign m_v[k] = {have_a || have_w || qn != 0, r_on};
    end

    always_ff @(posedge clk) begin
        if (!rst_n) begin mem <= any_m0; now <= any_m0; end
        else begin
            if (land[0]) mem <= land_v[0];
            if (land[1]) mem <= land_v[1];
            for (int k = 0; k < 2; k++) if (res_hit[k] && res_w[k]) now <= res_v[k];
        end
    end
    always_comb if (rst_n) begin
        order: assert (!(res[0] && res_w[0] && res[1] && res_w[1]));
        if (idle == 2'b11) settled: assert (mem == now);
        // two writes to the bit are never at the memory at once from both sides, or either could win
        lands: assert (!(land[0] && land[1] && land_v[0] != land_v[1]));
    end
`ifdef LINK_INV
`include "wpu_link_inv.svh"
`endif
    // ---- the setup is not empty: a read after the other core's write to a line it held, a miss
    // while that line is written, and a write that waits for the other core's
    logic [1:0] seen;
    always_ff @(posedge clk) if (!rst_n) seen <= '0; else begin
        if (res_hit[0] && !res_w[0]) seen[0] <= 1;
        if (seen[0] && res_hit[1] && res_w[1] && res_v[1] != mem0) seen[1] <= 1;
    end
    always_comb if (rst_n) begin
        c_taken_over: cover (seen == 2'b11 && res_hit[0] && !res_w[0] && res_v[0] != mem0 && mem == mem0);
        c_both: cover (land[0] && lk[1].clash);
    end
endmodule
`default_nettype wire
