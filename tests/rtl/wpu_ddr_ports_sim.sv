// Simulation stand-in for DDR behind the PS: an AXI4 slave memory for the WPU's cache
// master (128-bit beats; reads are 4-beat INCR bursts, writes single beats, as
// rtl/core/wpu_mcache.sv issues them). Addresses BASE .. BASE + 2**AW bytes; anything
// else answers DECERR. Read latency and ready signals vary pseudo-randomly (LFSR,
// deterministic) so the cache's stall paths are exercised; LAT_MIN/LAT_MAX bound
// the read latency in cycles.
//
// wpu_ddr_sim.sv for PORTS masters (two cores, R4 step C): one memory, each port with its own delays.
// (A file of its own: with one port Verilator 5.054 takes all the machine's memory on it.)
`default_nettype none
module wpu_ddr_ports_sim #(
    parameter int AW = 26,
    parameter int PORTS = 2,
    parameter logic [31:0] BASE = 32'h0,
    parameter int LAT_MIN = 4,
    parameter int LAT_MAX = 24
) (
    input  wire                      clk,
    input  wire                      rst_n,
    input  wire  [PORTS-1:0][31:0]   araddr,
    input  wire  [PORTS-1:0]         arvalid,
    output logic [PORTS-1:0]         arready,
    output logic [PORTS-1:0][127:0]  rdata,
    output logic [PORTS-1:0][1:0]    rresp,
    output logic [PORTS-1:0]         rlast,
    output logic [PORTS-1:0]         rvalid,
    input  wire  [PORTS-1:0]         rready,
    input  wire  [PORTS-1:0][31:0]   awaddr,
    input  wire  [PORTS-1:0]         awvalid,
    output logic [PORTS-1:0]         awready,
    input  wire  [PORTS-1:0][127:0]  wdata,
    input  wire  [PORTS-1:0][15:0]   wstrb,
    input  wire  [PORTS-1:0]         wvalid,
    output logic [PORTS-1:0]         wready,
    output logic [PORTS-1:0][1:0]    bresp,
    output logic [PORTS-1:0]         bvalid,
    input  wire  [PORTS-1:0]         bready
);
    logic [127:0] mem [2**(AW-4)] /* verilator public_flat_rw */;  // backdoor: tests/rtl/test_mgr.py
    initial for (int i = 0; i < 2**(AW-4); i++) mem[i] = '0;

    logic [PORTS-1:0][31:0] lfsr;
    always_ff @(posedge clk)
        for (int p = 0; p < PORTS; p++)
            lfsr[p] <= !rst_n ? 32'hACE1_2345 ^ (32'(p) * 32'h0135_7913)
                              : {lfsr[p][30:0], lfsr[p][31] ^ lfsr[p][21] ^ lfsr[p][1] ^ lfsr[p][0]};

    function automatic logic in_range(input logic [31:0] a);
        return {1'b0, a} - {1'b0, BASE} < (33'(1) << AW);   // also false below BASE (wraps)
    endfunction

    // ---- reads: one burst at a time on each port
    logic [PORTS-1:0]       r_busy;
    logic [PORTS-1:0][31:0] r_addr;
    logic [PORTS-1:0][1:0]  r_beat;
    logic [PORTS-1:0][7:0]  r_wait;
    always_comb for (int p = 0; p < PORTS; p++) arready[p] = !r_busy[p] && lfsr[p][0];
    always_ff @(posedge clk) begin
        for (int p = 0; p < PORTS; p++) begin
            if (!rst_n) begin
                r_busy[p] <= 0; rvalid[p] <= 0;
            end else begin
                if (arvalid[p] && arready[p]) begin
                    r_busy[p] <= 1; r_addr[p] <= araddr[p]; r_beat[p] <= 0;
                    r_wait[p] <= 8'(LAT_MIN) + 8'(lfsr[p][7:0] % (LAT_MAX - LAT_MIN + 1));
                end
                if (r_busy[p] && !rvalid[p]) begin
                    if (r_wait[p] != 0) r_wait[p] <= r_wait[p] - 1;
                    else begin
                        rvalid[p] <= 1;
                        rresp[p]  <= in_range(r_addr[p]) ? 2'b00 : 2'b11;
                        rdata[p]  <= in_range(r_addr[p]) ? mem[(r_addr[p] - BASE) >> 4] : '0;
                        rlast[p]  <= r_beat[p] == 3;
                    end
                end
                if (rvalid[p] && rready[p]) begin
                    rvalid[p] <= 0;
                    r_addr[p] <= r_addr[p] + 32'd16;
                    r_beat[p] <= r_beat[p] + 1;
                    if (r_beat[p] == 3) r_busy[p] <= 0;
                    else r_wait[p] <= {7'd0, lfsr[p][3]};          // gaps between beats
                end
            end
        end
    end

    // ---- writes: single beats; address and data may come in either order
    logic [PORTS-1:0]        aw_have, w_have;
    logic [PORTS-1:0][31:0]  w_addr;
    logic [PORTS-1:0][127:0] w_d;
    logic [PORTS-1:0][15:0]  w_s;
    always_comb
        for (int p = 0; p < PORTS; p++) begin
            awready[p] = !aw_have[p] && !bvalid[p] && lfsr[p][0];
            wready[p]  = !w_have[p] && !bvalid[p] && lfsr[p][2];
        end
    always_ff @(posedge clk) begin
        for (int p = 0; p < PORTS; p++) begin
            if (!rst_n) begin
                aw_have[p] <= 0; w_have[p] <= 0; bvalid[p] <= 0;
            end else begin
                if (awvalid[p] && awready[p]) begin aw_have[p] <= 1; w_addr[p] <= awaddr[p]; end
                if (wvalid[p] && wready[p]) begin w_have[p] <= 1; w_d[p] <= wdata[p]; w_s[p] <= wstrb[p]; end
                if (aw_have[p] && w_have[p] && !bvalid[p]) begin
                    if (in_range(w_addr[p])) begin
                        for (int b = 0; b < 16; b++)
                            if (w_s[p][b]) mem[(w_addr[p] - BASE) >> 4][8*b +: 8] <= w_d[p][8*b +: 8];
                    end
                    bresp[p]  <= in_range(w_addr[p]) ? 2'b00 : 2'b11;
                    bvalid[p] <= 1;
                    aw_have[p] <= 0; w_have[p] <= 0;
                end
                if (bvalid[p] && bready[p]) bvalid[p] <= 0;
            end
        end
    end
endmodule
`default_nettype wire
