// Simulation stand-in for DDR behind the PS: an AXI4 slave memory for the WPU's cache
// master (128-bit beats; reads are 4-beat INCR bursts, writes single beats, as
// rtl/core/wpu_mcache.sv issues them). Addresses BASE .. BASE + 2**AW bytes; anything
// else answers DECERR. Read latency and ready signals vary pseudo-randomly (LFSR,
// deterministic) so the cache's stall paths are exercised; LAT_MIN/LAT_MAX bound
// the read latency in cycles.
`default_nettype none
module wpu_ddr_sim #(
    parameter int AW = 26,
    parameter logic [31:0] BASE = 32'h0,
    parameter int LAT_MIN = 4,
    parameter int LAT_MAX = 24
) (
    input  wire          clk,
    input  wire          rst_n,
    input  wire  [31:0]  araddr,
    input  wire          arvalid,
    output logic         arready,
    output logic [127:0] rdata,
    output logic [1:0]   rresp,
    output logic         rlast,
    output logic         rvalid,
    input  wire          rready,
    input  wire  [31:0]  awaddr,
    input  wire          awvalid,
    output logic         awready,
    input  wire  [127:0] wdata,
    input  wire  [15:0]  wstrb,
    input  wire          wvalid,
    output logic         wready,
    output logic [1:0]   bresp,
    output logic         bvalid,
    input  wire          bready
);
    logic [127:0] mem [2**(AW-4)] /* verilator public_flat_rw */;  // backdoor: tests/rtl/test_mgr.py
    initial for (int i = 0; i < 2**(AW-4); i++) mem[i] = '0;

    logic [31:0] lfsr;
    wire rnd = lfsr[0];
    always_ff @(posedge clk) lfsr <= !rst_n ? 32'hACE1_2345
                                            : {lfsr[30:0], lfsr[31] ^ lfsr[21] ^ lfsr[1] ^ lfsr[0]};

    function automatic logic in_range(input logic [31:0] a);
        return {1'b0, a} - {1'b0, BASE} < (33'(1) << AW);   // also false below BASE (wraps)
    endfunction

    // ---- reads: one burst at a time
    logic        r_busy;
    logic [31:0] r_addr;
    logic [1:0]  r_beat;
    logic [7:0]  r_wait;
    assign arready = !r_busy && rnd;
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            r_busy <= 0; rvalid <= 0;
        end else begin
            if (arvalid && arready) begin
                r_busy <= 1; r_addr <= araddr; r_beat <= 0;
                r_wait <= 8'(LAT_MIN) + 8'(lfsr[7:0] % (LAT_MAX - LAT_MIN + 1));
            end
            if (r_busy && !rvalid) begin
                if (r_wait != 0) r_wait <= r_wait - 1;
                else begin
                    rvalid <= 1;
                    rresp  <= in_range(r_addr) ? 2'b00 : 2'b11;
                    rdata  <= in_range(r_addr) ? mem[(r_addr - BASE) >> 4] : '0;
                    rlast  <= r_beat == 3;
                end
            end
            if (rvalid && rready) begin
                rvalid <= 0;
                r_addr <= r_addr + 32'd16;
                r_beat <= r_beat + 1;
                if (r_beat == 3) r_busy <= 0;
                else r_wait <= {7'd0, lfsr[3]};          // gaps between beats
            end
        end
    end

    // ---- writes: single beats; address and data may come in either order
    logic        aw_have, w_have;
    logic [31:0] w_addr;
    logic [127:0] w_d;
    logic [15:0] w_s;
    assign awready = !aw_have && !bvalid && rnd;
    assign wready  = !w_have && !bvalid && lfsr[2];
    always_ff @(posedge clk) begin
        if (!rst_n) begin
            aw_have <= 0; w_have <= 0; bvalid <= 0;
        end else begin
            if (awvalid && awready) begin aw_have <= 1; w_addr <= awaddr; end
            if (wvalid && wready) begin w_have <= 1; w_d <= wdata; w_s <= wstrb; end
            if (aw_have && w_have && !bvalid) begin
                if (in_range(w_addr)) begin
                    for (int b = 0; b < 16; b++)
                        if (w_s[b]) mem[(w_addr - BASE) >> 4][8*b +: 8] <= w_d[8*b +: 8];
                end
                bresp  <= in_range(w_addr) ? 2'b00 : 2'b11;
                bvalid <= 1;
                aw_have <= 0; w_have <= 0;
            end
            if (bvalid && bready) bvalid <= 0;
        end
    end
endmodule
`default_nettype wire
