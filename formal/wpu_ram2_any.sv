// Formal stand-in for rtl/core/wpu_ram2.sv: a read returns ANY value (chosen by the
// solver), held until the port reads again, like the block RAM's output register.
// Proving the properties with this RAM proves them for every memory content: any
// image, any data, and anything the host writes through the other port.
`default_nettype none
module wpu_ram2 #(
    parameter int W  = 64,
    parameter int AW = 10
) (
    input  wire              clk,
    input  wire              a_en,
    input  wire  [W/8-1:0]   a_we,
    input  wire  [AW-1:0]    a_addr,
    input  wire  [W-1:0]     a_wdata,
    output logic [W-1:0]     a_rdata,
    input  wire              b_en,
    input  wire  [W/8-1:0]   b_we,
    input  wire  [AW-1:0]    b_addr,
    input  wire  [W-1:0]     b_wdata,
    output logic [W-1:0]     b_rdata
);
    (* anyseq *) wire [W-1:0] any_a, any_b;
    always_ff @(posedge clk) begin
        if (a_en) a_rdata <= any_a;
        if (b_en) b_rdata <= any_b;
    end
endmodule
`default_nettype wire
