// wpu_core: WPU core v0 (M2, board additions M3). One context, multi-cycle, full-form
// instructions.
//
// Executes WPU images exactly like sw/wpu/model.py: same state, same checks in the
// same order, same trap codes (docs/isa.md). Verified in lockstep against the model
// through the simulation commit log (WPU_TRACE).
//
// Simple on purpose (M2): two 32-bit code reads per instruction, one stack-RAM access
// per pop/push, byte-serial loads/stores, an iterative divider. Speed comes in M5.
//
// Host port: a 32-bit request/acknowledge bus (the board shell wraps it in AXI-Lite).
// Hold h_valid until h_ready (one cycle). Address map (byte addresses):
//   0x00_000000  control/descriptor registers (see the R_* list)
//   0x01_000000  code memory           (32-bit words)
//   0x02_000000  operand stack         (64-bit slots: slot i = 8*i, low word first)
//   0x03_000000  call stack            (64-bit entries {nloc[15:0], fp[15:0], ret_pc[31:0]})
//   0x04_000000  globals               (64-bit)
//   0x05_000000  indirect-call table   (64-bit entries {16'b0, type_id[15:0], entry_pc[31:0]})
//   0x08_000000  linear memory         (bytes; 32-bit little-endian word access)
// Memories are host-accessible only while the core is not RUNNING.
//
// M3 additions for the board, where there is no commit log: a commit signature (a hash
// of every commit-log line, SIG), a stop at a retired-instruction count (STOP, CTRL bit
// 2: run-to-instruction for reverse stepping) and STATE writable to HALTED (restoring a
// checkpoint, then RESUME).

