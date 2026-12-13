// Formal stand-in for wpu_fpu: any result, any trap, done at any time. The isolation
// properties must hold whatever the float unit answers (and its 53 x 53 multiplier
// would only slow the solver down). tests/rtl/test_fpu.py checks the real unit.
`default_nettype none
module wpu_fpu (
    input  wire         clk,
    input  wire         rst_n,
    input  wire         start,
    input  wire         cv,
    input  wire  [5:0]  op,
    input  wire  [63:0] a,
    input  wire  [63:0] b,
    output logic        done,
    output logic [63:0] y,
    output logic [1:0]  trap
);
    (* anyseq *) wire        any_done;
    (* anyseq *) wire [63:0] any_y;
    (* anyseq *) wire [1:0]  any_trap;
    /* verilator lint_off UNUSEDSIGNAL */
    wire unused = &{clk, rst_n, start, cv, op, a, b};
    /* verilator lint_on UNUSEDSIGNAL */
    assign done = any_done;
    assign y    = any_y;
    assign trap = any_trap;
endmodule
`default_nettype wire
