// Simulation top for tests/rtl/test_shell.py: the board shell (axil_wpu: the core behind
// AXI4-Lite) with the board's RAM sizes and a clock generated inside the simulator.
`default_nettype none
module wpu_shell_tb #(
    parameter int NCTX = 8, CODE_AW = 16, STACK_AW = 14, CSTACK_AW = 10, GLOBALS_AW = 10,
    parameter int TABLE_AW = 12, MEM_AW = 19,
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
    output logic        clk
);
    initial clk = 1'b0;
    always #5 clk = ~clk;

    axil_wpu #(.ADDR_W(28), .NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
               .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW),
               .BUILD_ID(BUILD_ID)) u_shell (.*);
endmodule
`default_nettype wire
