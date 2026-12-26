// Simulation top for tests/rtl/test_core.py: wpu_core (NCTX contexts) with a free-running clock
// generated inside the simulator (much faster than a cocotb-driven clock).
`default_nettype none
module wpu_core_tb #(
    parameter int NCTX = 8, CODE_AW = 20, STACK_AW = 14, CSTACK_AW = 10, GLOBALS_AW = 10,
    parameter int TABLE_AW = 16, MEM_AW = 26,
    parameter bit FPU = 1
) (
    input  wire         rst_n,
    input  wire         h_valid,
    input  wire         h_we,
    input  wire  [31:0] h_addr,
    input  wire  [31:0] h_wdata,
    input  wire  [3:0]  h_be,
    output logic        h_ready,
    output logic [31:0] h_rdata,
    output logic        o_running,
    output logic [NCTX-1:0] o_run,
    output logic        o_irq,
    output logic        clk
);
    initial clk = 1'b0;
    always #5 clk = ~clk;

    // linear memory in (simulated) DDR
    logic [31:0]  m_axi_araddr, m_axi_awaddr;
    logic         m_axi_arvalid, m_axi_arready, m_axi_rlast, m_axi_rvalid, m_axi_rready;
    logic         m_axi_awvalid, m_axi_awready, m_axi_wvalid, m_axi_wready;
    logic         m_axi_bvalid, m_axi_bready;
    logic [127:0] m_axi_rdata, m_axi_wdata;
    logic [15:0]  m_axi_wstrb;
    logic [1:0]   m_axi_rresp, m_axi_bresp;

    wire  [2*MEM_AW+75:0] i_link = '0;       // no other core
    logic [2*MEM_AW+75:0] o_link;

    wpu_core #(.NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
               .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW), .FPU(FPU)) u_core (.*);

    wpu_ddr_sim #(.AW(MEM_AW)) u_ddr (.clk, .rst_n,
        .araddr(m_axi_araddr), .arvalid(m_axi_arvalid), .arready(m_axi_arready),
        .rdata(m_axi_rdata), .rresp(m_axi_rresp), .rlast(m_axi_rlast), .rvalid(m_axi_rvalid),
        .rready(m_axi_rready), .awaddr(m_axi_awaddr), .awvalid(m_axi_awvalid),
        .awready(m_axi_awready), .wdata(m_axi_wdata), .wstrb(m_axi_wstrb),
        .wvalid(m_axi_wvalid), .wready(m_axi_wready), .bresp(m_axi_bresp),
        .bvalid(m_axi_bvalid), .bready(m_axi_bready));
endmodule
`default_nettype wire
