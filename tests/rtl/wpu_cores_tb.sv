// Simulation top for tests/rtl/test_cores.py: two cores (R4 step C), each behind a shell of its
// own as in the board's build (boards/ultra96v2/wpu/build.tcl, two cores), and one memory
// that both reach through a port of their own.
`default_nettype none
module wpu_cores_tb #(
    parameter int CORES = 2,
    parameter int NCTX = 2, CODE_AW = 23, STACK_AW = 13, CSTACK_AW = 10, GLOBALS_AW = 9,
    parameter int TABLE_AW = 11, MEM_AW = 26, CACHE_AW = 9, IC_AW = 9, NBP = 1, NWP = 1, NKW = 4,
    parameter bit FPU = 1,
    parameter logic [31:0] BUILD_ID = 32'h5157_0001
) (
    input  wire         rst_n,
    input  wire  [27:0] s_axil_awaddr [CORES],
    input  wire  s_axil_awvalid [CORES],
    output logic s_axil_awready [CORES],
    input  wire  [31:0] s_axil_wdata [CORES],
    input  wire  [3:0] s_axil_wstrb [CORES],
    input  wire  s_axil_wvalid [CORES],
    output logic s_axil_wready [CORES],
    output logic [1:0] s_axil_bresp [CORES],
    output logic s_axil_bvalid [CORES],
    input  wire  s_axil_bready [CORES],
    input  wire  [27:0] s_axil_araddr [CORES],
    input  wire  s_axil_arvalid [CORES],
    output logic s_axil_arready [CORES],
    output logic [31:0] s_axil_rdata [CORES],
    output logic [1:0] s_axil_rresp [CORES],
    output logic s_axil_rvalid [CORES],
    input  wire  s_axil_rready [CORES],
    output logic o_running [CORES],
    output logic [NCTX-1:0] o_run [CORES],
    output logic o_irq [CORES],
    // cycles in which a program's slot is open on each core, and on more than one at once
    output logic [31:0] o_open [CORES],
    output logic [31:0] o_both,
    output logic        clk
);
    initial clk = 1'b0;
    always #5 clk = ~clk;

    logic [CORES-1:0][31:0]  m_araddr, m_awaddr;
    logic [CORES-1:0]        m_arvalid, m_arready, m_rlast, m_rvalid, m_rready;
    logic [CORES-1:0]        m_awvalid, m_awready, m_wvalid, m_wready, m_bvalid, m_bready;
    logic [CORES-1:0][127:0] m_rdata, m_wdata;
    logic [CORES-1:0][15:0]  m_wstrb;
    logic [CORES-1:0][1:0]   m_rresp, m_bresp;

    logic [CORES-1:0] open;
    logic [2*MEM_AW+75:0] link [CORES];          // from each core to the other
    always_ff @(posedge clk) o_both <= !rst_n ? '0 : o_both + 32'($countones(open) > 1);

    for (genvar k = 0; k < CORES; k++) begin : g_core
        assign open[k] = u_shell.u_core.sl_on && u_shell.u_core.sl_go && u_shell.u_core.sl_dom != 0;
        always_ff @(posedge clk) o_open[k] <= !rst_n ? '0 : o_open[k] + 32'(open[k]);
        axil_wpu #(.ADDR_W(28), .NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
                   .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW), .CACHE_AW(CACHE_AW),
                   .IC_AW(IC_AW), .NBP(NBP), .NWP(NWP), .NKW(NKW), .CORES(CORES),
                   .FPU(FPU), .LINK(CORES == 2), .LK_ID(k == 1), .BUILD_ID(BUILD_ID)) u_shell (.clk, .rst_n,
            .o_link(link[k]), .i_link(link[CORES - 1 - k]),
            .s_axil_awaddr(s_axil_awaddr[k]), .s_axil_awvalid(s_axil_awvalid[k]), .s_axil_awready(s_axil_awready[k]),
            .s_axil_wdata(s_axil_wdata[k]), .s_axil_wstrb(s_axil_wstrb[k]), .s_axil_wvalid(s_axil_wvalid[k]),
            .s_axil_wready(s_axil_wready[k]), .s_axil_bresp(s_axil_bresp[k]), .s_axil_bvalid(s_axil_bvalid[k]),
            .s_axil_bready(s_axil_bready[k]), .s_axil_araddr(s_axil_araddr[k]), .s_axil_arvalid(s_axil_arvalid[k]),
            .s_axil_arready(s_axil_arready[k]), .s_axil_rdata(s_axil_rdata[k]), .s_axil_rresp(s_axil_rresp[k]),
            .s_axil_rvalid(s_axil_rvalid[k]), .s_axil_rready(s_axil_rready[k]),
            .m_axi_araddr(m_araddr[k]), .m_axi_arvalid(m_arvalid[k]), .m_axi_arready(m_arready[k]),
            .m_axi_rdata(m_rdata[k]), .m_axi_rresp(m_rresp[k]), .m_axi_rlast(m_rlast[k]), .m_axi_rvalid(m_rvalid[k]),
            .m_axi_rready(m_rready[k]), .m_axi_awaddr(m_awaddr[k]), .m_axi_awvalid(m_awvalid[k]),
            .m_axi_awready(m_awready[k]), .m_axi_wdata(m_wdata[k]), .m_axi_wstrb(m_wstrb[k]),
            .m_axi_wvalid(m_wvalid[k]), .m_axi_wready(m_wready[k]), .m_axi_bresp(m_bresp[k]),
            .m_axi_bvalid(m_bvalid[k]), .m_axi_bready(m_bready[k]),
            .o_running(o_running[k]), .o_run(o_run[k]), .o_irq(o_irq[k]));
    end

    wpu_ddr_ports_sim #(.AW(MEM_AW), .PORTS(CORES)) u_ddr (.clk, .rst_n,
        .araddr(m_araddr), .arvalid(m_arvalid), .arready(m_arready), .rdata(m_rdata), .rresp(m_rresp),
        .rlast(m_rlast), .rvalid(m_rvalid), .rready(m_rready), .awaddr(m_awaddr), .awvalid(m_awvalid),
        .awready(m_awready), .wdata(m_wdata), .wstrb(m_wstrb), .wvalid(m_wvalid), .wready(m_wready),
        .bresp(m_bresp), .bvalid(m_bvalid), .bready(m_bready));
endmodule
`default_nettype wire
