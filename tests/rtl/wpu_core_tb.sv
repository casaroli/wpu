// Simulation top for tests/rtl/test_core.py: wpu_core (NCTX contexts) with a free-running clock
// generated inside the simulator (much faster than a cocotb-driven clock).
`default_nettype none
module wpu_core_tb #(
    parameter int NCTX = 8, CODE_AW = 20, STACK_AW = 14, CSTACK_AW = 10, GLOBALS_AW = 10,
    parameter int TABLE_AW = 16, MEM_AW = 26
) (
    input  wire         rst_n,
    input  wire         h_valid,
    input  wire         h_we,
    input  wire  [31:0] h_addr,
    input  wire  [31:0] h_wdata,
    output logic        h_ready,
    output logic [31:0] h_rdata,
    output logic        o_running,
    output logic [NCTX-1:0] o_run,
    output logic        clk
);
    initial clk = 1'b0;
    always #5 clk = ~clk;

    wpu_core #(.NCTX(NCTX), .CODE_AW(CODE_AW), .STACK_AW(STACK_AW), .CSTACK_AW(CSTACK_AW),
               .GLOBALS_AW(GLOBALS_AW), .TABLE_AW(TABLE_AW), .MEM_AW(MEM_AW)) u_core (.*);
endmodule
`default_nettype wire
