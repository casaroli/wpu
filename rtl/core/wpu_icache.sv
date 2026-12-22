// wpu_icache: code in DDR behind an instruction cache (R1, D-067; docs/core.md §1.1).
//
// The code area is the top 2**CODE_AW bytes of the DDR window (offsets [code_off,
// code_off + 2**CODE_AW); the core sets code_off from DDR_SIZE); the core addresses code by its offset in the
// area, as it addressed the old block-RAM code pool. The core's port is the pool's:
// a fetch reads the word at addr and, with en1, the next one; both arrive in the cycle
// after the request.
//
// Cache: direct-mapped, 2**IC_AW lines of 64 bytes, read-only, physically tagged by
// the line's place in the code area. Two banks of 32-bit words, even and odd, each with
// its own copy of the tags, so the two words of a fetch may come from two lines (the
// last word of one, the first of the next). A fill writes the whole line into both.
//
// Timing (as wpu_mcache): a request is taken in cycle t and checked in t+1. On a hit
// the words are there in t+1. On a miss `stall` is raised in t+1 and stays up until the
// line(s) are in and read again; the core repeats t+1 meanwhile. `stall` is also up
// while the cache invalidates, whether or not the core fetches. The outputs keep their
// value until the next request is taken: requests are taken only when `hold` (the other
// cache holds the core) is low, so the core always finds the words it fetched.
//
// A fill reads only after `drained` (the data cache's write buffer is empty and every
// write is answered), so code the host has just written through the data cache is in
// DDR before it is read here. Invalidation: `inv_all` (pulse) walks every line;
// `inv_req`/`inv_ack` invalidates one line, never while a fill is in flight (a fill
// could otherwise bring the old words back after the invalidation).
//
// DDR window (second barrier): the AXI master addresses only [ddr_base, ddr_base +
// ddr_size). A line outside it reads as zeros and counts in axi_err.
`default_nettype none
module wpu_icache #(
    parameter int CODE_AW = 23,     // code area bytes = 2**CODE_AW
    parameter int MEM_AW  = 26,     // DDR window bytes = 2**MEM_AW
    parameter int IC_AW   = 10      // lines
) (
    input  wire                  clk,
    input  wire                  rst_n,
    // core
    input  wire                  en0,        // word addr (in range: checked by the core)
    input  wire                  en1,        // and word addr + 1
    input  wire                  hold,       // the core is held by someone else: take nothing
    input  wire  [CODE_AW-3:0]   addr,       // word address in the code area
    output logic [63:0]          rdata,      // {word addr + 1, word addr}
    output logic                 stall,
    // coherence
    input  wire                  drained,    // data cache: every write is in DDR
    input  wire                  inv_all,    // invalidate every line (pulse)
    input  wire                  inv_req,    // invalidate one line: hold until inv_ack
    input  wire  [CODE_AW-7:0]   inv_line,   // line number in the code area
    output logic                 inv_ack,
    // window and status
    input  wire  [31:0]          ddr_base,
    input  wire  [32:0]          ddr_size,
    input  wire  [32:0]          code_off,   // the code area's offset in the window
    output logic                 idle,
    output logic [15:0]          axi_err,
    output logic [31:0]          fills,      // lines read from DDR
    // AXI4 read master, 128-bit (through the core's read arbiter)
    output logic [31:0]          m_araddr,
    output logic                 m_arvalid,
    input  wire                  m_arready,
    input  wire  [127:0]         m_rdata,
    input  wire  [1:0]           m_rresp,
    input  wire                  m_rlast,
    input  wire                  m_rvalid,
    output logic                 m_rready
);
    localparam int WA   = CODE_AW - 2;            // word address bits
    localparam int LW   = CODE_AW - 6;            // line address bits
    localparam int TAGW = LW - IC_AW;             // tag bits
    localparam int IXW  = IC_AW + 3;              // bank index: {line, pair}

    if (TAGW < 1 || TAGW > 15 || CODE_AW > MEM_AW) begin : g_bad_params
        $error("wpu_icache: need 1 <= CODE_AW - 6 - IC_AW <= 15 and CODE_AW <= MEM_AW");
    end

    wire [32:0] win_size = (34'(ddr_base) + 34'(ddr_size) <= 34'h1_0000_0000)
                           ? {ddr_size[32:6], 6'd0} : 33'd0;

    typedef enum logic [2:0] { C_INIT, C_RUN, C_DRAIN, C_AR, C_R, C_LOOK } cst_t;
    cst_t cs;
    logic [IC_AW-1:0] init_i;
    logic             inv_all_p;          // invalidate everything, not yet started

    // the request being checked (taken in the previous cycle, or read again after a fill)
    logic             p_v, p_sw;          // p_sw: word 0 is odd (it sits in the odd bank)
    logic             p_ene, p_eno;
    logic [WA-1:0]    p_we, p_wo;         // the even and the odd word

    // ---------------------------------------------------------------- RAMs
    // port A: lookups; port B: fills and invalidations
    logic [IXW-1:0]   rd_ie, rd_io;       // bank index of the even and odd word
    logic [IC_AW-1:0] rd_le, rd_lo;
    logic             rd_en;
    logic             tw_en;
    logic [IC_AW-1:0] tw_line;
    logic [15:0]      tw_data;
    logic [15:0]      tg_e, tg_o;
    logic             dw_en;
    logic [IXW-1:0]   dw_ix;
    logic [31:0]      dw_e, dw_o;
    logic [31:0]      d_e, d_o;
    /* verilator lint_off UNUSEDSIGNAL */
    logic [15:0]      tb_e, tb_o;
    logic [31:0]      db_e, db_o;
    /* verilator lint_on UNUSEDSIGNAL */
    wpu_ram2 #(.W(16), .AW(IC_AW)) u_tag_e (.clk,
        .a_en(rd_en), .a_we(2'b0), .a_addr(rd_le), .a_wdata(16'b0), .a_rdata(tg_e),
        .b_en(tw_en), .b_we(2'b11), .b_addr(tw_line), .b_wdata(tw_data), .b_rdata(tb_e));
    wpu_ram2 #(.W(16), .AW(IC_AW)) u_tag_o (.clk,
        .a_en(rd_en), .a_we(2'b0), .a_addr(rd_lo), .a_wdata(16'b0), .a_rdata(tg_o),
        .b_en(tw_en), .b_we(2'b11), .b_addr(tw_line), .b_wdata(tw_data), .b_rdata(tb_o));
    wpu_ram2 #(.W(32), .AW(IXW)) u_even (.clk,
        .a_en(rd_en), .a_we(4'b0), .a_addr(rd_ie), .a_wdata(32'b0), .a_rdata(d_e),
        .b_en(dw_en), .b_we(4'hF), .b_addr(dw_ix), .b_wdata(dw_e), .b_rdata(db_e));
    wpu_ram2 #(.W(32), .AW(IXW)) u_odd (.clk,
        .a_en(rd_en), .a_we(4'b0), .a_addr(rd_io), .a_wdata(32'b0), .a_rdata(d_o),
        .b_en(dw_en), .b_we(4'hF), .b_addr(dw_ix), .b_wdata(dw_o), .b_rdata(db_o));

    // ---------------------------------------------------------------- check p
    /* verilator lint_off UNUSEDSIGNAL */
    wire unused_bits = ^tg_e[14:0] ^ ^tg_o[14:0] ^ ^inv_line;
    function automatic logic [TAGW-1:0] tag_of(input logic [WA-1:0] w);
        return w[WA-1:IC_AW+4];
    endfunction
    function automatic logic [IC_AW-1:0] line_of(input logic [WA-1:0] w);
        return w[IC_AW+3:4];
    endfunction
    function automatic logic [IXW-1:0] ix_of(input logic [WA-1:0] w);
        return w[IXW:1];
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */
    wire hit_e = !p_ene || (tg_e[15] && tg_e[TAGW-1:0] == tag_of(p_we));
    wire hit_o = !p_eno || (tg_o[15] && tg_o[TAGW-1:0] == tag_of(p_wo));
    wire check  = p_v && cs == C_RUN;
    wire resolve = check && hit_e && hit_o;
    wire miss    = check && !(hit_e && hit_o);

    // one-line invalidation: only between fills, and it blocks lookups in its cycle
    assign inv_ack = inv_req && (cs == C_RUN || cs == C_INIT);
    wire inv_one = inv_ack && cs == C_RUN;
    wire blocked = cs != C_RUN || inv_all_p || inv_one;
    wire want    = en0 || en1;
    wire take    = want && !hold && !blocked && (!p_v || resolve);
    // not gated by want: the fetch address comes late in the cycle (branches on the top
    // of the stack), and stall gates every other enable. Outside a miss the cache is
    // blocked only while it invalidates (reset, inv_all, one cycle per host code write).
    assign stall = (p_v && !resolve) || blocked;
    assign rdata = p_sw ? {d_e, d_o} : {d_o, d_e};
    assign idle  = cs == C_RUN && !p_v && !inv_all_p && !inv_all;

    // the request as banks see it: the even and the odd word
    wire [WA-1:0] a1  = addr + 1'b1;
    wire [WA-1:0] n_we = addr[0] ? a1 : addr;
    wire [WA-1:0] n_wo = addr[0] ? addr : a1;
    wire          n_ene = addr[0] ? en1 : en0;
    wire          n_eno = addr[0] ? en0 : en1;

    // ---------------------------------------------------------------- fill
    logic [LW-1:0]  f_line;             // the line being filled
    logic [1:0]     beat;
    logic           bv, half;           // a beat is buffered; writing its second half
    logic [127:0]   bd;
    logic           blast;
    wire  [32:0] ar_off = code_off + 33'({f_line, 6'd0});
    wire         ar_in  = ar_off + 33'd64 <= win_size;
    assign m_araddr  = ddr_base + ar_off[31:0];
    assign m_arvalid = cs == C_AR && ar_in;
    assign m_rready  = cs == C_R && !bv && ar_in;
    wire         r_take = cs == C_R && !bv && (ar_in ? m_rvalid : 1'b1);
    wire [127:0] r_data = ar_in ? m_rdata : 128'd0;
    wire         r_last = ar_in ? m_rlast : beat == 2'd3;

    always_comb begin
        rd_en = 0; rd_ie = ix_of(n_we); rd_io = ix_of(n_wo);
        rd_le = line_of(n_we); rd_lo = line_of(n_wo);
        if (take) rd_en = 1;
        else if (cs == C_LOOK) begin
            rd_en = 1; rd_ie = ix_of(p_we); rd_io = ix_of(p_wo);
            rd_le = line_of(p_we); rd_lo = line_of(p_wo);
        end
        tw_en = 0; tw_line = '0; tw_data = '0;
        dw_en = 0; dw_ix = '0; dw_e = '0; dw_o = '0;
        if (cs == C_INIT) begin
            tw_en = 1; tw_line = init_i;
        end else if (inv_one) begin
            tw_en = 1; tw_line = inv_line[IC_AW-1:0];
        end else if (cs == C_R && bv) begin
            // a beat holds words 4j..4j+3: pair 2j (half 0) and pair 2j+1 (half 1)
            dw_en = 1; dw_ix = {f_line[IC_AW-1:0], beat, half};
            dw_e = half ? bd[95:64] : bd[31:0];
            dw_o = half ? bd[127:96] : bd[63:32];
            if (half && blast) begin
                tw_en = 1; tw_line = f_line[IC_AW-1:0];
                tw_data = 16'(f_line[LW-1:IC_AW]) | 16'h8000;
            end
        end
    end

    // ---------------------------------------------------------------- sequential
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            cs <= C_INIT; init_i <= '0; inv_all_p <= 0;
            p_v <= 0; p_sw <= 0; bv <= 0; half <= 0;
            axi_err <= '0; fills <= '0;
        end else begin
            if (inv_all) inv_all_p <= 1;
            if (resolve) p_v <= 0;
            if (take) begin
                p_v <= 1; p_sw <= addr[0];
                p_ene <= n_ene; p_eno <= n_eno; p_we <= n_we; p_wo <= n_wo;
            end
            case (cs)
                C_INIT: begin
                    init_i <= init_i + 1'b1;
                    if (init_i == '1) cs <= C_RUN;
                end
                C_RUN: begin
                    if (miss) begin
                        f_line <= (p_ene && !hit_e) ? p_we[WA-1:4] : p_wo[WA-1:4];
                        cs <= C_DRAIN;
                    end else if (inv_all_p && !p_v) begin
                        init_i <= '0; inv_all_p <= 0; cs <= C_INIT;
                    end
                end
                C_DRAIN: if (drained) cs <= C_AR;
                C_AR: begin
                    if (!ar_in) axi_err <= axi_err + 1'b1;
                    if (!ar_in || m_arready) begin
                        beat <= '0; bv <= 0; half <= 0; cs <= C_R;
                    end
                end
                C_R: begin
                    if (r_take) begin
                        bd <= r_data; blast <= r_last; bv <= 1;
                        if (ar_in && m_rresp != 2'b00) axi_err <= axi_err + 1'b1;
                    end
                    if (bv) begin
                        half <= !half;
                        if (half) begin
                            bv <= 0; beat <= beat + 1'b1;
                            if (blast) begin fills <= fills + 1'b1; cs <= C_LOOK; end
                        end
                    end
                end
                C_LOOK: cs <= C_RUN;            // read p again; it is checked in C_RUN
                default: cs <= C_INIT;
            endcase
        end
    end

`ifdef FORMAL
    // the AXI master addresses only whole lines of the code area inside the window
    always_comb begin
        if (rst_n && m_arvalid) begin
            p_ic_ar: assert (34'(m_araddr) >= 34'(ddr_base) + 34'(code_off) &&
                             34'(m_araddr) + 34'd64 <= 34'(ddr_base) + 34'(win_size));
        end
    end