`default_nettype none

module wpu_core
    import wpu_isa_pkg::*;
#(
    parameter int CODE_AW    = 16,   // code bytes = 2**CODE_AW
    parameter int STACK_AW   = 12,   // stack slots = 2**STACK_AW (<= 15)
    parameter int CSTACK_AW  = 8,    // call-stack entries
    parameter int GLOBALS_AW = 6,
    parameter int TABLE_AW   = 10,
    parameter int MEM_AW     = 20,   // linear-memory bytes = 2**MEM_AW
    parameter logic [31:0] BUILD_ID = 32'h0  // git hash of the build (BUILD register)
) (
    input  wire         clk,
    input  wire         rst_n,

    input  wire         h_valid,
    input  wire         h_we,
    input  wire  [31:0] h_addr,
    input  wire  [31:0] h_wdata,
    output logic        h_ready,
    output logic [31:0] h_rdata,

    output logic        o_running        // 1 while the context executes
);
    localparam int SW  = STACK_AW + 1;      // width of sp/fp/nloc (can equal the size)
    localparam int CSW = CSTACK_AW + 1;

    // Several registers are wider than the slice used (full ISA fields, 33-bit addresses).
    /* verilator lint_off UNUSEDSIGNAL */
    // ------------------------------------------------------------ registers
    localparam logic [2:0] S_READY = 3'd0, S_RUNNING = 3'd1, S_DONE = 3'd2,
                           S_TRAPPED = 3'd3, S_HOSTCALL = 3'd4, S_HALTED = 3'd5;
    localparam logic [31:0] HOST_RET = 32'hFFFF_FFFF;
    localparam logic [31:0] NULL_PC  = 32'hFFFF_FFFF;

    // register offsets (word-aligned, region 0)
    localparam logic [11:0] R_ID = 12'h000, R_VERSION = 12'h004, R_STATE = 12'h008,
        R_TRAP = 12'h00C, R_TRAP_PC = 12'h010, R_CMD = 12'h014, R_CTRL = 12'h018,
        R_ENTRY = 12'h01C, R_PC = 12'h020, R_FP = 12'h024, R_NLOC = 12'h028, R_SP = 12'h02C,
        R_CSP = 12'h030, R_RET_LO = 12'h034, R_RET_HI = 12'h038, R_FUEL_LO = 12'h03C,
        R_FUEL_HI = 12'h040, R_CODE_LEN = 12'h044, R_STACK_LIM = 12'h048,
        R_CSTACK_LIM = 12'h04C, R_N_GLOBALS = 12'h050, R_TABLE_LEN = 12'h054,
        R_MEM_LO = 12'h058, R_CAP_LO = 12'h060, R_CAP_HI = 12'h064,
        R_HC_KIND = 12'h068, R_HC_IDX = 12'h06C, R_HC_NARGS = 12'h070, R_HC_NRES = 12'h074,
        R_CODE_MAX = 12'h078, R_STACK_MAX = 12'h07C, R_CSTACK_MAX = 12'h080,
        R_GLOBALS_MAX = 12'h084, R_TABLE_MAX = 12'h088, R_MEM_MAX = 12'h08C,
        R_CYC_LO = 12'h090, R_CYC_HI = 12'h094, R_FILL_ADDR = 12'h098, R_FILL_LEN = 12'h09C,
        R_SIG_LO = 12'h0A0, R_SIG_HI = 12'h0A4, R_STOP_LO = 12'h0A8, R_STOP_HI = 12'h0AC,
        R_BUILD = 12'h0B0;
    // INVOKE: call ENTRY with the arguments the host placed on the stack (sp/fp/nloc/csp
    //         set by the host). RESUME: continue after HALTED or a host call.
    // HALT: stop after the current instruction. FILL: zero FILL_LEN bytes of linear
    //       memory from FILL_ADDR (words; the write completes when the fill is done).
    localparam logic [31:0] CMD_INVOKE = 32'd1, CMD_RESUME = 32'd2, CMD_HALT = 32'd3,
                            CMD_FILL = 32'd4;

    logic [2:0]      state;
    logic [4:0]      trap_code;
    logic [31:0]     trap_pc;
    logic [31:0]     pc, next_pc, entry;
    logic [SW-1:0]   sp, fp, nloc;
    logic [CSW-1:0]  csp;
    logic [63:0]     retired, fuel, cycles;
    logic            step_mode, fuel_en, stop_en, halt_req;
    logic [63:0]     sig, stop_at;       // commit signature; stop when retired == stop_at
    logic [31:0]     fill_addr, fill_len;
    // descriptor (written by the trusted host/manager)
    logic [31:0]     code_len;
    logic [SW-1:0]   stack_limit;
    logic [CSW-1:0]  cstack_limit;
    logic [31:0]     n_globals, table_len;
    logic [32:0]     mem_bytes;
    logic [63:0]     import_cap;
    // host-call mailbox
    logic            hc_kind;            // 0 import, 1 memory.grow
    logic [31:0]     hc_idx;
    logic [15:0]     hc_nargs;
    logic [3:0]      hc_nres;

    // ------------------------------------------------------------ micro-states
    typedef enum logic [5:0] {
        U_IDLE, U_F0, U_F1, U_F2, U_F3, U_F4, U_DISP, U_POP, U_POPW, U_EXEC,
        U_LG, U_LGW, U_GG, U_GGW, U_LS, U_GS, U_PUSH, U_RETIRE, U_COMMIT,
        U_MR, U_MRW, U_MW, U_DIV, U_BT1, U_BT2, U_BT3, U_MVR, U_MVW, U_MVDONE,
        U_RETPOP, U_RETW, U_CI, U_CIW, U_CF0, U_CF1, U_CF2, U_CZ, U_CPUSH, U_HCR, U_MUL
    } ustate_t;
    ustate_t us;

    // current instruction
    logic [31:0] w0, ib;
    logic [63:0] imm;
    wire  [9:0]  opc = w0[11:2];
    wire  [3:0]  icls = w0[5:2];
    wire  [5:0]  iop = w0[11:6];
    wire  [3:0]  ik = w0[15:12];
    wire  [15:0] ia = w0[31:16];

    logic [63:0] p0, p1, p2, result;
    logic [1:0]  pop_n, pop_i;
    // memory access
    logic [32:0] ea;
    logic [3:0]  msize, mi;
    logic [63:0] mval;
    // value moves (branch keep/drop, return)
    logic [SW-1:0] mv_src, mv_dst;
    logic [3:0]    mv_n, mv_i;
    logic          mv_ret;              // 1: return sequence, 0: branch
    logic [15:0]   mv_drop;
    logic [31:0]   mv_target;
    // calls
    logic [31:0]   c_target, c_ret, c_nlocals, zcnt;
    logic [15:0]   c_nparams;
    logic          c_invoke;
    logic [SW-1:0] c_newfp;
    // br_table
    logic [35:0]   bt_ent;
    logic [3:0]    bt_k;
    logic [15:0]   bt_a;
    // multiplier (pipelined: inputs, product, 2 more stages, so DSP48 cascades meet timing)
    logic [63:0]   mul_a, mul_b, mul_s0, mul_s1, mul_s2;
    logic [1:0]    mul_cnt;
    // divider
    logic [63:0]   dv_q, dv_r, dv_d;
    logic [6:0]    dv_cnt;
    logic          dv_negq, dv_negr, dv_rem, dv_w64;
    // retire bookkeeping
    logic          r_done;
    logic          st_valid;
    logic [32:0]   st_ea;
    logic [3:0]    st_size;
    logic [63:0]   st_val;

    // ------------------------------------------------------------ memories
    logic            code_en;  logic [3:0] code_we;  logic [CODE_AW-3:0] code_addr;
    logic [31:0]     code_wdata, code_rdata;
    logic            stk_en;   logic [7:0] stk_we;   logic [STACK_AW-1:0] stk_addr;
    logic [63:0]     stk_wdata, stk_rdata;
    logic            cs_en;    logic [7:0] cs_we;    logic [CSTACK_AW-1:0] cs_addr;
    logic [63:0]     cs_wdata, cs_rdata;
    logic            gl_en;    logic [7:0] gl_we;    logic [GLOBALS_AW-1:0] gl_addr;
    logic [63:0]     gl_wdata, gl_rdata;
    logic            tb_en;    logic [7:0] tb_we;    logic [TABLE_AW-1:0] tb_addr;
    logic [63:0]     tb_wdata, tb_rdata;
    logic            mm_en;    logic [3:0] mm_we;    logic [MEM_AW-3:0] mm_addr;
    logic [31:0]     mm_wdata, mm_rdata;

    wpu_ram #(.W(32), .AW(CODE_AW - 2)) u_code (.clk, .en(code_en), .we(code_we),
        .addr(code_addr), .wdata(code_wdata), .rdata(code_rdata));
    wpu_ram #(.W(64), .AW(STACK_AW)) u_stack (.clk, .en(stk_en), .we(stk_we),
        .addr(stk_addr), .wdata(stk_wdata), .rdata(stk_rdata));
    wpu_ram #(.W(64), .AW(CSTACK_AW)) u_cstack (.clk, .en(cs_en), .we(cs_we),
        .addr(cs_addr), .wdata(cs_wdata), .rdata(cs_rdata));
    wpu_ram #(.W(64), .AW(GLOBALS_AW)) u_globals (.clk, .en(gl_en), .we(gl_we),
        .addr(gl_addr), .wdata(gl_wdata), .rdata(gl_rdata));
    wpu_ram #(.W(64), .AW(TABLE_AW)) u_table (.clk, .en(tb_en), .we(tb_we),
        .addr(tb_addr), .wdata(tb_wdata), .rdata(tb_rdata));
    wpu_ram #(.W(32), .AW(MEM_AW - 2)) u_mem (.clk, .en(mm_en), .we(mm_we),
        .addr(mm_addr), .wdata(mm_wdata), .rdata(mm_rdata));

    // ------------------------------------------------------------ helpers
    wire running = state == S_RUNNING;
    assign o_running = running;

    // Limits the manager writes are clamped to the physical RAM sizes (defence in depth).
    function automatic logic [32:0] clamp(input logic [31:0] v, input int aw);
        return (33'(v) > (33'd1 << aw)) ? (33'd1 << aw) : 33'(v);
    endfunction
    wire [33:0] frame_base = 34'(fp) + 34'(nloc);          // fp + nloc
    wire        pop_underflow = {{(34-SW){1'b0}}, sp} <= frame_base;

    // need(n): fewer than n values above the frame's operand base
    function automatic logic need_fail(input logic [SW-1:0] s, input logic [33:0] base,
                                       input logic [33:0] n);
        return {{(34-SW){1'b0}}, s} < base + n;
    endfunction

    function automatic logic [63:0] sx(input logic [63:0] v, input int bits);
        logic [63:0] m;
        m = (bits == 64) ? 64'hFFFF_FFFF_FFFF_FFFF : ((64'd1 << bits) - 64'd1);
        return v[bits-1] ? (v | ~m) : (v & m);
    endfunction

    // integer ALU, comparisons and conversions (everything except div/rem)
    function automatic logic [63:0] alu(input logic [3:0] c, input logic [5:0] o,
                                        input logic [63:0] a_in, input logic [63:0] b_in);
        logic        w;
        logic [63:0] mask, a, b, r;
        logic [5:0]  k;
        int          bits;
        w = o[5];
        bits = w ? 64 : 32;
        mask = w ? 64'hFFFF_FFFF_FFFF_FFFF : 64'h0000_0000_FFFF_FFFF;
        a = a_in & mask;
        b = b_in & mask;
        k = w ? b[5:0] : {1'b0, b[4:0]};
        r = '0;
        if (c == CLS_CMP) begin
            case (o[4:0])
                5'd0:  r = {63'd0, a == 0};
                5'd1:  r = {63'd0, a == b};
                5'd2:  r = {63'd0, a != b};
                5'd3:  r = {63'd0, $signed(sx(a, bits)) <  $signed(sx(b, bits))};
                5'd4:  r = {63'd0, a <  b};
                5'd5:  r = {63'd0, $signed(sx(a, bits)) >  $signed(sx(b, bits))};
                5'd6:  r = {63'd0, a >  b};
                5'd7:  r = {63'd0, $signed(sx(a, bits)) <= $signed(sx(b, bits))};
                5'd8:  r = {63'd0, a <= b};
                5'd9:  r = {63'd0, $signed(sx(a, bits)) >= $signed(sx(b, bits))};
                5'd10: r = {63'd0, a >= b};
                default: r = '0;
            endcase
            return r;
        end
        if (c == CLS_CONV) begin
            case (o)
                6'd0: r = a_in & 64'hFFFF_FFFF;                   // i32.wrap_i64
                6'd1: r = sx(a_in, 32);                           // i64.extend_i32_s
                6'd2: r = a_in & 64'hFFFF_FFFF;                   // i64.extend_i32_u
                6'd3: r = sx(a_in, 8) & 64'hFFFF_FFFF;
                6'd4: r = sx(a_in, 16) & 64'hFFFF_FFFF;
                6'd5: r = sx(a_in, 8);
                6'd6: r = sx(a_in, 16);
                6'd7: r = sx(a_in, 32);
                default: r = '0;
            endcase
            return r;
        end
        // CLS_ALU
        case (o[4:0])
            5'd0: begin                                           // clz
                r = 64'(bits);
                for (int i = 0; i < 64; i++) if (i < bits && a[i]) r = 64'(unsigned'(bits - 1 - i));
            end
            5'd1: begin                                           // ctz
                r = 64'(bits);
                for (int i = 63; i >= 0; i--) if (i < bits && a[i]) r = 64'(i);
            end
            5'd2: begin                                           // popcnt
                r = '0;
                for (int i = 0; i < 64; i++) r = r + {63'd0, a[i]};
            end
            5'd3:  r = a + b;
            5'd4:  r = a - b;
            // 5'd5 (mul): pipelined multiplier, see U_MUL
            5'd10: r = a & b;
            5'd11: r = a | b;
            5'd12: r = a ^ b;
            5'd13: r = a << k;
            5'd14: r = 64'($signed(sx(a, bits)) >>> k);
            5'd15: r = a >> k;
            5'd16: r = (k == 0) ? a : ((a << k) | (a >> (7'(bits) - {1'b0, k})));
            5'd17: r = (k == 0) ? a : ((a >> k) | (a << (7'(bits) - {1'b0, k})));
            default: r = '0;
        endcase
        return r & mask;
    endfunction

    wire is_div = (icls == CLS_ALU) && (iop[4:0] >= 5'd6) && (iop[4:0] <= 5'd9);
    wire is_mul = (icls == CLS_ALU) && (iop[4:0] == 5'd5);
    // one ALU: unary ops take the top of stack, binary ops (a = second popped, b = top)
    wire        alu_unary = (icls == CLS_CONV) || (icls == CLS_ALU && iop[4:0] < 5'd3) ||
                            (icls == CLS_CMP && iop[4:0] == 5'd0);
    wire [63:0] alu_y = alu(icls, iop, alu_unary ? p0 : p1, alu_unary ? 64'd0 : p0);

    always_ff @(posedge clk) begin
        mul_a  <= p1;              // the low bits of a product depend only on the low bits
        mul_b  <= p0;
        mul_s0 <= mul_a * mul_b;
        mul_s1 <= mul_s0;
        mul_s2 <= mul_s1;
    end

    // Commit signature: folds one commit-log line into a 64-bit hash (sw/wpu/model.py
    // commit_sig computes the same from the model's state).
    function automatic logic [63:0] rotl64(input logic [63:0] v, input int n);
        return (v << n) | (v >> (64 - n));
    endfunction
    function automatic logic [63:0] sig_next(
            input logic [63:0] s, input logic [31:0] cpc, input logic [9:0] code,
            input logic [15:0] csp_, input logic tos_v, input logic [63:0] tos,
            input logic stv, input logic [32:0] stea, input logic [3:0] stsz,
            input logic [63:0] stval);
        logic [63:0] a, b, c, d, t;
        a = {cpc, tos_v, stv, 4'd0, code, csp_};
        b = tos_v ? tos : 64'd0;
        c = stv ? {27'd0, stea, stsz} : 64'd0;
        d = stv ? stval : 64'd0;
        t = rotl64(s, 7) ^ a;
        t = t + b;
        t = rotl64(t, 17) ^ (c << 20);
        return t + d;
    endfunction
    wire [32:0] ea_i = ea + 33'(mi);              // address of the current byte

    // ------------------------------------------------------------ host port state
    logic [1:0]  hs;                 // 0 idle, 1 RAM access, 2 RAM data, 3 fill
    logic        hq_we;
    logic [31:0] hq_addr, hq_wdata;
    wire  [7:0]  h_region = h_addr[31:24];
    wire  [7:0]  hq_region = hq_addr[31:24];

    /* verilator lint_on UNUSEDSIGNAL */
    // ------------------------------------------------------------ RAM port requests
    // The core owns every RAM while RUNNING; otherwise the host does.
    always_comb begin
        code_en = 0; code_we = '0; code_addr = '0; code_wdata = '0;
        stk_en = 0;  stk_we = '0;  stk_addr = '0;  stk_wdata = '0;
        cs_en = 0;   cs_we = '0;   cs_addr = '0;   cs_wdata = '0;
        gl_en = 0;   gl_we = '0;   gl_addr = '0;   gl_wdata = '0;
        tb_en = 0;   tb_we = '0;   tb_addr = '0;   tb_wdata = '0;
        mm_en = 0;   mm_we = '0;   mm_addr = '0;   mm_wdata = '0;
        if (running) begin
            case (us)
                U_F0: if (pc[1:0] == 0 && {1'b0, pc} + 33'd4 <= {1'b0, code_len}) begin
                    code_en = 1; code_addr = pc[CODE_AW-1:2];
                end
                U_F1: if ({1'b0, pc} + 33'd8 <= {1'b0, code_len}) begin
                    code_en = 1; code_addr = pc[CODE_AW-1:2] + 1'b1;
                end
                U_F2: if ({1'b0, pc} + 33'd16 <= {1'b0, code_len}) begin
                    code_en = 1; code_addr = pc[CODE_AW-1:2] + (CODE_AW-2)'(2);
                end
                U_F3: begin code_en = 1; code_addr = pc[CODE_AW-1:2] + (CODE_AW-2)'(3); end
                U_POP: if (!pop_underflow) begin
                    stk_en = 1; stk_addr = STACK_AW'(sp - 1'b1);
                end
                U_LG: begin stk_en = 1; stk_addr = STACK_AW'(fp + SW'(ib)); end
                U_LS: begin stk_en = 1; stk_we = '1; stk_addr = STACK_AW'(fp + SW'(ib));
                            stk_wdata = p0; end
                U_GG: begin gl_en = 1; gl_addr = GLOBALS_AW'(ib); end
                U_GS: begin gl_en = 1; gl_we = '1; gl_addr = GLOBALS_AW'(ib); gl_wdata = p0; end
                U_PUSH: if (sp < stack_limit) begin
                    stk_en = 1; stk_we = '1; stk_addr = STACK_AW'(sp); stk_wdata = result;
                end
                U_RETIRE: if ({{(34-SW){1'b0}}, sp} > frame_base) begin
                    stk_en = 1; stk_addr = STACK_AW'(sp - 1'b1);
                end
                U_MR: begin mm_en = 1; mm_addr = ea_i[MEM_AW-1:2]; end
                U_MW: begin
                    mm_en = 1;
                    mm_addr = ea_i[MEM_AW-1:2];
                    mm_we = 4'b0001 << ea_i[1:0];
                    mm_wdata = {4{mval[mi*8 +: 8]}};
                end
                U_BT1: begin code_en = 1; code_addr = bt_ent[CODE_AW-1:2]; end
                U_BT2: begin code_en = 1; code_addr = bt_ent[CODE_AW-1:2] + 1'b1; end
                U_MVR: begin stk_en = 1; stk_addr = STACK_AW'(mv_src + SW'(mv_i)); end
                U_MVW: begin stk_en = 1; stk_we = '1; stk_addr = STACK_AW'(mv_dst + SW'(mv_i));
                             stk_wdata = stk_rdata; end
                U_RETPOP: if (csp != 0) begin cs_en = 1; cs_addr = CSTACK_AW'(csp - 1'b1); end
                U_CI: begin tb_en = 1; tb_addr = TABLE_AW'(p0[31:0]); end
                U_CF0: if (c_target[1:0] == 0 && {1'b0, c_target} + 33'd8 <= {1'b0, code_len}) begin
                    code_en = 1; code_addr = c_target[CODE_AW-1:2];
                end
                U_CF1: begin code_en = 1; code_addr = c_target[CODE_AW-1:2] + 1'b1; end
                U_CZ: if (zcnt != 0) begin
                    stk_en = 1; stk_we = '1; stk_addr = STACK_AW'(sp); stk_wdata = '0;
                end
                U_CPUSH: begin
                    cs_en = 1; cs_we = '1; cs_addr = CSTACK_AW'(csp);
                    cs_wdata = {16'(nloc), 16'(fp), c_ret};
                end
                default: ;
            endcase
        end else if (hs == 2'd3) begin
            if (fill_len != 0) begin
                mm_en = 1; mm_we = 4'hF; mm_addr = fill_addr[MEM_AW-1:2]; mm_wdata = '0;
            end
        end else if (hs == 2'd1) begin
            case (hq_region)
                8'h01: begin code_en = 1; code_we = {4{hq_we}}; code_addr = hq_addr[CODE_AW-1:2];
                             code_wdata = hq_wdata; end
                8'h02: begin stk_en = 1; stk_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00;
                             stk_addr = hq_addr[STACK_AW+2:3]; stk_wdata = {2{hq_wdata}}; end
                8'h03: begin cs_en = 1; cs_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00;
                             cs_addr = hq_addr[CSTACK_AW+2:3]; cs_wdata = {2{hq_wdata}}; end
                8'h04: begin gl_en = 1; gl_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00;
                             gl_addr = hq_addr[GLOBALS_AW+2:3]; gl_wdata = {2{hq_wdata}}; end
                8'h05: begin tb_en = 1; tb_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00;
                             tb_addr = hq_addr[TABLE_AW+2:3]; tb_wdata = {2{hq_wdata}}; end
                8'h08: begin mm_en = 1; mm_we = {4{hq_we}}; mm_addr = hq_addr[MEM_AW-1:2];
                             mm_wdata = hq_wdata; end
                default: ;
            endcase
        end
    end

    // ------------------------------------------------------------ host register read
    function automatic logic [31:0] reg_read(input logic [11:0] a);
        case (a)
            R_ID:          return 32'h5750_5531;          // "WPU1"
            R_VERSION:     return 32'h0000_0003;          // M3
            R_STATE:       return {29'd0, state};
            R_TRAP:        return {27'd0, trap_code};
            R_TRAP_PC:     return trap_pc;
            R_CTRL:        return {29'd0, stop_en, fuel_en, step_mode};
            R_ENTRY:       return entry;
            R_PC:          return pc;
            R_FP:          return 32'(fp);
            R_NLOC:        return 32'(nloc);
            R_SP:          return 32'(sp);
            R_CSP:         return 32'(csp);
            R_RET_LO:      return retired[31:0];
            R_RET_HI:      return retired[63:32];
            R_FUEL_LO:     return fuel[31:0];
            R_FUEL_HI:     return fuel[63:32];
            R_CODE_LEN:    return code_len;
            R_STACK_LIM:   return 32'(stack_limit);
            R_CSTACK_LIM:  return 32'(cstack_limit);
            R_N_GLOBALS:   return n_globals;
            R_TABLE_LEN:   return table_len;
            R_MEM_LO:      return mem_bytes[31:0];
            R_CAP_LO:      return import_cap[31:0];
            R_CAP_HI:      return import_cap[63:32];
            R_HC_KIND:     return {31'd0, hc_kind};
            R_HC_IDX:      return hc_idx;
            R_HC_NARGS:    return {16'd0, hc_nargs};
            R_HC_NRES:     return {28'd0, hc_nres};
            R_CODE_MAX:    return 32'(1) << CODE_AW;
            R_STACK_MAX:   return 32'(1) << STACK_AW;
            R_CSTACK_MAX:  return 32'(1) << CSTACK_AW;
            R_GLOBALS_MAX: return 32'(1) << GLOBALS_AW;
            R_TABLE_MAX:   return 32'(1) << TABLE_AW;
            R_MEM_MAX:     return 32'(1) << MEM_AW;
            R_CYC_LO:      return cycles[31:0];
            R_CYC_HI:      return cycles[63:32];
            R_FILL_ADDR:   return fill_addr;
            R_FILL_LEN:    return fill_len;
            R_SIG_LO:      return sig[31:0];
            R_SIG_HI:      return sig[63:32];
            R_STOP_LO:     return stop_at[31:0];
            R_STOP_HI:     return stop_at[63:32];
            R_BUILD:       return BUILD_ID;
            default:       return 32'd0;
        endcase
    endfunction

    // ------------------------------------------------------------ main sequential logic
    task automatic trap(input logic [4:0] code);
        state     <= S_TRAPPED;
        trap_code <= code;
        trap_pc   <= pc;
        us        <= U_IDLE;
    endtask

    // start the call sequence (CALL, CALL_INDIRECT, host INVOKE)
    task automatic start_call(input logic [31:0] target, input logic [31:0] ret,
                              input logic invoke);
        c_target <= target;
        c_ret    <= ret;
        c_invoke <= invoke;
        us       <= U_CF0;
    endtask

    // start a taken branch with keep/drop
    task automatic branch(input logic [3:0] k, input logic [15:0] d, input logic [31:0] t);
        if (d == 0) begin
            next_pc <= t;
            us      <= U_RETIRE;
        end else if (need_fail(sp, frame_base, 34'(k) + 34'(d))) begin
            trap(TRAP_STACK_UNDERFLOW);
        end else begin
            mv_src    <= sp - SW'(k);
            mv_dst    <= sp - SW'(k) - SW'(d);
            mv_n      <= k;
            mv_i      <= 0;
            mv_ret    <= 0;
            mv_drop   <= d;
            mv_target <= t;
            us        <= (k == 0) ? U_MVDONE : U_MVR;
        end
    endtask

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            state <= S_READY; trap_code <= '0; trap_pc <= '0;
            pc <= '0; next_pc <= '0; entry <= '0;
            sp <= '0; fp <= '0; nloc <= '0; csp <= '0;
            retired <= '0; fuel <= '0; cycles <= '0;
            step_mode <= 0; fuel_en <= 0; stop_en <= 0; halt_req <= 0;
            fill_addr <= '0; fill_len <= '0; sig <= '0; stop_at <= '0;
            code_len <= '0; stack_limit <= '0; cstack_limit <= '0;
            n_globals <= '0; table_len <= '0; mem_bytes <= '0; import_cap <= '0;
            hc_kind <= 0; hc_idx <= '0; hc_nargs <= '0; hc_nres <= '0;
            us <= U_IDLE; hs <= '0; h_ready <= 0; h_rdata <= '0;
            st_valid <= 0; r_done <= 0;
        end else begin
            cycles  <= cycles + 1;
            h_ready <= 0;

            // ------------------------------------------------ host port
            if (h_valid && !h_ready && hs == 0) begin
                if (h_region == 8'h00) begin
                    h_rdata <= reg_read(h_addr[11:0]);
                    h_ready <= 1;
                    if (h_we && h_addr[11:0] == R_CMD) begin
                        if (h_wdata == CMD_HALT && running) halt_req <= 1;
                        else if (h_wdata == CMD_INVOKE && !running) begin
                            state    <= S_RUNNING;
                            halt_req <= 0;
                            pc       <= HOST_RET;      // traps during the call report pc -1
                            start_call(entry, HOST_RET, 1'b1);
                        end else if (h_wdata == CMD_RESUME && state == S_HALTED) begin
                            state <= S_RUNNING; halt_req <= 0; us <= U_F0;
                        end else if (h_wdata == CMD_RESUME && state == S_HOSTCALL) begin
                            state <= S_RUNNING; halt_req <= 0; us <= U_HCR;
                        end else if (h_wdata == CMD_FILL && !running) begin
                            hs <= 2'd3;
                            h_ready <= 0;          // acknowledged when the fill completes
                        end
                    end else if (h_we && !running) begin
                        case (h_addr[11:0])
                            R_CTRL:       begin step_mode <= h_wdata[0]; fuel_en <= h_wdata[1];
                                                stop_en <= h_wdata[2]; end
                            R_ENTRY:      entry <= h_wdata;
                            R_PC:         pc <= h_wdata;
                            R_FP:         fp <= SW'(h_wdata);
                            R_NLOC:       nloc <= SW'(h_wdata);
                            R_SP:         sp <= SW'(h_wdata);
                            R_CSP:        csp <= CSW'(h_wdata);
                            R_RET_LO:     retired[31:0] <= h_wdata;
                            R_RET_HI:     retired[63:32] <= h_wdata;
                            R_FUEL_LO:    fuel[31:0] <= h_wdata;
                            R_FUEL_HI:    fuel[63:32] <= h_wdata;
                            R_CODE_LEN:   code_len <= 32'(clamp(h_wdata, CODE_AW));
                            R_STACK_LIM:  stack_limit <= SW'(clamp(h_wdata, STACK_AW));
                            R_CSTACK_LIM: cstack_limit <= CSW'(clamp(h_wdata, CSTACK_AW));
                            R_N_GLOBALS:  n_globals <= 32'(clamp(h_wdata, GLOBALS_AW));
                            R_TABLE_LEN:  table_len <= 32'(clamp(h_wdata, TABLE_AW));
                            R_MEM_LO:     mem_bytes <= clamp(h_wdata, MEM_AW);
                            R_FILL_ADDR:  fill_addr <= {h_wdata[31:2], 2'b00};
                            R_FILL_LEN:   fill_len <= {h_wdata[31:2], 2'b00};
                            R_CAP_LO:     import_cap[31:0] <= h_wdata;
                            R_CAP_HI:     import_cap[63:32] <= h_wdata;
                            R_SIG_LO:     sig[31:0] <= h_wdata;
                            R_SIG_HI:     sig[63:32] <= h_wdata;
                            R_STOP_LO:    stop_at[31:0] <= h_wdata;
                            R_STOP_HI:    stop_at[63:32] <= h_wdata;
                            // READY, or HALTED to continue at PC with RESUME (checkpoints)
                            R_STATE:      if (h_wdata[2:0] == S_READY || h_wdata[2:0] == S_HALTED)
                                              state <= h_wdata[2:0];
                            default: ;
                        endcase
                    end
                end else if (running) begin
                    h_rdata <= 32'd0;          // memories are busy: read 0, ignore writes
                    h_ready <= 1;
                end else begin
                    hq_we <= h_we; hq_addr <= h_addr; hq_wdata <= h_wdata;
                    hs <= 2'd1;
                end
            end else if (hs == 2'd1) begin
                hs <= 2'd2;
            end else if (hs == 2'd3) begin
                if (fill_len == 0) begin
                    h_ready <= 1;
                    hs <= 2'd0;
                end else begin
                    fill_addr <= fill_addr + 32'd4;
                    fill_len  <= fill_len - 32'd4;
                end
            end else if (hs == 2'd2) begin
                case (hq_region)
                    8'h01: h_rdata <= code_rdata;
                    8'h02: h_rdata <= hq_addr[2] ? stk_rdata[63:32] : stk_rdata[31:0];
                    8'h03: h_rdata <= hq_addr[2] ? cs_rdata[63:32] : cs_rdata[31:0];
                    8'h04: h_rdata <= hq_addr[2] ? gl_rdata[63:32] : gl_rdata[31:0];
                    8'h05: h_rdata <= hq_addr[2] ? tb_rdata[63:32] : tb_rdata[31:0];
                    8'h08: h_rdata <= mm_rdata;
                    default: h_rdata <= 32'd0;
                endcase
                h_ready <= 1;
                hs <= 2'd0;
            end

            // ------------------------------------------------ core
            if (running) begin
                case (us)
                    U_F0: begin
                        if (pc[1:0] != 0 || {1'b0, pc} + 33'd4 > {1'b0, code_len})
                            trap(TRAP_CODE_OOB);
                        else
                            us <= U_F1;
                        st_valid <= 0;
                        r_done   <= 0;
                    end
                    U_F1: begin
                        w0 <= code_rdata;
                        if (code_rdata[1:0] != LEN_64 && code_rdata[1:0] != LEN_128)
                            trap(TRAP_ILLEGAL_OP);
                        else if ({1'b0, pc} + (code_rdata[1:0] == LEN_128 ? 33'd16 : 33'd8)
                                 > {1'b0, code_len})
                            trap(TRAP_CODE_OOB);
                        else if (!op_valid(code_rdata[11:2]) ||
                                 op_is128(code_rdata[11:2]) != (code_rdata[1:0] == LEN_128))
                            trap(TRAP_ILLEGAL_OP);
                        else
                            us <= U_F2;
                    end
                    U_F2: begin
                        ib  <= code_rdata;
                        imm <= '0;
                        us  <= (w0[1:0] == LEN_128) ? U_F3 : U_DISP;
                    end
                    U_F3: begin imm[31:0] <= code_rdata; us <= U_F4; end
                    U_F4: begin imm[63:32] <= code_rdata; us <= U_DISP; end

                    // ---------------------------------------- dispatch
                    U_DISP: begin
                        next_pc <= pc + ((w0[1:0] == LEN_128) ? 32'd16 : 32'd8);
                        pop_i   <= 0;
                        if (fuel_en && fuel == 0) begin
                            trap(TRAP_FUEL);
                        end else begin
                            pop_n <= 0;
                            us    <= U_EXEC;
                            case (icls)
                                CLS_ALU: begin pop_n <= (iop[4:0] < 3) ? 2'd1 : 2'd2; us <= U_POP; end
                                CLS_CMP: begin pop_n <= (iop[4:0] == 0) ? 2'd1 : 2'd2; us <= U_POP; end
                                CLS_CONV, CLS_LOAD: begin pop_n <= 2'd1; us <= U_POP; end
                                CLS_STORE: begin pop_n <= 2'd2; us <= U_POP; end
                                CLS_VAR: begin
                                    if ((opc == OPC_LOCAL_GET || opc == OPC_LOCAL_SET ||
                                         opc == OPC_LOCAL_TEE) && {1'b0, ib} >= 33'(nloc))
                                        trap(TRAP_LOCAL_OOB);
                                    else if ((opc == OPC_GLOBAL_GET || opc == OPC_GLOBAL_SET) &&
                                             ib >= n_globals)
                                        trap(TRAP_GLOBAL_OOB);
                                    else if (opc == OPC_LOCAL_SET || opc == OPC_LOCAL_TEE ||
                                             opc == OPC_GLOBAL_SET) begin
                                        pop_n <= 2'd1; us <= U_POP;
                                    end
                                end
                                default: begin   // CLS_CTRL
                                    case (opc)
                                        OPC_UNREACHABLE: trap(TRAP_UNREACHABLE);
                                        OPC_ENTER:       trap(TRAP_ILLEGAL_OP);
                                        OPC_BRK: begin state <= S_HALTED; us <= U_IDLE; end
                                        OPC_BR_IF, OPC_BR_UNLESS, OPC_BR_TABLE, OPC_CALL_INDIRECT,
                                        OPC_DROP, OPC_MEMORY_GROW: begin pop_n <= 2'd1; us <= U_POP; end
                                        OPC_SELECT: begin pop_n <= 2'd3; us <= U_POP; end
                                        OPC_HOSTCALL: begin
                                            if (ib >= 32'd64 || !import_cap[ib[5:0]])
                                                trap(TRAP_IMPORT_DENIED);
                                            else if (need_fail(sp, frame_base, 34'(ia)))
                                                trap(TRAP_STACK_UNDERFLOW);
                                            else begin
                                                sp       <= sp - SW'(ia);
                                                hc_kind  <= 0;
                                                hc_idx   <= ib;
                                                hc_nargs <= ia;
                                                hc_nres  <= ik;
                                                state    <= S_HOSTCALL;
                                                us       <= U_IDLE;
                                            end
                                        end
                                        default: ;
                                    endcase
                                end
                            endcase
                        end
                    end

                    U_POP: begin
                        if (pop_underflow) trap(TRAP_STACK_UNDERFLOW);
                        else begin sp <= sp - 1'b1; us <= U_POPW; end
                    end
                    U_POPW: begin
                        case (pop_i)
                            2'd0: p0 <= stk_rdata;
                            2'd1: p1 <= stk_rdata;
                            default: p2 <= stk_rdata;
                        endcase
                        pop_i <= pop_i + 1'b1;
                        us <= (pop_i + 1'b1 < pop_n) ? U_POP : U_EXEC;
                    end

                    // ---------------------------------------- execute
                    U_EXEC: begin
                        case (icls)
                            CLS_ALU, CLS_CMP, CLS_CONV: begin
                                if (is_mul) begin
                                    mul_cnt <= 2'd3;
                                    us      <= U_MUL;
                                end else if (is_div) begin
                                    // a = p1 (second popped), b = p0 (top)
                                    logic [63:0] a, b, mask;
                                    logic w, sgn;
                                    w = iop[5];
                                    mask = w ? 64'hFFFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF;
                                    a = p1 & mask;
                                    b = p0 & mask;
                                    sgn = (iop[4:0] == 5'd6) || (iop[4:0] == 5'd8);
                                    if (b == 0) trap(TRAP_DIV_ZERO);
                                    else if (iop[4:0] == 5'd6 &&
                                             a == (w ? 64'h8000_0000_0000_0000 : 64'h8000_0000) &&
                                             b == mask)
                                        trap(TRAP_INT_OVERFLOW);
                                    else begin
                                        logic an, bn;
                                        an = sgn && (w ? a[63] : a[31]);
                                        bn = sgn && (w ? b[63] : b[31]);
                                        dv_q    <= an ? ((~a + 1) & mask) : a;   // |a| -> shifts into quotient
                                        dv_d    <= bn ? ((~b + 1) & mask) : b;
                                        dv_r    <= '0;
                                        dv_cnt  <= 7'd64;
                                        dv_negq <= an ^ bn;
                                        dv_negr <= an;
                                        dv_rem  <= (iop[4:0] >= 5'd8);
                                        dv_w64  <= w;
                                        us      <= U_DIV;
                                    end
                                end else begin
                                    result <= alu_y;
                                    us <= U_PUSH;
                                end
                            end
                            CLS_VAR: begin
                                case (opc)
                                    OPC_LOCAL_GET:  us <= U_LG;
                                    OPC_LOCAL_SET, OPC_LOCAL_TEE: us <= U_LS;
                                    OPC_GLOBAL_GET: us <= U_GG;
                                    OPC_GLOBAL_SET: us <= U_GS;
                                    OPC_I32_CONST:  begin result <= {32'd0, ib}; us <= U_PUSH; end
                                    default:        begin result <= imm; us <= U_PUSH; end   // I64_CONST
                                endcase
                            end
                            CLS_LOAD, CLS_STORE: begin
                                /* verilator lint_off UNUSEDSIGNAL */
                                logic [63:0] addr;
                                /* verilator lint_on UNUSEDSIGNAL */
                                logic [32:0] e;
                                addr = (icls == CLS_LOAD) ? p0 : p1;
                                e = {1'b0, addr[31:0]} + {1'b0, ib};
                                ea    <= e;
                                msize <= 4'd1 << iop[1:0];
                                mi    <= 0;
                                mval  <= (icls == CLS_STORE) ? p0 : 64'd0;
                                if ({1'b0, e} + 34'(4'd1 << iop[1:0]) > {1'b0, mem_bytes})
                                    trap(TRAP_OOB_MEMORY);
                                else
                                    us <= (icls == CLS_LOAD) ? U_MR : U_MW;
                            end
                            default: begin   // CLS_CTRL
                                case (opc)
                                    OPC_NOP, OPC_DROP: us <= U_RETIRE;
                                    OPC_BR:        branch(ik, ia, ib);
                                    OPC_BR_IF:     if (p0[31:0] != 0) branch(ik, ia, ib); else us <= U_RETIRE;
                                    OPC_BR_UNLESS: if (p0[31:0] == 0) branch(ik, ia, ib); else us <= U_RETIRE;
                                    OPC_BR_TABLE: begin
                                        logic [31:0] idx;
                                        logic [35:0] ent;
                                        idx = (p0[31:0] < ib) ? p0[31:0] : ib;
                                        ent = 36'(pc) + 36'd8 + {idx, 3'b000};
                                        bt_ent <= ent;
                                        if (ent + 36'd8 > 36'(code_len)) trap(TRAP_CODE_OOB);
                                        else us <= U_BT1;
                                    end
                                    OPC_RETURN: begin
                                        if (need_fail(sp, frame_base, 34'(ik)))
                                            trap(TRAP_STACK_UNDERFLOW);
                                        else begin
                                            mv_src <= sp - SW'(ik);
                                            mv_dst <= fp;
                                            mv_n   <= ik;
                                            mv_i   <= 0;
                                            mv_ret <= 1;
                                            us     <= (ik == 0) ? U_MVDONE : U_MVR;
                                        end
                                    end
                                    OPC_CALL: start_call(ib, next_pc, 1'b0);
                                    OPC_CALL_INDIRECT: begin
                                        if (p0[31:0] >= table_len) trap(TRAP_INDIRECT_OOB);
                                        else us <= U_CI;
                                    end
                                    OPC_SELECT: begin
                                        result <= (p0[31:0] != 0) ? p2 : p1;
                                        us <= U_PUSH;
                                    end
                                    OPC_MEMORY_SIZE: begin
                                        result <= {47'd0, mem_bytes[32:16]};
                                        us <= U_PUSH;
                                    end
                                    OPC_MEMORY_GROW: begin
                                        // host-assisted: the delta stays in stack[sp]
                                        hc_kind  <= 1;
                                        hc_idx   <= 0;
                                        hc_nargs <= 16'd1;
                                        hc_nres  <= 4'd1;
                                        state    <= S_HOSTCALL;
                                        us       <= U_IDLE;
                                    end
                                    default: trap(TRAP_ILLEGAL_OP);
                                endcase
                            end
                        endcase
                    end

                    U_LG:  us <= U_LGW;
                    U_LGW: begin result <= stk_rdata; us <= U_PUSH; end
                    U_GG:  us <= U_GGW;
                    U_GGW: begin result <= gl_rdata; us <= U_PUSH; end
                    U_LS: begin
                        if (opc == OPC_LOCAL_TEE) begin result <= p0; us <= U_PUSH; end
                        else us <= U_RETIRE;
                    end
                    U_GS: us <= U_RETIRE;

                    U_PUSH: begin
                        if (sp >= stack_limit) trap(TRAP_STACK_OVERFLOW);
                        else begin sp <= sp + 1'b1; us <= U_RETIRE; end
                    end

                    // ---------------------------------------- memory (byte-serial)
                    U_MR: us <= U_MRW;
                    U_MRW: begin
                        logic [63:0] v;
                        v = mval | (64'(mm_rdata[ea_i[1:0]*8 +: 8]) << (mi * 8));
                        mval <= v;
                        if (mi + 1'b1 == msize) begin
                            logic [63:0] r;
                            r = iop[2] ? sx(v, 8 * int'(msize)) : v;
                            result <= iop[3] ? r : (r & 64'hFFFF_FFFF);
                            us <= U_PUSH;
                        end else begin
                            mi <= mi + 1'b1;
                            us <= U_MR;
                        end
                    end
                    U_MW: begin
                        if (mi + 1'b1 == msize) begin
                            st_valid <= 1;
                            st_ea    <= ea;
                            st_size  <= msize;
                            st_val   <= (msize == 8) ? mval : (mval & ((64'd1 << (msize * 8)) - 1));
                            us <= U_RETIRE;
                        end else mi <= mi + 1'b1;
                    end

                    U_MUL: begin
                        if (mul_cnt != 0) mul_cnt <= mul_cnt - 1'b1;
                        else begin
                            result <= iop[5] ? mul_s2 : {32'd0, mul_s2[31:0]};
                            us <= U_PUSH;
                        end
                    end

                    // ---------------------------------------- divider (restoring)
                    U_DIV: begin
                        if (dv_cnt != 0) begin
                            logic [64:0] rr;
                            rr = {dv_r, dv_q[63]};
                            if (rr >= {1'b0, dv_d}) begin
                                dv_r <= 64'(rr - {1'b0, dv_d});
                                dv_q <= {dv_q[62:0], 1'b1};
                            end else begin
                                dv_r <= rr[63:0];
                                dv_q <= {dv_q[62:0], 1'b0};
                            end
                            dv_cnt <= dv_cnt - 1'b1;
                        end else begin
                            logic [63:0] r, mask;
                            mask = dv_w64 ? 64'hFFFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF;
                            r = dv_rem ? (dv_negr ? ~dv_r + 1 : dv_r)
                                       : (dv_negq ? ~dv_q + 1 : dv_q);
                            result <= r & mask;
                            us <= U_PUSH;
                        end
                    end

                    // ---------------------------------------- br_table
                    U_BT1: us <= U_BT2;
                    U_BT2: begin bt_k <= code_rdata[15:12]; bt_a <= code_rdata[31:16]; us <= U_BT3; end
                    U_BT3: branch(bt_k, bt_a, code_rdata);

                    // ---------------------------------------- value moves
                    U_MVR: us <= U_MVW;
                    U_MVW: begin
                        if (mv_i + 1'b1 == mv_n) us <= U_MVDONE;
                        else begin mv_i <= mv_i + 1'b1; us <= U_MVR; end
                    end
                    U_MVDONE: begin
                        if (!mv_ret) begin
                            sp      <= sp - SW'(mv_drop);
                            next_pc <= mv_target;
                            us      <= U_RETIRE;
                        end else begin
                            sp <= fp + SW'(mv_n);
                            us <= U_RETPOP;
                        end
                    end
                    U_RETPOP: begin
                        if (csp == 0) trap(TRAP_STACK_UNDERFLOW);   // no frame to return to
                        else begin csp <= csp - 1'b1; us <= U_RETW; end
                    end
                    U_RETW: begin
                        fp   <= SW'(cs_rdata[47:32]);
                        nloc <= SW'(cs_rdata[63:48]);
                        if (cs_rdata[31:0] == HOST_RET) begin
                            r_done  <= 1;
                            next_pc <= pc;
                        end else
                            next_pc <= cs_rdata[31:0];
                        us <= U_RETIRE;
                    end

                    // ---------------------------------------- calls
                    U_CI: us <= U_CIW;
                    U_CIW: begin
                        if (tb_rdata[31:0] == NULL_PC) trap(TRAP_INDIRECT_NULL);
                        else if ({16'd0, tb_rdata[47:32]} != ib) trap(TRAP_INDIRECT_TYPE);
                        else start_call(tb_rdata[31:0], next_pc, 1'b0);
                    end
                    U_CF0: begin
                        if (c_target[1:0] != 0 || {1'b0, c_target} + 33'd8 > {1'b0, code_len})
                            trap(TRAP_BAD_CALL_TARGET);
                        else us <= U_CF1;
                    end
                    U_CF1: begin
                        if (code_rdata[11:0] != {OPC_ENTER, LEN_64}) trap(TRAP_BAD_CALL_TARGET);
                        else begin c_nparams <= code_rdata[31:16]; us <= U_CF2; end
                    end
                    U_CF2: begin
                        if (csp >= cstack_limit) trap(TRAP_CALL_DEPTH);
                        else if (need_fail(sp, frame_base, 34'(c_nparams))) trap(TRAP_STACK_UNDERFLOW);
                        else if ({1'b0, 33'(sp)} + {2'b0, code_rdata} > 34'(stack_limit))
                            trap(TRAP_STACK_OVERFLOW);
                        else begin
                            c_nlocals <= code_rdata;
                            zcnt      <= code_rdata;
                            c_newfp   <= sp - SW'(c_nparams);
                            us        <= U_CZ;
                        end
                    end
                    U_CZ: begin
                        if (zcnt != 0) begin sp <= sp + 1'b1; zcnt <= zcnt - 1; end
                        else us <= U_CPUSH;
                    end
                    U_CPUSH: begin
                        csp     <= csp + 1'b1;
                        fp      <= c_newfp;
                        nloc    <= SW'(c_nparams) + SW'(c_nlocals);
                        next_pc <= c_target + 32'd8;
                        if (c_invoke) begin
                            // INVOKE: the frame is set up, nothing has retired. With step
                            // (or a stop at the current count) halt at the entry.
                            pc <= c_target + 32'd8;
                            if (step_mode || (stop_en && retired == stop_at)) begin
                                state <= S_HALTED; us <= U_IDLE;
                            end else
                                us <= U_F0;
                        end else
                            us <= U_RETIRE;
                    end

                    // ---------------------------------------- host-call completion
                    U_HCR: begin
                        if ({1'b0, 33'(sp)} + 34'(hc_nres) > 34'(stack_limit))
                            trap(TRAP_STACK_OVERFLOW);
                        else begin
                            sp <= sp + SW'(hc_nres);
                            us <= U_RETIRE;
                        end
                    end

                    // ---------------------------------------- retire
                    U_RETIRE: begin
                        retired <= retired + 1;
                        if (fuel_en) fuel <= fuel - 1;
                        us <= U_COMMIT;
                    end
                    U_COMMIT: begin
`ifdef WPU_TRACE
                        trace_line();
