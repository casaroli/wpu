// Formal stand-in for rtl/core/wpu_ram2.sv in formal/wpu_link.sv: the tags are a real RAM; of
// the data banks only the watched word is real, every other read returns any value.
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
    // the only real word of a data bank: where the watched word goes
    wire [AW-1:0] real_a = AW'(wpu_link.wa >> 2);
    logic up = 0;
    always_ff @(posedge clk) up <= 1;
    (* anyseq *)   wire [W-1:0]  any_a, any_b;
    if (W == 16) begin : g_tag
        logic [W-1:0] mem [1 << AW];
        always_ff @(posedge clk) begin
            if (a_en) begin
                a_rdata <= mem[a_addr];
                for (int k = 0; k < W/8; k++) if (a_we[k]) mem[a_addr][8*k +: 8] <= a_wdata[8*k +: 8];
            end
            if (b_en) begin
                b_rdata <= mem[b_addr];
                for (int k = 0; k < W/8; k++) if (b_we[k]) mem[b_addr][8*k +: 8] <= b_wdata[8*k +: 8];
            end
        end
    end else begin : g_data
        logic [W-1:0] w;
        always_ff @(posedge clk) begin
            if (a_en) a_rdata <= a_addr == real_a ? w : any_a;
            if (b_en) b_rdata <= any_b;
            for (int k = 0; k < W/8; k++) begin
                if (a_en && a_we[k] && a_addr == real_a) w[8*k +: 8] <= a_wdata[8*k +: 8];
                if (b_en && b_we[k] && b_addr == real_a) w[8*k +: 8] <= b_wdata[8*k +: 8];
            end
        end
        // two writes of one word in one cycle never happen (which wins is not defined)
        always_comb if (up) no_collision: assert (!(a_en && b_en && a_addr == b_addr && (a_we & b_we) != 0));
    end
endmodule
`default_nettype wire