`endif
endmodule
`default_nettype wire

// wpu_rd_arb: the data cache (port 0) and the instruction cache (port 1) share the
// AXI read channel. A port that raises arvalid gets the channel (port 0 first) and
// keeps it until the last beat of its burst; each cache has one burst at a time.
`default_nettype none
/* verilator lint_off DECLFILENAME */
module wpu_rd_arb (
    input  wire          clk,
    input  wire          rst_n,
    input  wire  [31:0]  s0_araddr, s1_araddr,
    input  wire          s0_arvalid, s1_arvalid,
    output logic         s0_arready, s1_arready,
    output logic         s0_rvalid, s1_rvalid,
    input  wire          s0_rready, s1_rready,
    output logic [31:0]  m_araddr,
    output logic         m_arvalid,
    input  wire          m_arready,
    input  wire          m_rvalid,
    input  wire          m_rlast,
    output logic         m_rready
);
    logic [1:0] own;            // 0: free, 1: port 0, 2: port 1
    assign m_araddr   = own == 2'd2 ? s1_araddr : s0_araddr;
    assign m_arvalid  = (own == 2'd1 && s0_arvalid) || (own == 2'd2 && s1_arvalid);
    assign s0_arready = own == 2'd1 && m_arready;
    assign s1_arready = own == 2'd2 && m_arready;
    assign s0_rvalid  = own == 2'd1 && m_rvalid;
    assign s1_rvalid  = own == 2'd2 && m_rvalid;
    assign m_rready   = (own == 2'd1 && s0_rready) || (own == 2'd2 && s1_rready);
    always_ff @(posedge clk) begin
        if (!rst_n) own <= '0;
        else if (own == 2'd0) begin
            if (s0_arvalid) own <= 2'd1;
            else if (s1_arvalid) own <= 2'd2;
        end else if (m_rvalid && m_rready && m_rlast) own <= '0;
    end
endmodule
/* verilator lint_on DECLFILENAME */
`default_nettype wire