`endif
                        sig <= sig_next(sig, pc, opc, 16'(sp),
                                        {{(34-SW){1'b0}}, sp} > frame_base, stk_rdata,
                                        st_valid, st_ea, st_size, st_val);
                        pc <= next_pc;
                        if (r_done) begin
                            state <= S_DONE; us <= U_IDLE;
                        end else if (step_mode || halt_req || (stop_en && retired == stop_at)) begin
                            state <= S_HALTED; us <= U_IDLE; halt_req <= 0;
                        end else
                            us <= U_F0;
                    end
                    default: us <= U_IDLE;
                endcase
            end
        end
    end

`ifdef WPU_TRACE
    // ------------------------------------------------------------ commit log (simulation)
    // Same format as sw/wpu/model.py:
    //   <retired> <pc> <MNEMONIC> sp=<sp> tos=<hex|-> [M[<ea>]/<size>=<value>]
    integer trace_fd = 0;
    initial begin
        string fname;
        if ($value$plusargs("WPU_TRACE=%s", fname)) trace_fd = $fopen(fname, "w");
    end
    task automatic trace_line();
        string tos, st;
        if (trace_fd == 0) return;
        tos = ({{(34-SW){1'b0}}, sp} > frame_base) ? $sformatf("%0h", stk_rdata) : "-";
        st  = st_valid ? $sformatf(" M[%0h]/%0d=%0h", st_ea, st_size, st_val) : "";
        $fwrite(trace_fd, "%0d %0h %s sp=%0d tos=%s%s\n", retired, pc, op_name(opc), sp, tos, st);
    endtask
    // flush when the context stops, so the host sees the complete log
    logic was_running;
    always_ff @(posedge clk) begin
        was_running <= running;
        if (was_running && !running && trace_fd != 0) $fflush(trace_fd);
    end
`endif

`ifndef SYNTHESIS
    // ------------------------------------------------------------ "no escape" assertions
    // While running, every RAM access the core makes must stay inside the limits the
    // manager set in the descriptor, whatever the image contains (D-008, D-009).
    always_ff @(posedge clk) if (rst_n && running) begin
        if (code_en) assert ({code_addr, 2'b00} < CODE_AW'(code_len) || code_len >= (32'd1 << CODE_AW))
            else $error("ESCAPE: code read at %0h, code_len %0h", {code_addr, 2'b00}, code_len);
        if (stk_en) assert (SW'(stk_addr) < stack_limit)
            else $error("ESCAPE: stack access at %0d, limit %0d", stk_addr, stack_limit);
        if (cs_en) assert (CSW'(cs_addr) < cstack_limit)
            else $error("ESCAPE: call-stack access at %0d, limit %0d", cs_addr, cstack_limit);
        if (gl_en) assert (32'(gl_addr) < n_globals)
            else $error("ESCAPE: global %0d, n_globals %0d", gl_addr, n_globals);
        if (tb_en) assert (32'(tb_addr) < table_len)
            else $error("ESCAPE: table entry %0d, table_len %0d", tb_addr, table_len);
        if (mm_en) assert (33'({mm_addr, 2'b00}) < mem_bytes)
            else $error("ESCAPE: memory word at %0h, mem_bytes %0h", {mm_addr, 2'b00}, mem_bytes);
    end
`endif
endmodule

`default_nettype wire
