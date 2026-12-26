// axil_wpu: the WPU core behind an AXI4-Lite slave port (board shell, M3; M4 contexts).
//
// Bridges AXI4-Lite to the core's request/acknowledge host port. The AXI byte address
// is the host-port address: the 256 MiB window holds the core's regions at
// 0x0000000 (registers), 0x1000000 (code pool) ... 0x8000000 (linear memory, in DDR); see
// rtl/core/wpu_core.sv and docs/core.md.
//
// 32-bit accesses, except that writes to linear memory (0x8000000 up) pass WSTRB on
// as the core's byte enables (R2: the manager writes bytes without rewriting the rest
// of the word, which another thread may store); elsewhere a write whose WSTRB is not
// 4'hF is acknowledged and dropped. Never SLVERR: a bus error on the PS side can be
// fatal. One transaction at a time; a pending write goes first.
// While the fill engine runs, pool accesses wait for it (a few hundred microseconds at most).

`default_nettype none

module axil_wpu #(
    parameter int ADDR_W     = 28,
    parameter int NCTX       = 8,
    parameter int CODE_AW    = 16,
    parameter int STACK_AW   = 14,
    parameter int CSTACK_AW  = 10,
    parameter int GLOBALS_AW = 10,
    parameter int TABLE_AW   = 12,
    parameter int MEM_AW     = 26,     // linear-memory window in DDR
    parameter int CACHE_AW   = 10,     // memory cache lines (64 bytes each)
    parameter int IC_AW      = 10,     // instruction cache lines
    parameter int NBP        = 4,      // breakpoints
    parameter int NWP        = 2,      // watchpoints
    parameter int NKW        = 8,      // kept-wait addresses of the notify filter
    parameter int CORES      = 1,      // cores in the build, each behind a shell of its own
    parameter bit FPU        = 1,      // the float unit (D-107)
    parameter bit LINK       = 0,      // the link between two cores (D-114), and which of them this is
    parameter bit LK_ID      = 0,
    parameter logic [31:0] BUILD_ID = 32'h0
) (
    input  wire               clk,
    input  wire               rst_n,

    input  wire [ADDR_W-1:0]  s_axil_awaddr,
    input  wire               s_axil_awvalid,
    output logic              s_axil_awready,
    input  wire [31:0]        s_axil_wdata,
    input  wire [3:0]         s_axil_wstrb,
    input  wire               s_axil_wvalid,
    output logic              s_axil_wready,
    output logic [1:0]        s_axil_bresp,
    output logic              s_axil_bvalid,
    input  wire               s_axil_bready,

    input  wire [ADDR_W-1:0]  s_axil_araddr,
    input  wire               s_axil_arvalid,
    output logic              s_axil_arready,
    output logic [31:0]       s_axil_rdata,
    output logic [1:0]        s_axil_rresp,
    output logic              s_axil_rvalid,
    input  wire               s_axil_rready,

    // linear memory in DDR (AXI4 master, 128-bit; see rtl/core/wpu_mcache.sv)
    output logic [31:0]       m_axi_araddr,
    output logic              m_axi_arvalid,
    input  wire               m_axi_arready,
    input  wire  [127:0]      m_axi_rdata,
    input  wire  [1:0]        m_axi_rresp,
    input  wire               m_axi_rlast,
    input  wire               m_axi_rvalid,
    output logic              m_axi_rready,
    output logic [31:0]       m_axi_awaddr,
    output logic              m_axi_awvalid,
    input  wire               m_axi_awready,
    output logic [127:0]      m_axi_wdata,
    output logic [15:0]       m_axi_wstrb,
    output logic              m_axi_wvalid,
    input  wire               m_axi_wready,
    input  wire  [1:0]        m_axi_bresp,
    input  wire               m_axi_bvalid,
    output logic              m_axi_bready,

    output logic [2*MEM_AW+75:0] o_link,   // to the other core, and from it
    input  wire  [2*MEM_AW+75:0] i_link,

    output logic              o_running,
    output logic [NCTX-1:0]   o_run,
    output logic              o_irq
);
    // ---------------------------------------------------------------- core
    logic        h_valid, h_we, h_ready;
    logic [31:0] h_addr, h_wdata, h_rdata;
    logic [3:0]  h_be;

    wpu_core #(.NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
               .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW),
               .CACHE_AW(CACHE_AW), .IC_AW(IC_AW), .NBP(NBP), .NWP(NWP), .NKW(NKW), .CORES(CORES),
               .FPU(FPU), .LINK(LINK), .LK_ID(LK_ID), .BUILD_ID(BUILD_ID)) u_core (
        .clk, .rst_n, .h_valid, .h_we, .h_addr, .h_wdata, .h_be, .h_ready, .h_rdata, .o_running, .o_run, .o_irq,
        .m_axi_araddr, .m_axi_arvalid, .m_axi_arready, .m_axi_rdata, .m_axi_rresp, .m_axi_rlast,
        .m_axi_rvalid, .m_axi_rready, .m_axi_awaddr, .m_axi_awvalid, .m_axi_awready,
        .m_axi_wdata, .m_axi_wstrb, .m_axi_wvalid, .m_axi_wready, .m_axi_bresp, .m_axi_bvalid,
        .m_axi_bready, .o_link, .i_link);

    // ---------------------------------------------------------------- AXI side
    logic              aw_have, w_have, ar_have;
    logic [ADDR_W-1:0] aw_addr, ar_addr;
    logic [31:0]       w_data;
    logic [3:0]        w_strb;
    logic              busy, busy_we;

    assign s_axil_awready = !aw_have;
    assign s_axil_wready  = !w_have;
    assign s_axil_arready = !ar_have;
    assign s_axil_bresp   = 2'b00;
    assign s_axil_rresp   = 2'b00;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            aw_have <= 0; w_have <= 0; ar_have <= 0;
            busy <= 0; busy_we <= 0;
            h_valid <= 0; h_we <= 0; h_addr <= '0; h_wdata <= '0; h_be <= 4'hF;
            s_axil_bvalid <= 0; s_axil_rvalid <= 0; s_axil_rdata <= '0;
        end else begin
            if (s_axil_awvalid && s_axil_awready) begin aw_have <= 1; aw_addr <= s_axil_awaddr; end
            if (s_axil_wvalid && s_axil_wready) begin
                w_have <= 1; w_data <= s_axil_wdata; w_strb <= s_axil_wstrb;
            end
            if (s_axil_arvalid && s_axil_arready) begin ar_have <= 1; ar_addr <= s_axil_araddr; end
            if (s_axil_bvalid && s_axil_bready) s_axil_bvalid <= 0;
            if (s_axil_rvalid && s_axil_rready) s_axil_rvalid <= 0;

            if (busy) begin
                // h_valid is held until h_ready, then dropped in the same edge
                if (h_ready) begin
                    h_valid <= 0;
                    busy    <= 0;
                    if (busy_we) begin
                        s_axil_bvalid <= 1;
                        aw_have <= 0; w_have <= 0;
                    end else begin
                        s_axil_rvalid <= 1;
                        s_axil_rdata  <= h_rdata;
                        ar_have <= 0;
                    end
                end
            end else if (aw_have && w_have && !s_axil_bvalid) begin
                if (w_strb == 4'hF || aw_addr[27]) begin
                    busy <= 1; busy_we <= 1;
                    h_valid <= 1; h_we <= 1;
                    h_addr  <= 32'(aw_addr); h_wdata <= w_data; h_be <= w_strb;
                end else begin                    // partial write: acknowledge, drop
                    s_axil_bvalid <= 1;
                    aw_have <= 0; w_have <= 0;
                end
            end else if (ar_have && !s_axil_rvalid) begin
                busy <= 1; busy_we <= 0;
                h_valid <= 1; h_we <= 0;
                h_addr  <= 32'(ar_addr);
            end
        end
    end
endmodule

`default_nettype wire
