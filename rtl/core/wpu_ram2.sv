// wpu_ram2: true dual-port RAM, synchronous reads (data one cycle after the request),
// byte-enable writes on both ports. Port A belongs to the core, port B to the host
// (manager) and the fill engine. Written after the Vivado true-dual-port template so
// it infers block RAM; Verilator simulates it fast.
//
// A write and an access to the same word from the other port in the same cycle give
// an undefined read value. The manager never touches the region of a running context.

`default_nettype none

module wpu_ram2 #(
    parameter int W  = 64,          // width in bits, a multiple of 8
    parameter int AW = 10           // address bits (depth = 2**AW words)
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
    // At most two block RAMs in a cascade chain: the 512 KiB code pool cascaded eight
    // deep missed timing (the read feeds the next fetch's address in the same cycle);
    // a short LUT multiplexer after two is faster.
    (* cascade_height = 2 *) logic [W-1:0] mem [2**AW];

`ifndef SYNTHESIS
    initial for (int i = 0; i < 2**AW; i++) mem[i] = '0;
`endif

    /* verilator lint_off MULTIDRIVEN */
    always @(posedge clk) begin
        if (a_en) begin
            for (int b = 0; b < W / 8; b++)
                if (a_we[b]) mem[a_addr][b*8 +: 8] <= a_wdata[b*8 +: 8];
            a_rdata <= mem[a_addr];
        end
    end

    always @(posedge clk) begin
        if (b_en) begin
            for (int b = 0; b < W / 8; b++)
                if (b_we[b]) mem[b_addr][b*8 +: 8] <= b_wdata[b*8 +: 8];
            b_rdata <= mem[b_addr];
        end
    end
    /* verilator lint_on MULTIDRIVEN */
endmodule

`default_nettype wire
