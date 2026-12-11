// wpu_ram: single-port RAM, synchronous read (data one cycle after the request),
// byte-enable writes. Written so Vivado infers block RAM and Verilator simulates fast.

`default_nettype none

module wpu_ram #(
    parameter int W  = 64,          // width in bits, a multiple of 8
    parameter int AW = 10           // address bits (depth = 2**AW words)
) (
    input  wire              clk,
    input  wire              en,
    input  wire  [W/8-1:0]   we,     // byte write enables
    input  wire  [AW-1:0]    addr,
    input  wire  [W-1:0]     wdata,
    output logic [W-1:0]     rdata
);
    logic [W-1:0] mem [2**AW];

`ifndef SYNTHESIS
    initial for (int i = 0; i < 2**AW; i++) mem[i] = '0;
`endif

    always_ff @(posedge clk) begin
        if (en) begin
            for (int b = 0; b < W / 8; b++)
                if (we[b]) mem[addr][b*8 +: 8] <= wdata[b*8 +: 8];
            rdata <= mem[addr];
        end
    end
endmodule

`default_nettype wire
