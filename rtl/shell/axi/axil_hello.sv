// axil_hello: M0 "hello PL" register block on an AXI4-Lite slave port.
//
// Proves the whole path: RTL -> Vivado -> bitstream -> PYNQ Overlay -> MMIO.
// Register map (byte offsets; 32-bit registers; 4 KiB window):
//
//   0x00 ID       RO  0x5750_5530 ("WPU0")
//   0x04 VERSION  RO  VERSION parameter (M0 = 0x0000_0001)
//   0x08 BUILD    RO  BUILD_ID parameter (git short hash, set by the build)
//   0x0C SCRATCH  RW  read back what was written (honours WSTRB)
//   0x10 CYC_LO   RO  free-running cycle counter, low word; reading it
//                     latches the high word into CYC_HI (consistent 64-bit read)
//   0x14 CYC_HI   RO  latched high word
//   0x18 A        RW  operand A
//   0x1C B        RW  operand B
//   0x20 SUM      RO  A + B (32-bit wrap)
//   other         RO  0 (never SLVERR: a bus error on the PS side can be fatal)
//
// AW and W channels are accepted independently; a write completes when both
// have arrived. One outstanding write and one outstanding read at a time.

`default_nettype none

module axil_hello #(
    parameter logic [31:0] VERSION  = 32'h0000_0001,
    parameter logic [31:0] BUILD_ID = 32'h0000_0000,
    parameter int          ADDR_W   = 12
) (
    input  wire               clk,
    input  wire               rst_n,

    input  wire [ADDR_W-1:0]  s_axil_awaddr,
    input  wire               s_axil_awvalid,
    output logic              s_axil_awready,
    input  wire [31:0]        s_axil_wdata,
    input  wire [3:0]         s_axil_wstrb,
    input  wire               s_axil_wvalid,
    output logic              s_axil_wready,
    output logic [1:0]        s_axil_bresp,
    output logic              s_axil_bvalid,
    input  wire               s_axil_bready,

    input  wire [ADDR_W-1:0]  s_axil_araddr,
    input  wire               s_axil_arvalid,
    output logic              s_axil_arready,
    output logic [31:0]       s_axil_rdata,
    output logic [1:0]        s_axil_rresp,
    output logic              s_axil_rvalid,
    input  wire               s_axil_rready
);
    localparam logic [31:0] ID = 32'h5750_5530;

    localparam logic [7:0] R_ID      = 8'h00;
    localparam logic [7:0] R_VERSION = 8'h04;
    localparam logic [7:0] R_BUILD   = 8'h08;
    localparam logic [7:0] R_SCRATCH = 8'h0C;
    localparam logic [7:0] R_CYC_LO  = 8'h10;
    localparam logic [7:0] R_CYC_HI  = 8'h14;
    localparam logic [7:0] R_A       = 8'h18;
    localparam logic [7:0] R_B       = 8'h1C;
    localparam logic [7:0] R_SUM     = 8'h20;

    logic [31:0] scratch, op_a, op_b, cyc_hi_latch;
    logic [63:0] cycles;

    // ---------------------------------------------------------------- write
    logic              aw_have, w_have;
    logic [ADDR_W-1:0] aw_addr;
    logic [31:0]       w_data;
    logic [3:0]        w_strb;

    assign s_axil_awready = !aw_have && !s_axil_bvalid;
    assign s_axil_wready  = !w_have  && !s_axil_bvalid;
    assign s_axil_bresp   = 2'b00;

    function automatic logic [31:0] apply_strb(logic [31:0] old, logic [31:0] data,
                                               logic [3:0] strb);
        logic [31:0] r;
        for (int i = 0; i < 4; i++)
            r[i*8 +: 8] = strb[i] ? data[i*8 +: 8] : old[i*8 +: 8];
        return r;
    endfunction

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            aw_have <= 1'b0;
            w_have  <= 1'b0;
            s_axil_bvalid <= 1'b0;
            scratch <= '0;
            op_a    <= '0;
            op_b    <= '0;
        end else begin
            if (s_axil_awvalid && s_axil_awready) begin
                aw_have <= 1'b1;
                aw_addr <= s_axil_awaddr;
            end
            if (s_axil_wvalid && s_axil_wready) begin
                w_have <= 1'b1;
                w_data <= s_axil_wdata;
                w_strb <= s_axil_wstrb;
            end
            if (aw_have && w_have) begin
                unique case ({aw_addr[7:2], 2'b00})
                    R_SCRATCH: scratch <= apply_strb(scratch, w_data, w_strb);
                    R_A:       op_a    <= apply_strb(op_a,    w_data, w_strb);
                    R_B:       op_b    <= apply_strb(op_b,    w_data, w_strb);
                    default: ;
                endcase
                aw_have <= 1'b0;
                w_have  <= 1'b0;
                s_axil_bvalid <= 1'b1;
            end
            if (s_axil_bvalid && s_axil_bready)
                s_axil_bvalid <= 1'b0;
        end
    end

    // ----------------------------------------------------------------- read
    assign s_axil_arready = !s_axil_rvalid;
    assign s_axil_rresp   = 2'b00;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            s_axil_rvalid <= 1'b0;
            s_axil_rdata  <= '0;
            cycles        <= '0;
            cyc_hi_latch  <= '0;
        end else begin
            cycles <= cycles + 64'd1;
            if (s_axil_arvalid && s_axil_arready) begin
                s_axil_rvalid <= 1'b1;
                // Upper address bits ignored: the 4 KiB window aliases every 256 B.
                unique case ({s_axil_araddr[7:2], 2'b00})
                    R_ID:      s_axil_rdata <= ID;
                    R_VERSION: s_axil_rdata <= VERSION;
                    R_BUILD:   s_axil_rdata <= BUILD_ID;
                    R_SCRATCH: s_axil_rdata <= scratch;
                    R_CYC_LO: begin
                        s_axil_rdata <= cycles[31:0];
                        cyc_hi_latch <= cycles[63:32];
                    end
                    R_CYC_HI:  s_axil_rdata <= cyc_hi_latch;
                    R_A:       s_axil_rdata <= op_a;
                    R_B:       s_axil_rdata <= op_b;
                    R_SUM:     s_axil_rdata <= op_a + op_b;
                    default:   s_axil_rdata <= '0;
                endcase
            end else if (s_axil_rvalid && s_axil_rready) begin
                s_axil_rvalid <= 1'b0;
            end
        end
    end
endmodule

`default_nettype wire
