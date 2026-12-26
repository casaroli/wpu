// Simulation top for tests/rtl/test_shell.py: the board shell (axil_wpu: the core behind
// AXI4-Lite) with the board's RAM sizes and a clock generated inside the simulator.
`default_nettype none
module wpu_shell_tb #(
    parameter int NCTX = 8, CODE_AW = 23, STACK_AW = 14, CSTACK_AW = 10, GLOBALS_AW = 10,
    parameter int TABLE_AW = 12, MEM_AW = 26,
    parameter int CACHE_AW = 10, IC_AW = 10, NBP = 4, NWP = 2, NKW = 8,
    parameter bit FPU = 1,
    parameter logic [31:0] BUILD_ID = 32'h5157_0001
) (
    input  wire         rst_n,
    input  wire  [27:0] s_axil_awaddr,
    input  wire         s_axil_awvalid,
    output logic        s_axil_awready,
    input  wire  [31:0] s_axil_wdata,
    input  wire  [3:0]  s_axil_wstrb,
    input  wire         s_axil_wvalid,
    output logic        s_axil_wready,
    output logic [1:0]  s_axil_bresp,
    output logic        s_axil_bvalid,
    input  wire         s_axil_bready,
    input  wire  [27:0] s_axil_araddr,
    input  wire         s_axil_arvalid,
    output logic        s_axil_arready,
    output logic [31:0] s_axil_rdata,
    output logic [1:0]  s_axil_rresp,
    output logic        s_axil_rvalid,
    input  wire         s_axil_rready,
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

    axil_wpu #(.ADDR_W(28), .NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
               .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW),
               .CACHE_AW(CACHE_AW), .IC_AW(IC_AW), .NBP(NBP), .NWP(NWP), .NKW(NKW),
               .FPU(FPU), .BUILD_ID(BUILD_ID)) u_shell (.*);

    wpu_ddr_sim #(.AW(MEM_AW)) u_ddr (.clk, .rst_n,
        .araddr(m_axi_araddr), .arvalid(m_axi_arvalid), .arready(m_axi_arready),
        .rdata(m_axi_rdata), .rresp(m_axi_rresp), .rlast(m_axi_rlast), .rvalid(m_axi_rvalid),
        .rready(m_axi_rready), .awaddr(m_axi_awaddr), .awvalid(m_axi_awvalid),
        .awready(m_axi_awready), .wdata(m_axi_wdata), .wstrb(m_axi_wstrb),
        .wvalid(m_axi_wvalid), .wready(m_axi_wready), .bresp(m_axi_bresp),
        .bvalid(m_axi_bvalid), .bready(m_axi_bready));
endmodule
`default_nettype wire
