// wpu_core: WPU core (M4): NCTX hardware contexts on one multi-cycle core.
//
// Executes WPU images exactly like sw/wpu/model.py: same state, same checks in the
// same order, same trap codes (docs/isa.md). Verified in lockstep against the model
// through the simulation commit log (WPU_TRACE) and, on the board, the commit
// signature (SIG).
//
// Contexts (docs/core.md §2):
// - Each context has an architectural state (pc, sp, counters, mailbox: `arch_t`) and
//   a host-written descriptor (regions, capabilities, controls: `desc_t`), kept in two
//   small banks. The core works on an active copy (`a`, `d`); a context switch saves
//   `a` and loads the next context in one cycle. The descriptor bank is written only by
//   the host, never by the core.
// - Round-robin scheduler over contexts in state RUNNING, preempting after QUANTUM
//   instructions. A context stopped for any reason (done, trap, host call, halt, fuel
//   yield) leaves the core at once, so the others keep running.
// - Every RAM is a pool shared by the contexts. A context's region is [base,
//   base + limit) of each pool. Every core access goes through a FENCE: the access is
//   made only if its offset is below the limit, at base + offset, and the active
//   descriptor always satisfies base + limit <= pool size (sanitized when loaded).
//   The checks of the instruction semantics (traps) come first, so the fence never
//   blocks anything in a correct core; it makes isolation hold by construction
//   (proved in formal/, counted in FENCE, asserted in simulation).
//
// Host port: a 32-bit request/acknowledge bus (the board shell wraps it in AXI-Lite).
// Hold h_valid until h_ready. Address bits [27:24] select the region:
//   0x0  registers: 0x0000_0xxx global, 0x0000_1c00 + r: register r of context c
//   0x1  code pool            (32-bit words)
//   0x2  operand-stack pool   (64-bit slots: slot i = 8*i, low word first)
//   0x3  call-stack pool      (64-bit entries {nloc[15:0], fp[15:0], ret_pc[31:0]})
//   0x4  globals pool         (64-bit)
//   0x5  table pool           (64-bit entries {16'b0, type_id[15:0], entry_pc[31:0]})
//   0x8+ linear-memory pool   (bytes; 32-bit little-endian word access; the whole
//        upper half of the window, 0x800_0000..0xFFF_FFFF, so up to 128 MiB)
// Pool addresses are physical. The host reaches the pools through the second port of
// each RAM, so it can serve one context while others run.

`default_nettype none

module wpu_core
    import wpu_isa_pkg::*;
#(
    parameter int NCTX       = 8,    // hardware contexts (1..16)
    parameter int CODE_AW    = 16,   // code pool bytes = 2**CODE_AW
    parameter int STACK_AW   = 12,   // stack pool slots = 2**STACK_AW (<= 15)
    parameter int CSTACK_AW  = 8,    // call-stack pool entries
    parameter int GLOBALS_AW = 6,
    parameter int TABLE_AW   = 10,
    parameter int MEM_AW     = 20,   // linear-memory pool bytes = 2**MEM_AW
    parameter int NBP        = 4,    // hardware breakpoints
    parameter int NWP        = 2,    // hardware watchpoints
    parameter logic [31:0] BUILD_ID = 32'h0  // git hash of the build (BUILD register)
) (
    input  wire              clk,
    input  wire              rst_n,

    input  wire              h_valid,
    input  wire              h_we,
    input  wire  [31:0]      h_addr,
    input  wire  [31:0]      h_wdata,
    output logic             h_ready,
    output logic [31:0]      h_rdata,

    output logic             o_running,      // a context is loaded in the core
    output logic [NCTX-1:0]  o_run           // contexts in state RUNNING
);
    localparam int SW  = STACK_AW + 1;      // width of sp/fp/nloc (can equal the size)
    localparam int CSW = CSTACK_AW + 1;
    localparam int CW  = (NCTX > 1) ? $clog2(NCTX) : 1;

    // every pool must fit its window of the host address map
    if (CODE_AW > 24 || STACK_AW + 3 > 24 || CSTACK_AW + 3 > 24 || GLOBALS_AW + 3 > 24 ||
        TABLE_AW + 3 > 24 || MEM_AW > 27 || NCTX < 1 || NCTX > 16) begin : g_bad_params
        $error("wpu_core: a pool does not fit its host address window, or bad NCTX");
    end

    // Several registers are wider than the slice used (full ISA fields, 33-bit addresses).
    /* verilator lint_off UNUSEDSIGNAL */
    // ------------------------------------------------------------ constants
    localparam logic [2:0] S_READY = 3'd0, S_RUNNING = 3'd1, S_DONE = 3'd2,
                           S_TRAPPED = 3'd3, S_HOSTCALL = 3'd4, S_HALTED = 3'd5,
                           S_PREEMPTED = 3'd6;
    localparam logic [31:0] HOST_RET = 32'hFFFF_FFFF;
    localparam logic [31:0] NULL_PC  = 32'hFFFF_FFFF;
    // how a context continues when the scheduler next loads it
    localparam logic [1:0] RS_F0 = 2'd0, RS_F0SKIP = 2'd1, RS_HCR = 2'd2, RS_INVOKE = 2'd3;
    // debug stop reasons (DBG register, low nibble; index of the break/watchpoint above)
    localparam logic [3:0] DBG_BRK = 4'd1, DBG_STEP = 4'd2, DBG_STOP = 4'd3, DBG_HALT = 4'd4,
                           DBG_BP = 4'd5, DBG_WP = 4'd6, DBG_ENTRY = 4'd7;

    // global registers (region 0, offsets 0x000..0xFFF)
    localparam logic [11:0] G_ID = 12'h000, G_VERSION = 12'h004, G_NCTX = 12'h008,
        G_BUILD = 12'h00C, G_CODE_MAX = 12'h010, G_STACK_MAX = 12'h014,
        G_CSTACK_MAX = 12'h018, G_GLOBALS_MAX = 12'h01C, G_TABLE_MAX = 12'h020,
        G_MEM_MAX = 12'h024, G_CYC_LO = 12'h028, G_CYC_HI = 12'h02C, G_QUANTUM = 12'h030,
        G_CUR = 12'h034, G_STATES0 = 12'h038, G_STATES1 = 12'h03C, G_FENCE = 12'h040,
        G_SWITCHES = 12'h044, G_FILL_BUSY = 12'h048, G_NDBG = 12'h04C;
    // breakpoints at 0x100 + 16*i (CTRL: bit 0 enable, [11:8] context; +4 PC)
    // watchpoints at 0x180 + 16*i (CTRL: bit 0 loads, bit 1 stores, [11:8] context;
    //                              +4 LO, +8 HI: inclusive byte range of linear memory)
    // per-context registers (region 0, 0x1000 + 0x100*c + offset)
    localparam logic [7:0] R_CTX = 8'h00, R_STATE = 8'h08,
        R_TRAP = 8'h0C, R_TRAP_PC = 8'h10, R_CMD = 8'h14, R_CTRL = 8'h18,
        R_ENTRY = 8'h1C, R_PC = 8'h20, R_FP = 8'h24, R_NLOC = 8'h28, R_SP = 8'h2C,
        R_CSP = 8'h30, R_RET_LO = 8'h34, R_RET_HI = 8'h38, R_FUEL_LO = 8'h3C,
        R_FUEL_HI = 8'h40, R_CODE_LEN = 8'h44, R_STACK_LIM = 8'h48,
        R_CSTACK_LIM = 8'h4C, R_N_GLOBALS = 8'h50, R_TABLE_LEN = 8'h54,
        R_MEM_LO = 8'h58, R_CAP_LO = 8'h60, R_CAP_HI = 8'h64,
        R_HC_KIND = 8'h68, R_HC_IDX = 8'h6C, R_HC_NARGS = 8'h70, R_HC_NRES = 8'h74,
        R_CYC_LO = 8'h90, R_CYC_HI = 8'h94, R_FILL_ADDR = 8'h98, R_FILL_LEN = 8'h9C,
        R_SIG_LO = 8'hA0, R_SIG_HI = 8'hA4, R_STOP_LO = 8'hA8, R_STOP_HI = 8'hAC,
        R_CODE_BASE = 8'hC0, R_STACK_BASE = 8'hC4, R_CSTACK_BASE = 8'hC8,
        R_GLOBALS_BASE = 8'hCC, R_TABLE_BASE = 8'hD0, R_MEM_BASE = 8'hD4,
        R_DEBUG = 8'hD8, R_DBG = 8'hDC, R_GEN = 8'hE0;
    // Commands (CMD register of a context; bits [31:16] = GEN for RESUME):
    //   INVOKE: call ENTRY with the arguments the host placed on the stack.
    //   RESUME: continue after HALTED / PREEMPTED, or complete a host call.
    //   HALT:   stop after the current instruction.
    //   FILL:   zero FILL_LEN bytes of the context's linear memory from FILL_ADDR.
    localparam logic [7:0] CMD_INVOKE = 8'd1, CMD_RESUME = 8'd2, CMD_HALT = 8'd3,
                           CMD_FILL = 8'd4;

    // ------------------------------------------------------------ context state
    // Architectural state: the core updates it while the context runs.
    typedef struct packed {
        logic [31:0]    pc;
        logic [SW-1:0]  sp;
        logic [SW-1:0]  fp;
        logic [SW-1:0]  nloc;
        logic [CSW-1:0] csp;
        logic [63:0]    retired;
        logic [63:0]    fuel;
        logic [63:0]    cyc;            // cycles spent loaded in the core
        logic [63:0]    sig;            // commit signature
        logic [4:0]     trap_code;
        logic [31:0]    trap_pc;
        logic           hc_kind;        // 0 import, 1 memory.grow
        logic [5:0]     hc_idx;
        logic [15:0]    hc_nargs;
        logic [3:0]     hc_nres;
        logic [7:0]     dbg;            // why the context last halted
    } arch_t;
    // Descriptor and controls: written by the host (manager) only.
    typedef struct packed {
        logic [3:0]            ctrl;    // 0 step, 1 fuel, 2 stop, 3 fuel yields
        logic [31:0]           entry;
        logic [63:0]           stop_at;
        logic [CODE_AW-1:0]    code_base;      // bytes, word-aligned
        logic [31:0]           code_len;
        logic [STACK_AW-1:0]   stack_base;     // slots
        logic [SW-1:0]         stack_limit;
        logic [CSTACK_AW-1:0]  cstack_base;
        logic [CSW-1:0]        cstack_limit;
        logic [GLOBALS_AW-1:0] globals_base;
        logic [31:0]           n_globals;
        logic [TABLE_AW-1:0]   table_base;
        logic [31:0]           table_len;
        logic [MEM_AW-1:0]     mem_base;       // bytes, word-aligned
        logic [32:0]           mem_bytes;
        logic [63:0]           import_cap;
        logic                  debug_en;       // debug capability
        logic [31:0]           fill_addr;
        logic [31:0]           fill_len;
    } desc_t;

    arch_t       abank [NCTX];      // architectural state of contexts not in the core
    desc_t       dbank [NCTX];      // descriptors (host writes only)
    logic [2:0]  st_b   [NCTX];     // context states
    logic [1:0]  rs_b   [NCTX];     // how to continue
    logic        halt_b [NCTX];     // HALT requested
    logic [15:0] gen_b  [NCTX];     // generation: +1 per INVOKE, checked by RESUME

    arch_t          a;              // the active context
    desc_t          d;
    logic [CW-1:0]  cur;
    logic           loaded;
    logic           skip_bp;        // resumed: do not stop at a breakpoint before the first fetch

    // global
    logic [63:0]    cycles;
    logic [31:0]    quantum, q_cnt, fence_cnt, switches;
    logic [MEM_AW-1:0] f_addr;      // fill engine (physical)
    logic [31:0]    f_len;
    logic           bp_en  [NBP];
    logic [3:0]     bp_ctx [NBP];
    logic [31:0]    bp_pc  [NBP];
    logic [1:0]     wp_mode [NWP];  // bit 0 loads, bit 1 stores
    logic [3:0]     wp_ctx  [NWP];
    logic [31:0]    wp_lo   [NWP];
    logic [31:0]    wp_hi   [NWP];

    // ------------------------------------------------------------ micro-states
    typedef enum logic [5:0] {
        U_IDLE, U_F0, U_F1, U_F2, U_F3, U_F4, U_DISP, U_POP, U_POPW, U_EXEC,
        U_LG, U_LGW, U_GG, U_GGW, U_LS, U_GS, U_PUSH, U_RETIRE, U_COMMIT,
        U_MR, U_MRW, U_MW, U_DIV, U_BT1, U_BT2, U_BT3, U_MVR, U_MVW, U_MVDONE,
        U_RETPOP, U_RETW, U_CI, U_CIW, U_CF0, U_CF1, U_CF2, U_CZ, U_CPUSH, U_HCR, U_MUL,
        U_SWITCH
    } ustate_t;
    ustate_t us;

    // current instruction
    logic [31:0] w0, ib;
    logic [63:0] imm;
    logic [31:0] next_pc;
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
    logic          wp_pend;             // a watchpoint matched this instruction
    logic [3:0]    wp_idx;

    // ------------------------------------------------------------ memories
    // core side (port A): request + offset in the context's region, then the fence
    logic            ca_req;  logic [32:0] ca_off;                         // code (bytes)
    logic            sa_req;  logic sa_we; logic [SW-1:0] sa_off; logic [63:0] sa_wdata;
    logic            ka_req;  logic ka_we; logic [CSW-1:0] ka_off; logic [63:0] ka_wdata;
    logic            ga_req;  logic ga_we; logic [31:0] ga_off; logic [63:0] ga_wdata;
    logic            ta_req;  logic [31:0] ta_off;
    logic            ma_req;  logic [3:0] ma_we; logic [32:0] ma_off; logic [31:0] ma_wdata;

    wire ca_ok = ca_off < {1'b0, d.code_len};
    wire sa_ok = sa_off < d.stack_limit;
    wire ka_ok = ka_off < d.cstack_limit;
    wire ga_ok = ga_off < d.n_globals;
    wire ta_ok = ta_off < d.table_len;
    wire ma_ok = ma_off < d.mem_bytes;
    wire fence_hit = (ca_req && !ca_ok) || (sa_req && !sa_ok) || (ka_req && !ka_ok) ||
                     (ga_req && !ga_ok) || (ta_req && !ta_ok) || (ma_req && !ma_ok);

    wire [CODE_AW-1:0]    code_phys = d.code_base + CODE_AW'(ca_off);
    wire [STACK_AW-1:0]   stk_phys  = d.stack_base + STACK_AW'(sa_off);
    wire [CSTACK_AW-1:0]  cs_phys   = d.cstack_base + CSTACK_AW'(ka_off);
    wire [GLOBALS_AW-1:0] gl_phys   = d.globals_base + GLOBALS_AW'(ga_off);
    wire [TABLE_AW-1:0]   tb_phys   = d.table_base + TABLE_AW'(ta_off);
    wire [MEM_AW-1:0]     mm_phys   = d.mem_base + MEM_AW'(ma_off);

    wire             code_a_en = ca_req && ca_ok;
    wire             stk_a_en  = sa_req && sa_ok;
    wire             cs_a_en   = ka_req && ka_ok;
    wire             gl_a_en   = ga_req && ga_ok;
    wire             tb_a_en   = ta_req && ta_ok;
    wire             mm_a_en   = ma_req && ma_ok;
    logic [31:0]     code_rdata, mm_rdata;
    logic [63:0]     stk_rdata, cs_rdata, gl_rdata, tb_rdata;

    // host side (port B)
    logic            code_b_en; logic [3:0] code_b_we; logic [CODE_AW-3:0] code_b_addr;
    logic            stk_b_en;  logic [7:0] stk_b_we;  logic [STACK_AW-1:0] stk_b_addr;
    logic            cs_b_en;   logic [7:0] cs_b_we;   logic [CSTACK_AW-1:0] cs_b_addr;
    logic            gl_b_en;   logic [7:0] gl_b_we;   logic [GLOBALS_AW-1:0] gl_b_addr;
    logic            tb_b_en;   logic [7:0] tb_b_we;   logic [TABLE_AW-1:0] tb_b_addr;
    logic            mm_b_en;   logic [3:0] mm_b_we;   logic [MEM_AW-3:0] mm_b_addr;
    logic [31:0]     b_wdata32, code_b_rdata, mm_b_rdata;
    logic [63:0]     stk_b_rdata, cs_b_rdata, gl_b_rdata, tb_b_rdata;

    wpu_ram2 #(.W(32), .AW(CODE_AW - 2)) u_code (.clk,
        .a_en(code_a_en), .a_we(4'b0), .a_addr(code_phys[CODE_AW-1:2]), .a_wdata(32'b0),
        .a_rdata(code_rdata), .b_en(code_b_en), .b_we(code_b_we), .b_addr(code_b_addr),
        .b_wdata(b_wdata32), .b_rdata(code_b_rdata));
    wpu_ram2 #(.W(64), .AW(STACK_AW)) u_stack (.clk,
        .a_en(stk_a_en), .a_we({8{sa_we}}), .a_addr(stk_phys), .a_wdata(sa_wdata),
        .a_rdata(stk_rdata), .b_en(stk_b_en), .b_we(stk_b_we), .b_addr(stk_b_addr),
        .b_wdata({2{b_wdata32}}), .b_rdata(stk_b_rdata));
    wpu_ram2 #(.W(64), .AW(CSTACK_AW)) u_cstack (.clk,
        .a_en(cs_a_en), .a_we({8{ka_we}}), .a_addr(cs_phys), .a_wdata(ka_wdata),
        .a_rdata(cs_rdata), .b_en(cs_b_en), .b_we(cs_b_we), .b_addr(cs_b_addr),
        .b_wdata({2{b_wdata32}}), .b_rdata(cs_b_rdata));
    wpu_ram2 #(.W(64), .AW(GLOBALS_AW)) u_globals (.clk,
        .a_en(gl_a_en), .a_we({8{ga_we}}), .a_addr(gl_phys), .a_wdata(ga_wdata),
        .a_rdata(gl_rdata), .b_en(gl_b_en), .b_we(gl_b_we), .b_addr(gl_b_addr),
        .b_wdata({2{b_wdata32}}), .b_rdata(gl_b_rdata));
    wpu_ram2 #(.W(64), .AW(TABLE_AW)) u_table (.clk,
        .a_en(tb_a_en), .a_we(8'b0), .a_addr(tb_phys), .a_wdata(64'b0),
        .a_rdata(tb_rdata), .b_en(tb_b_en), .b_we(tb_b_we), .b_addr(tb_b_addr),
        .b_wdata({2{b_wdata32}}), .b_rdata(tb_b_rdata));
    wpu_ram2 #(.W(32), .AW(MEM_AW - 2)) u_mem (.clk,
        .a_en(mm_a_en), .a_we(ma_we), .a_addr(mm_phys[MEM_AW-1:2]), .a_wdata(ma_wdata),
        .a_rdata(mm_rdata), .b_en(mm_b_en), .b_we(mm_b_we), .b_addr(mm_b_addr),
        .b_wdata(b_wdata32), .b_rdata(mm_b_rdata));

    // ------------------------------------------------------------ helpers
    assign o_running = loaded;
    always_comb for (int c = 0; c < NCTX; c++) o_run[c] = st_b[c] == S_RUNNING;

    wire step_on = d.ctrl[0] && d.debug_en;
    wire fuel_en = d.ctrl[1];
    wire stop_on = d.ctrl[2] && d.debug_en;
    wire yield_on = d.ctrl[3];

    // limit for a region starting at `base` in a pool of 2**aw entries
    function automatic logic [32:0] lim(input logic [31:0] v, input int aw,
                                        input logic [31:0] base);
        logic [32:0] room;
        room = (33'd1 << aw) - 33'(base);
        return (33'(v) > room) ? room : 33'(v);
    endfunction

    // The descriptor as the core uses it: every limit within its pool from its base,
    // whatever the bank holds (a LUT RAM is not reset).
    function automatic desc_t sanitize(input desc_t x);
        desc_t y;
        y = x;
        y.code_base    = {x.code_base[CODE_AW-1:2], 2'b00};
        y.code_len     = 32'(lim(x.code_len, CODE_AW, 32'(y.code_base)));
        y.stack_limit  = SW'(lim(32'(x.stack_limit), STACK_AW, 32'(x.stack_base)));
        y.cstack_limit = CSW'(lim(32'(x.cstack_limit), CSTACK_AW, 32'(x.cstack_base)));
        y.n_globals    = 32'(lim(x.n_globals, GLOBALS_AW, 32'(x.globals_base)));
        y.table_len    = 32'(lim(x.table_len, TABLE_AW, 32'(x.table_base)));
        y.mem_base     = {x.mem_base[MEM_AW-1:2], 2'b00};
        y.mem_bytes    = (x.mem_bytes > lim(32'hFFFF_FFFF, MEM_AW, 32'(y.mem_base)))
                         ? lim(32'hFFFF_FFFF, MEM_AW, 32'(y.mem_base)) : x.mem_bytes;
        return y;
    endfunction

    wire [33:0] frame_base = 34'(a.fp) + 34'(a.nloc);      // fp + nloc
    wire        pop_underflow = {{(34-SW){1'b0}}, a.sp} <= frame_base;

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

    // integer ALU, comparisons and conversions (everything except div/rem and mul)
    function automatic logic [63:0] alu(input logic [3:0] c, input logic [5:0] o,
                                        input logic [63:0] a_in, input logic [63:0] b_in);
        logic        w;
        logic [63:0] mask, x, y, r;
        logic [5:0]  k;
        int          bits;
        w = o[5];
        bits = w ? 64 : 32;
        mask = w ? 64'hFFFF_FFFF_FFFF_FFFF : 64'h0000_0000_FFFF_FFFF;
        x = a_in & mask;
        y = b_in & mask;
        k = w ? y[5:0] : {1'b0, y[4:0]};
        r = '0;
        if (c == CLS_CMP) begin
            case (o[4:0])
                5'd0:  r = {63'd0, x == 0};
                5'd1:  r = {63'd0, x == y};
                5'd2:  r = {63'd0, x != y};
                5'd3:  r = {63'd0, $signed(sx(x, bits)) <  $signed(sx(y, bits))};
                5'd4:  r = {63'd0, x <  y};
                5'd5:  r = {63'd0, $signed(sx(x, bits)) >  $signed(sx(y, bits))};
                5'd6:  r = {63'd0, x >  y};
                5'd7:  r = {63'd0, $signed(sx(x, bits)) <= $signed(sx(y, bits))};
                5'd8:  r = {63'd0, x <= y};
                5'd9:  r = {63'd0, $signed(sx(x, bits)) >= $signed(sx(y, bits))};
                5'd10: r = {63'd0, x >= y};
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
                for (int i = 0; i < 64; i++) if (i < bits && x[i]) r = 64'(unsigned'(bits - 1 - i));
            end
            5'd1: begin                                           // ctz
                r = 64'(bits);
                for (int i = 63; i >= 0; i--) if (i < bits && x[i]) r = 64'(i);
            end
            5'd2: begin                                           // popcnt
                r = '0;
                for (int i = 0; i < 64; i++) r = r + {63'd0, x[i]};
            end
            5'd3:  r = x + y;
            5'd4:  r = x - y;
            // 5'd5 (mul): pipelined multiplier, see U_MUL
            5'd10: r = x & y;
            5'd11: r = x | y;
            5'd12: r = x ^ y;
            5'd13: r = x << k;
            5'd14: r = 64'($signed(sx(x, bits)) >>> k);
            5'd15: r = x >> k;
            5'd16: r = (k == 0) ? x : ((x << k) | (x >> (7'(bits) - {1'b0, k})));
            5'd17: r = (k == 0) ? x : ((x >> k) | (x << (7'(bits) - {1'b0, k})));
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
        logic [63:0] x, y, z, v, t;
        x = {cpc, tos_v, stv, 4'd0, code, csp_};
        y = tos_v ? tos : 64'd0;
        z = stv ? {27'd0, stea, stsz} : 64'd0;
        v = stv ? stval : 64'd0;
        t = rotl64(s, 7) ^ x;
        t = t + y;
        t = rotl64(t, 17) ^ (z << 20);
        return t + v;
    endfunction
    wire [32:0] ea_i = ea + 33'(mi);              // address of the current byte

    // ------------------------------------------------------------ scheduler
    // next context in state RUNNING after `cur`, round-robin (cur itself last)
    logic          nxt_v;
    logic [CW-1:0] nxt;
    always_comb begin
        nxt_v = 0;
        nxt = cur;
        for (int i = NCTX; i >= 1; i--) begin
            logic [CW:0] j;
            j = (CW+1)'(cur) + (CW+1)'(i);
            if (j >= (CW+1)'(NCTX)) j = j - (CW+1)'(NCTX);
            if (st_b[CW'(j)] == S_RUNNING) begin nxt_v = 1; nxt = CW'(j); end
        end
    end
    logic others_running;
    always_comb begin
        others_running = 0;
        for (int c = 0; c < NCTX; c++)
            if (st_b[c] == S_RUNNING && CW'(c) != cur) others_running = 1;
    end

    // hardware breakpoints and watchpoints of the active context
    logic       bp_hit;
    logic [3:0] bp_idx;
    always_comb begin
        bp_hit = 0;
        bp_idx = '0;
        for (int i = NBP - 1; i >= 0; i--)
            if (bp_en[i] && bp_ctx[i] == 4'(cur) && bp_pc[i] == a.pc) begin
                bp_hit = 1; bp_idx = 4'(i);
            end
    end
    function automatic logic [4:0] wp_match(input logic [32:0] e, input logic [3:0] size,
                                            input logic store);
        logic [33:0] last;
        logic [4:0]  r;
        last = 34'(e) + 34'(size) - 34'd1;
        r = 5'd0;
        for (int i = NWP - 1; i >= 0; i--)
            if (wp_mode[i][store] && wp_ctx[i] == 4'(cur) && {1'b0, e} <= 34'(wp_hi[i]) &&
                last >= 34'(wp_lo[i]))
                r = {1'b1, 4'(i)};
        return r;
    endfunction

    // ------------------------------------------------------------ host port
    logic [1:0]  hs;                 // 0 idle, 1 RAM access, 2 RAM data
    logic        hq_we;
    logic [31:0] hq_addr, hq_wdata;
    // linear memory has the upper half of the window (128 MiB), the others 16 MiB each
    function automatic logic [3:0] region(input logic [31:0] x);
        return x[27] ? 4'h8 : {1'b0, x[26:24]};
    endfunction
    wire  [3:0]  h_region = region(h_addr);
    wire  [3:0]  hq_region = region(hq_addr);
    wire         h_new = h_valid && !h_ready && hs == 2'd0;
    wire         h_isglob = h_region == 4'h0 && h_addr[15:12] == 4'h0;
    wire         h_isctx = h_region == 4'h0 && h_addr[15:12] == 4'h1;
    wire  [3:0]  h_ctx4 = h_addr[11:8];
    wire  [CW-1:0] hctx = CW'(h_ctx4);
    wire         h_ctx_ok = {1'b0, h_ctx4} < 5'(NCTX);
    wire  [7:0]  h_off = h_addr[7:0];
    // A context's registers can be written only while it is not RUNNING and not in the core.
    wire         h_ctx_busy = st_b[hctx] == S_RUNNING || (loaded && cur == hctx);
    // what the host sees of a context: live values while it is in the core
    arch_t ha;
    desc_t hd;
    assign ha = (loaded && cur == hctx) ? a : abank[hctx];
    assign hd = dbank[hctx];
    // the same, sanitized. A named signal: Vivado 2025.1 mis-synthesized a member select
    // on the function's result (`sanitize(hd).mem_bytes`): FILL never started on the
    // board while every simulation passed.
    desc_t hd_s;
    assign hd_s = sanitize(hd);

    function automatic logic is_arch_reg(input logic [7:0] o);
        return o == R_PC || o == R_FP || o == R_NLOC || o == R_SP || o == R_CSP ||
               o == R_RET_LO || o == R_RET_HI || o == R_FUEL_LO || o == R_FUEL_HI ||
               o == R_CYC_LO || o == R_CYC_HI || o == R_SIG_LO || o == R_SIG_HI;
    endfunction
    function automatic logic is_desc_reg(input logic [7:0] o);
        return o == R_CTRL || o == R_ENTRY || o == R_STOP_LO || o == R_STOP_HI ||
               o == R_CODE_LEN || o == R_STACK_LIM || o == R_CSTACK_LIM ||
               o == R_N_GLOBALS || o == R_TABLE_LEN || o == R_MEM_LO || o == R_CAP_LO ||
               o == R_CAP_HI || o == R_FILL_ADDR || o == R_FILL_LEN || o == R_CODE_BASE ||
               o == R_STACK_BASE || o == R_CSTACK_BASE || o == R_GLOBALS_BASE ||
               o == R_TABLE_BASE || o == R_MEM_BASE || o == R_DEBUG;
    endfunction

    function automatic arch_t arch_write(input arch_t x, input logic [7:0] o,
                                         input logic [31:0] v);
        arch_t y;
        y = x;
        case (o)
            R_PC:      y.pc = v;
            R_FP:      y.fp = SW'(v);
            R_NLOC:    y.nloc = SW'(v);
            R_SP:      y.sp = SW'(v);
            R_CSP:     y.csp = CSW'(v);
            R_RET_LO:  y.retired[31:0] = v;
            R_RET_HI:  y.retired[63:32] = v;
            R_FUEL_LO: y.fuel[31:0] = v;
            R_FUEL_HI: y.fuel[63:32] = v;
            R_CYC_LO:  y.cyc[31:0] = v;
            R_CYC_HI:  y.cyc[63:32] = v;
            R_SIG_LO:  y.sig[31:0] = v;
            R_SIG_HI:  y.sig[63:32] = v;
            default: ;
        endcase
        return y;
    endfunction

    // Limits are clamped to the pool from the region's base; writing a base clears
    // the region's limit (so base + limit never exceeds the pool).
    function automatic desc_t desc_write(input desc_t x, input logic [7:0] o,
                                         input logic [31:0] v);
        desc_t y;
        y = x;
        case (o)
            R_CTRL:         y.ctrl = v[3:0];
            R_ENTRY:        y.entry = v;
            R_STOP_LO:      y.stop_at[31:0] = v;
            R_STOP_HI:      y.stop_at[63:32] = v;
            R_CODE_BASE:    begin y.code_base = {v[CODE_AW-1:2], 2'b00}; y.code_len = '0; end
            R_CODE_LEN:     y.code_len = 32'(lim(v, CODE_AW, 32'(x.code_base)));
            R_STACK_BASE:   begin y.stack_base = STACK_AW'(v); y.stack_limit = '0; end
            R_STACK_LIM:    y.stack_limit = SW'(lim(v, STACK_AW, 32'(x.stack_base)));
            R_CSTACK_BASE:  begin y.cstack_base = CSTACK_AW'(v); y.cstack_limit = '0; end
            R_CSTACK_LIM:   y.cstack_limit = CSW'(lim(v, CSTACK_AW, 32'(x.cstack_base)));
            R_GLOBALS_BASE: begin y.globals_base = GLOBALS_AW'(v); y.n_globals = '0; end
            R_N_GLOBALS:    y.n_globals = 32'(lim(v, GLOBALS_AW, 32'(x.globals_base)));
            R_TABLE_BASE:   begin y.table_base = TABLE_AW'(v); y.table_len = '0; end
            R_TABLE_LEN:    y.table_len = 32'(lim(v, TABLE_AW, 32'(x.table_base)));
            R_MEM_BASE:     begin y.mem_base = {v[MEM_AW-1:2], 2'b00}; y.mem_bytes = '0; end
            R_MEM_LO:       y.mem_bytes = lim(v, MEM_AW, 32'(x.mem_base));
            R_CAP_LO:       y.import_cap[31:0] = v;
            R_CAP_HI:       y.import_cap[63:32] = v;
            R_DEBUG:        y.debug_en = v[0];
            R_FILL_ADDR:    y.fill_addr = {v[31:2], 2'b00};
            R_FILL_LEN:     y.fill_len = {v[31:2], 2'b00};
            default: ;
        endcase
        return y;
    endfunction

    function automatic logic [31:0] ctx_read(input logic [7:0] o, input logic [CW-1:0] c,
                                             input arch_t x, input desc_t y);
        case (o)
            R_CTX:          return 32'(c);
            R_STATE:        return {29'd0, st_b[c]};
            R_TRAP:         return {27'd0, x.trap_code};
            R_TRAP_PC:      return x.trap_pc;
            R_CTRL:         return {28'd0, y.ctrl};
            R_ENTRY:        return y.entry;
            R_PC:           return x.pc;
            R_FP:           return 32'(x.fp);
            R_NLOC:         return 32'(x.nloc);
            R_SP:           return 32'(x.sp);
            R_CSP:          return 32'(x.csp);
            R_RET_LO:       return x.retired[31:0];
            R_RET_HI:       return x.retired[63:32];
            R_FUEL_LO:      return x.fuel[31:0];
            R_FUEL_HI:      return x.fuel[63:32];
            R_CODE_LEN:     return y.code_len;
            R_STACK_LIM:    return 32'(y.stack_limit);
            R_CSTACK_LIM:   return 32'(y.cstack_limit);
            R_N_GLOBALS:    return y.n_globals;
            R_TABLE_LEN:    return y.table_len;
            R_MEM_LO:       return y.mem_bytes[31:0];
            R_CAP_LO:       return y.import_cap[31:0];
            R_CAP_HI:       return y.import_cap[63:32];
            R_HC_KIND:      return {31'd0, x.hc_kind};
            R_HC_IDX:       return {26'd0, x.hc_idx};
            R_HC_NARGS:     return {16'd0, x.hc_nargs};
            R_HC_NRES:      return {28'd0, x.hc_nres};
            R_CYC_LO:       return x.cyc[31:0];
            R_CYC_HI:       return x.cyc[63:32];
            R_FILL_ADDR:    return y.fill_addr;
            R_FILL_LEN:     return y.fill_len;
            R_SIG_LO:       return x.sig[31:0];
            R_SIG_HI:       return x.sig[63:32];
            R_STOP_LO:      return y.stop_at[31:0];
            R_STOP_HI:      return y.stop_at[63:32];
            R_CODE_BASE:    return 32'(y.code_base);
            R_STACK_BASE:   return 32'(y.stack_base);
            R_CSTACK_BASE:  return 32'(y.cstack_base);
            R_GLOBALS_BASE: return 32'(y.globals_base);
            R_TABLE_BASE:   return 32'(y.table_base);
            R_MEM_BASE:     return 32'(y.mem_base);
            R_DEBUG:        return {31'd0, y.debug_en};
            R_DBG:          return {24'd0, x.dbg};
            R_GEN:          return {16'd0, gen_b[c]};
            default:        return 32'd0;
        endcase
    endfunction

    function automatic logic [31:0] glob_read(input logic [11:0] o);
        logic [63:0] states;
        states = '0;
        for (int c = 0; c < NCTX; c++) states[4*c +: 4] = {1'b0, st_b[c]};
        case (o)
            G_ID:          return 32'h5750_5531;          // "WPU1"
            G_VERSION:     return 32'd4;                  // M4
            G_NCTX:        return 32'(NCTX);
            G_BUILD:       return BUILD_ID;
            G_CODE_MAX:    return 32'(1) << CODE_AW;
            G_STACK_MAX:   return 32'(1) << STACK_AW;
            G_CSTACK_MAX:  return 32'(1) << CSTACK_AW;
            G_GLOBALS_MAX: return 32'(1) << GLOBALS_AW;
            G_TABLE_MAX:   return 32'(1) << TABLE_AW;
            G_MEM_MAX:     return 32'(1) << MEM_AW;
            G_CYC_LO:      return cycles[31:0];
            G_CYC_HI:      return cycles[63:32];
            G_QUANTUM:     return quantum;
            G_CUR:         return {loaded, 27'd0, 4'(cur)};
            G_STATES0:     return states[31:0];
            G_STATES1:     return states[63:32];
            G_FENCE:       return fence_cnt;
            G_SWITCHES:    return switches;
            G_FILL_BUSY:   return f_len;
            G_NDBG:        return {16'(NWP), 16'(NBP)};
            default: begin
                for (int i = 0; i < NBP; i++) begin
                    if (o == 12'h100 + 12'(16 * i)) return {20'd0, bp_ctx[i], 7'd0, bp_en[i]};
                    if (o == 12'h104 + 12'(16 * i)) return bp_pc[i];
                end
                for (int i = 0; i < NWP; i++) begin
                    if (o == 12'h180 + 12'(16 * i)) return {20'd0, wp_ctx[i], 6'd0, wp_mode[i]};
                    if (o == 12'h184 + 12'(16 * i)) return wp_lo[i];
                    if (o == 12'h188 + 12'(16 * i)) return wp_hi[i];
                end
                return 32'd0;
            end
        endcase
    endfunction

    // A context register write the host makes this cycle (it waits while a switch
    // uses the bank's write port to save the active context).
    wire h_ctx_wr  = h_new && h_we && h_isctx && h_ctx_ok && us != U_SWITCH && !h_ctx_busy;
    wire h_arch_wr = h_ctx_wr && is_arch_reg(h_off);
    wire h_desc_wr = h_ctx_wr && is_desc_reg(h_off);

    // the bank write ports: one each
    logic          abank_we;
    logic [CW-1:0] abank_wa;
    arch_t         abank_wd;
    always_comb begin
        abank_we = 0; abank_wa = cur; abank_wd = a;
        if (us == U_SWITCH && loaded) begin
            abank_we = 1; abank_wa = cur; abank_wd = a;
        end else if (h_arch_wr) begin
            abank_we = 1; abank_wa = hctx; abank_wd = arch_write(abank[hctx], h_off, h_wdata);
        end
    end
    always_ff @(posedge clk) if (abank_we) abank[abank_wa] <= abank_wd;
    always_ff @(posedge clk) if (h_desc_wr) dbank[hctx] <= desc_write(hd, h_off, h_wdata);

`ifndef SYNTHESIS
`ifndef FORMAL
    initial for (int c = 0; c < NCTX; c++) begin abank[c] = '0; dbank[c] = '0; end
`endif
`endif

    // ------------------------------------------------------------ RAM port requests
    // core side: what the current micro-state accesses (offsets in the context's region)
    always_comb begin
        ca_req = 0; ca_off = '0;
        sa_req = 0; sa_we = 0; sa_off = '0; sa_wdata = '0;
        ka_req = 0; ka_we = 0; ka_off = '0; ka_wdata = '0;
        ga_req = 0; ga_we = 0; ga_off = '0; ga_wdata = '0;
        ta_req = 0; ta_off = '0;
        ma_req = 0; ma_we = '0; ma_off = '0; ma_wdata = '0;
        if (loaded) begin
            case (us)
                U_F0: if (a.pc[1:0] == 0 && {1'b0, a.pc} + 33'd4 <= {1'b0, d.code_len} &&
                          !(bp_hit && d.debug_en && !skip_bp)) begin
                    ca_req = 1; ca_off = {1'b0, a.pc};
                end
                U_F1: if ({1'b0, a.pc} + 33'd8 <= {1'b0, d.code_len}) begin
                    ca_req = 1; ca_off = {1'b0, a.pc} + 33'd4;
                end
                U_F2: if ({1'b0, a.pc} + 33'd16 <= {1'b0, d.code_len}) begin
                    ca_req = 1; ca_off = {1'b0, a.pc} + 33'd8;
                end
                U_F3: begin ca_req = 1; ca_off = {1'b0, a.pc} + 33'd12; end
                U_POP: if (!pop_underflow) begin sa_req = 1; sa_off = a.sp - 1'b1; end
                U_LG: begin sa_req = 1; sa_off = a.fp + SW'(ib); end
                U_LS: begin sa_req = 1; sa_we = 1; sa_off = a.fp + SW'(ib); sa_wdata = p0; end
                U_GG: begin ga_req = 1; ga_off = ib; end
                U_GS: begin ga_req = 1; ga_we = 1; ga_off = ib; ga_wdata = p0; end
                U_PUSH: if (a.sp < d.stack_limit) begin
                    sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = result;
                end
                U_RETIRE: if ({{(34-SW){1'b0}}, a.sp} > frame_base) begin
                    sa_req = 1; sa_off = a.sp - 1'b1;
                end
                U_MR: begin ma_req = 1; ma_off = ea_i; end
                U_MW: begin
                    ma_req = 1;
                    ma_off = ea_i;
                    ma_we = 4'b0001 << ea_i[1:0];
                    ma_wdata = {4{mval[mi*8 +: 8]}};
                end
                U_BT1: begin ca_req = 1; ca_off = bt_ent[32:0]; end
                U_BT2: begin ca_req = 1; ca_off = bt_ent[32:0] + 33'd4; end
                U_MVR: begin sa_req = 1; sa_off = mv_src + SW'(mv_i); end
                U_MVW: begin sa_req = 1; sa_we = 1; sa_off = mv_dst + SW'(mv_i);
                             sa_wdata = stk_rdata; end
                U_RETPOP: if (a.csp != 0) begin ka_req = 1; ka_off = a.csp - 1'b1; end
                U_CI: begin ta_req = 1; ta_off = p0[31:0]; end
                U_CF0: if (c_target[1:0] == 0 && {1'b0, c_target} + 33'd8 <= {1'b0, d.code_len}) begin
                    ca_req = 1; ca_off = {1'b0, c_target};
                end
                U_CF1: begin ca_req = 1; ca_off = {1'b0, c_target} + 33'd4; end
                U_CZ: if (zcnt != 0) begin
                    sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = '0;
                end
                U_CPUSH: begin
                    ka_req = 1; ka_we = 1; ka_off = a.csp;
                    ka_wdata = {16'(a.nloc), 16'(a.fp), c_ret};
                end
                default: ;
            endcase
        end
    end

    // host side: the pending host RAM access, or the fill engine on linear memory
    always_comb begin
        b_wdata32 = hq_wdata;
        code_b_en = 0; code_b_we = '0; code_b_addr = hq_addr[CODE_AW-1:2];
        stk_b_en = 0;  stk_b_we = '0;  stk_b_addr = hq_addr[STACK_AW+2:3];
        cs_b_en = 0;   cs_b_we = '0;   cs_b_addr = hq_addr[CSTACK_AW+2:3];
        gl_b_en = 0;   gl_b_we = '0;   gl_b_addr = hq_addr[GLOBALS_AW+2:3];
        tb_b_en = 0;   tb_b_we = '0;   tb_b_addr = hq_addr[TABLE_AW+2:3];
        mm_b_en = 0;   mm_b_we = '0;   mm_b_addr = hq_addr[MEM_AW-1:2];
        if (f_len != 0) begin
            mm_b_en = 1; mm_b_we = 4'hF; mm_b_addr = f_addr[MEM_AW-1:2]; b_wdata32 = '0;
        end else if (hs == 2'd1) begin
            case (hq_region)
                4'h1: begin code_b_en = 1; code_b_we = {4{hq_we}}; end
                4'h2: begin stk_b_en = 1; stk_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h3: begin cs_b_en = 1;  cs_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h4: begin gl_b_en = 1;  gl_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h5: begin tb_b_en = 1;  tb_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h8: begin mm_b_en = 1;  mm_b_we = {4{hq_we}}; end
                default: ;
            endcase
        end
    end

    // ------------------------------------------------------------ main sequential logic
    // stop the active context; it leaves the core in U_SWITCH
    task automatic stop(input logic [2:0] s, input logic [7:0] why);
        st_b[cur] <= s;
        a.dbg     <= why;
        us        <= U_SWITCH;
    endtask

    task automatic trap(input logic [4:0] code);
        st_b[cur]   <= S_TRAPPED;
        a.trap_code <= code;
        a.trap_pc   <= a.pc;
        us          <= U_SWITCH;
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
    task automatic branch(input logic [3:0] k, input logic [15:0] dr, input logic [31:0] t);
        if (dr == 0) begin
            next_pc <= t;
            us      <= U_RETIRE;
        end else if (need_fail(a.sp, frame_base, 34'(k) + 34'(dr))) begin
            trap(TRAP_STACK_UNDERFLOW);
        end else begin
            mv_src    <= a.sp - SW'(k);
            mv_dst    <= a.sp - SW'(k) - SW'(dr);
            mv_n      <= k;
            mv_i      <= 0;
            mv_ret    <= 0;
            mv_drop   <= dr;
            mv_target <= t;
            us        <= (k == 0) ? U_MVDONE : U_MVR;
        end
    endtask

    // load context n into the core and continue it as rs_b[n] says
    task automatic load(input logic [CW-1:0] n);
        a        <= abank[n];
        d        <= sanitize(dbank[n]);
        cur      <= n;
        loaded   <= 1;
        q_cnt    <= '0;
        skip_bp  <= 0;
        st_valid <= 0;
        r_done   <= 0;
        wp_pend  <= 0;
        switches <= switches + 1;
        case (rs_b[n])
            RS_F0:     us <= U_F0;
            RS_F0SKIP: begin skip_bp <= 1; us <= U_F0; end
            RS_HCR: begin
                // complete a host call: the instruction is HOSTCALL or MEMORY_GROW
                w0      <= {20'd0, abank[n].hc_kind ? OPC_MEMORY_GROW : OPC_HOSTCALL, LEN_64};
                next_pc <= abank[n].pc + 32'd8;
                us      <= U_HCR;
            end
            default: begin                              // INVOKE
                a.pc <= HOST_RET;                       // traps during the call report pc -1
                start_call(dbank[n].entry, HOST_RET, 1'b1);
            end
        endcase
    endtask

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            for (int c = 0; c < NCTX; c++) begin
                st_b[c] <= S_READY; rs_b[c] <= RS_F0; halt_b[c] <= 0; gen_b[c] <= '0;
            end
            for (int i = 0; i < NBP; i++) begin bp_en[i] <= 0; bp_ctx[i] <= '0; bp_pc[i] <= '0; end
            for (int i = 0; i < NWP; i++) begin
                wp_mode[i] <= '0; wp_ctx[i] <= '0; wp_lo[i] <= '0; wp_hi[i] <= '0;
            end
            cur <= '0; loaded <= 0; skip_bp <= 0;
            cycles <= '0; quantum <= 32'd64; q_cnt <= '0; fence_cnt <= '0; switches <= '0;
            f_addr <= '0; f_len <= '0;
            next_pc <= '0;
            us <= U_IDLE; hs <= '0; h_ready <= 0; h_rdata <= '0;
            st_valid <= 0; r_done <= 0; wp_pend <= 0;
        end else begin
            cycles  <= cycles + 1;
            h_ready <= 0;
            if (fence_hit) fence_cnt <= fence_cnt + 1;

            // ------------------------------------------------ fill engine
            if (f_len != 0) begin
                f_addr <= f_addr + MEM_AW'(4);
                f_len  <= f_len - 32'd4;
            end

            // ------------------------------------------------ host port
            if (h_new) begin
                if (h_isglob) begin
                    h_rdata <= glob_read(h_addr[11:0]);
                    h_ready <= 1;
                    if (h_we) begin
                        if (h_addr[11:0] == G_QUANTUM) quantum <= h_wdata;
                        for (int i = 0; i < NBP; i++) begin
                            if (h_addr[11:0] == 12'h100 + 12'(16 * i)) begin
                                bp_en[i] <= h_wdata[0]; bp_ctx[i] <= h_wdata[11:8];
                            end
                            if (h_addr[11:0] == 12'h104 + 12'(16 * i)) bp_pc[i] <= h_wdata;
                        end
                        for (int i = 0; i < NWP; i++) begin
                            if (h_addr[11:0] == 12'h180 + 12'(16 * i)) begin
                                wp_mode[i] <= h_wdata[1:0]; wp_ctx[i] <= h_wdata[11:8];
                            end
                            if (h_addr[11:0] == 12'h184 + 12'(16 * i)) wp_lo[i] <= h_wdata;
                            if (h_addr[11:0] == 12'h188 + 12'(16 * i)) wp_hi[i] <= h_wdata;
                        end
                    end
                end else if (h_isctx) begin
                    if (!h_ctx_ok) begin
                        h_rdata <= 32'd0;
                        h_ready <= 1;
                    end else if (!h_we) begin
                        h_rdata <= ctx_read(h_off, hctx, ha, hd);
                        h_ready <= 1;
                    end else if (us != U_SWITCH) begin       // writes wait out a switch
                        h_rdata <= 32'd0;
                        h_ready <= 1;
                        if (h_off == R_CMD) begin
                            case (h_wdata[7:0])
                                CMD_HALT: if (st_b[hctx] == S_RUNNING) halt_b[hctx] <= 1;
                                // a context starts only after every fill has finished:
                                // its own fill (load, memory.grow) must not overwrite
                                // what it stores
                                CMD_INVOKE: if (f_len != 0) h_ready <= 0;
                                else if (!h_ctx_busy) begin
                                    st_b[hctx]   <= S_RUNNING;
                                    rs_b[hctx]   <= RS_INVOKE;
                                    halt_b[hctx] <= 0;
                                    gen_b[hctx]  <= gen_b[hctx] + 1'b1;
                                end
                                CMD_RESUME: if (f_len != 0) h_ready <= 0;
                                else if (!h_ctx_busy && h_wdata[31:16] == gen_b[hctx]) begin
                                    if (st_b[hctx] == S_HALTED || st_b[hctx] == S_PREEMPTED) begin
                                        st_b[hctx] <= S_RUNNING; rs_b[hctx] <= RS_F0SKIP;
                                        halt_b[hctx] <= 0;
                                    end else if (st_b[hctx] == S_HOSTCALL) begin
                                        st_b[hctx] <= S_RUNNING; rs_b[hctx] <= RS_HCR;
                                        halt_b[hctx] <= 0;
                                    end
                                end
                                CMD_FILL: if (!h_ctx_busy) begin
                                    if (f_len != 0) h_ready <= 0;           // engine busy: wait
                                    // whole words only, even if the bank holds garbage
                                    // (it is not reset)
                                    else if (34'({hd.fill_addr[31:2], 2'b00}) +
                                             34'({hd.fill_len[31:2], 2'b00}) <=
                                             34'(hd_s.mem_bytes)) begin
                                        f_addr <= hd_s.mem_base +
                                                  MEM_AW'({hd.fill_addr[31:2], 2'b00});
                                        f_len  <= {hd.fill_len[31:2], 2'b00};
                                    end
                                end
                                default: ;
                            endcase
                        end else if (h_off == R_STATE && !h_ctx_busy) begin
                            // READY, or HALTED to continue at PC with RESUME (checkpoints)
                            if (h_wdata[2:0] == S_READY || h_wdata[2:0] == S_HALTED) begin
                                st_b[hctx] <= h_wdata[2:0];
                                rs_b[hctx] <= RS_F0;
                            end
                        end
                        // arch/desc registers: written through the bank ports above
                    end
                end else if (f_len == 0) begin            // pools: wait for a fill to end
                    hq_we <= h_we; hq_addr <= h_addr; hq_wdata <= h_wdata;
                    hs <= 2'd1;
                end
            end else if (hs == 2'd1) begin
                hs <= 2'd2;
            end else if (hs == 2'd2) begin
                case (hq_region)
                    4'h1: h_rdata <= code_b_rdata;
                    4'h2: h_rdata <= hq_addr[2] ? stk_b_rdata[63:32] : stk_b_rdata[31:0];
                    4'h3: h_rdata <= hq_addr[2] ? cs_b_rdata[63:32] : cs_b_rdata[31:0];
                    4'h4: h_rdata <= hq_addr[2] ? gl_b_rdata[63:32] : gl_b_rdata[31:0];
                    4'h5: h_rdata <= hq_addr[2] ? tb_b_rdata[63:32] : tb_b_rdata[31:0];
                    4'h8: h_rdata <= mm_b_rdata;
                    default: h_rdata <= 32'd0;
                endcase
                h_ready <= 1;
                hs <= 2'd0;
            end

            // ------------------------------------------------ core
            if (loaded) a.cyc <= a.cyc + 1;
            case (us)
                U_IDLE: if (nxt_v) load(nxt);

                // the active context stopped, or its quantum ended: save it (bank write
                // port, above) and load the next RUNNING context in the same cycle
                U_SWITCH: begin
                    if (nxt_v && nxt == cur && st_b[cur] == S_RUNNING) begin
                        q_cnt <= '0;                  // nobody else to run: continue
                        us    <= U_F0;
                    end else if (nxt_v) begin
                        load(nxt);
                    end else begin
                        loaded <= 0;
                        us     <= U_IDLE;
                    end
                end

                U_F0: begin
                    if (bp_hit && d.debug_en && !skip_bp)
                        stop(S_HALTED, {bp_idx, DBG_BP});
                    else if (a.pc[1:0] != 0 || {1'b0, a.pc} + 33'd4 > {1'b0, d.code_len})
                        trap(TRAP_CODE_OOB);
                    else
                        us <= U_F1;
                    skip_bp  <= 0;
                    st_valid <= 0;
                    r_done   <= 0;
                    wp_pend  <= 0;
                end
                U_F1: begin
                    w0 <= code_rdata;
                    if (code_rdata[1:0] != LEN_64 && code_rdata[1:0] != LEN_128)
                        trap(TRAP_ILLEGAL_OP);
                    else if ({1'b0, a.pc} + (code_rdata[1:0] == LEN_128 ? 33'd16 : 33'd8)
                             > {1'b0, d.code_len})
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
                    next_pc <= a.pc + ((w0[1:0] == LEN_128) ? 32'd16 : 32'd8);
                    pop_i   <= 0;
                    if (fuel_en && a.fuel == 0) begin
                        if (yield_on) stop(S_PREEMPTED, 8'd0);   // the host may add fuel
                        else trap(TRAP_FUEL);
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
                                     opc == OPC_LOCAL_TEE) && {1'b0, ib} >= 33'(a.nloc))
                                    trap(TRAP_LOCAL_OOB);
                                else if ((opc == OPC_GLOBAL_GET || opc == OPC_GLOBAL_SET) &&
                                         ib >= d.n_globals)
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
                                    // BRK stops for the debugger only with the debug capability
                                    OPC_BRK: if (d.debug_en) stop(S_HALTED, {4'd0, DBG_BRK});
                                             else trap(TRAP_ILLEGAL_OP);
                                    OPC_BR_IF, OPC_BR_UNLESS, OPC_BR_TABLE, OPC_CALL_INDIRECT,
                                    OPC_DROP, OPC_MEMORY_GROW: begin pop_n <= 2'd1; us <= U_POP; end
                                    OPC_SELECT: begin pop_n <= 2'd3; us <= U_POP; end
                                    OPC_HOSTCALL: begin
                                        if (ib >= 32'd64 || !d.import_cap[ib[5:0]])
                                            trap(TRAP_IMPORT_DENIED);
                                        else if (need_fail(a.sp, frame_base, 34'(ia)))
                                            trap(TRAP_STACK_UNDERFLOW);
                                        else begin
                                            a.sp       <= a.sp - SW'(ia);
                                            a.hc_kind  <= 0;
                                            a.hc_idx   <= ib[5:0];
                                            a.hc_nargs <= ia;
                                            a.hc_nres  <= ik;
                                            stop(S_HOSTCALL, a.dbg);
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
                    else begin a.sp <= a.sp - 1'b1; us <= U_POPW; end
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
                                // x = p1 (second popped), y = p0 (top)
                                logic [63:0] x, y, mask;
                                logic w, sgn;
                                w = iop[5];
                                mask = w ? 64'hFFFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF;
                                x = p1 & mask;
                                y = p0 & mask;
                                sgn = (iop[4:0] == 5'd6) || (iop[4:0] == 5'd8);
                                if (y == 0) trap(TRAP_DIV_ZERO);
                                else if (iop[4:0] == 5'd6 &&
                                         x == (w ? 64'h8000_0000_0000_0000 : 64'h8000_0000) &&
                                         y == mask)
                                    trap(TRAP_INT_OVERFLOW);
                                else begin
                                    logic xn, yn;
                                    xn = sgn && (w ? x[63] : x[31]);
                                    yn = sgn && (w ? y[63] : y[31]);
                                    dv_q    <= xn ? ((~x + 1) & mask) : x;   // |x| shifts into the quotient
                                    dv_d    <= yn ? ((~y + 1) & mask) : y;
                                    dv_r    <= '0;
                                    dv_cnt  <= 7'd64;
                                    dv_negq <= xn ^ yn;
                                    dv_negr <= xn;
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
                            logic [4:0]  wm;
                            addr = (icls == CLS_LOAD) ? p0 : p1;
                            e = {1'b0, addr[31:0]} + {1'b0, ib};
                            wm = wp_match(e, 4'd1 << iop[1:0], icls == CLS_STORE);
                            ea      <= e;
                            msize   <= 4'd1 << iop[1:0];
                            mi      <= 0;
                            mval    <= (icls == CLS_STORE) ? p0 : 64'd0;
                            wp_pend <= wm[4];
                            wp_idx  <= wm[3:0];
                            if ({1'b0, e} + 34'(4'd1 << iop[1:0]) > {1'b0, d.mem_bytes})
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
                                    ent = 36'(a.pc) + 36'd8 + {idx, 3'b000};
                                    bt_ent <= ent;
                                    if (ent + 36'd8 > 36'(d.code_len)) trap(TRAP_CODE_OOB);
                                    else us <= U_BT1;
                                end
                                OPC_RETURN: begin
                                    if (need_fail(a.sp, frame_base, 34'(ik)))
                                        trap(TRAP_STACK_UNDERFLOW);
                                    else begin
                                        mv_src <= a.sp - SW'(ik);
                                        mv_dst <= a.fp;
                                        mv_n   <= ik;
                                        mv_i   <= 0;
                                        mv_ret <= 1;
                                        us     <= (ik == 0) ? U_MVDONE : U_MVR;
                                    end
                                end
                                OPC_CALL: start_call(ib, next_pc, 1'b0);
                                OPC_CALL_INDIRECT: begin
                                    if (p0[31:0] >= d.table_len) trap(TRAP_INDIRECT_OOB);
                                    else us <= U_CI;
                                end
                                OPC_SELECT: begin
                                    result <= (p0[31:0] != 0) ? p2 : p1;
                                    us <= U_PUSH;
                                end
                                OPC_MEMORY_SIZE: begin
                                    result <= {47'd0, d.mem_bytes[32:16]};
                                    us <= U_PUSH;
                                end
                                OPC_MEMORY_GROW: begin
                                    // host-assisted: the delta stays in stack[sp]
                                    a.hc_kind  <= 1;
                                    a.hc_idx   <= 0;
                                    a.hc_nargs <= 16'd1;
                                    a.hc_nres  <= 4'd1;
                                    stop(S_HOSTCALL, a.dbg);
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
                    if (a.sp >= d.stack_limit) trap(TRAP_STACK_OVERFLOW);
                    else begin a.sp <= a.sp + 1'b1; us <= U_RETIRE; end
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
                        a.sp    <= a.sp - SW'(mv_drop);
                        next_pc <= mv_target;
                        us      <= U_RETIRE;
                    end else begin
                        a.sp <= a.fp + SW'(mv_n);
                        us   <= U_RETPOP;
                    end
                end
                U_RETPOP: begin
                    if (a.csp == 0) trap(TRAP_STACK_UNDERFLOW);   // no frame to return to
                    else begin a.csp <= a.csp - 1'b1; us <= U_RETW; end
                end
                U_RETW: begin
                    a.fp   <= SW'(cs_rdata[47:32]);
                    a.nloc <= SW'(cs_rdata[63:48]);
                    if (cs_rdata[31:0] == HOST_RET) begin
                        r_done  <= 1;
                        next_pc <= a.pc;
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
                    if (c_target[1:0] != 0 || {1'b0, c_target} + 33'd8 > {1'b0, d.code_len})
                        trap(TRAP_BAD_CALL_TARGET);
                    else us <= U_CF1;
                end
                U_CF1: begin
                    if (code_rdata[11:0] != {OPC_ENTER, LEN_64}) trap(TRAP_BAD_CALL_TARGET);
                    else begin c_nparams <= code_rdata[31:16]; us <= U_CF2; end
                end
                U_CF2: begin
                    if (a.csp >= d.cstack_limit) trap(TRAP_CALL_DEPTH);
                    else if (need_fail(a.sp, frame_base, 34'(c_nparams))) trap(TRAP_STACK_UNDERFLOW);
                    else if ({1'b0, 33'(a.sp)} + {2'b0, code_rdata} > 34'(d.stack_limit))
                        trap(TRAP_STACK_OVERFLOW);
                    else begin
                        c_nlocals <= code_rdata;
                        zcnt      <= code_rdata;
                        c_newfp   <= a.sp - SW'(c_nparams);
                        us        <= U_CZ;
                    end
                end
                U_CZ: begin
                    if (zcnt != 0) begin a.sp <= a.sp + 1'b1; zcnt <= zcnt - 1; end
                    else us <= U_CPUSH;
                end
                U_CPUSH: begin
                    a.csp   <= a.csp + 1'b1;
                    a.fp    <= c_newfp;
                    a.nloc  <= SW'(c_nparams) + SW'(c_nlocals);
                    next_pc <= c_target + 32'd8;
                    if (c_invoke) begin
                        // INVOKE: the frame is set up, nothing has retired. With step
                        // (or a stop at the current count) halt at the entry.
                        a.pc <= c_target + 32'd8;
                        if (step_on || (stop_on && a.retired == d.stop_at))
                            stop(S_HALTED, {4'd0, DBG_ENTRY});
                        else
                            us <= U_F0;
                    end else
                        us <= U_RETIRE;
                end

                // ---------------------------------------- host-call completion
                U_HCR: begin
                    if ({1'b0, 33'(a.sp)} + 34'(a.hc_nres) > 34'(d.stack_limit))
                        trap(TRAP_STACK_OVERFLOW);
                    else begin
                        a.sp <= a.sp + SW'(a.hc_nres);
                        us   <= U_RETIRE;
                    end
                end

                // ---------------------------------------- retire
                U_RETIRE: begin
                    a.retired <= a.retired + 1;
                    if (fuel_en) a.fuel <= a.fuel - 1;
                    us <= U_COMMIT;
                end
                U_COMMIT: begin
`ifdef WPU_TRACE
                    trace_line();
`endif
                    a.sig <= sig_next(a.sig, a.pc, opc, 16'(a.sp),
                                      {{(34-SW){1'b0}}, a.sp} > frame_base, stk_rdata,
                                      st_valid, st_ea, st_size, st_val);
                    a.pc <= next_pc;
                    if (r_done) begin
                        st_b[cur] <= S_DONE;
                        us <= U_SWITCH;
                    end else if (wp_pend && d.debug_en) begin
                        stop(S_HALTED, {wp_idx, DBG_WP});
                    end else if (halt_b[cur]) begin
                        stop(S_HALTED, {4'd0, DBG_HALT});
                        halt_b[cur] <= 0;
                    end else if (step_on) begin
                        stop(S_HALTED, {4'd0, DBG_STEP});
                    end else if (stop_on && a.retired == d.stop_at) begin
                        stop(S_HALTED, {4'd0, DBG_STOP});
                    end else if (quantum != 0 && q_cnt + 1 >= quantum && others_running) begin
                        rs_b[cur] <= RS_F0;               // preempted by the scheduler
                        us <= U_SWITCH;
                    end else begin
                        q_cnt <= q_cnt + 1;
                        us <= U_F0;
                    end
                end
                default: us <= U_IDLE;
            endcase
        end
    end

`ifdef WPU_TRACE
    // ------------------------------------------------------------ commit log (simulation)
    // The model's format with the context in front:
    //   @<ctx> <retired> <pc> <MNEMONIC> sp=<sp> tos=<hex|-> [M[<ea>]/<size>=<value>]
    integer trace_fd = 0;
    initial begin
        string fname;
        if ($value$plusargs("WPU_TRACE=%s", fname)) trace_fd = $fopen(fname, "w");
    end
    task automatic trace_line();
        string tos, st;
        if (trace_fd == 0) return;
        tos = ({{(34-SW){1'b0}}, a.sp} > frame_base) ? $sformatf("%0h", stk_rdata) : "-";
        st  = st_valid ? $sformatf(" M[%0h]/%0d=%0h", st_ea, st_size, st_val) : "";
        $fwrite(trace_fd, "@%0d %0d %0h %s sp=%0d tos=%s%s\n", cur, a.retired, a.pc,
                op_name(opc), a.sp, tos, st);
    endtask
    // flush when a context stops, so the host sees its complete log
    always_ff @(posedge clk)
        if (us == U_SWITCH && st_b[cur] != S_RUNNING && trace_fd != 0) $fflush(trace_fd);
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
    // ------------------------------------------------------------ "no escape" check
    // The instruction checks (traps) must catch every out-of-region access before the
    // fence does: in a correct core the fence never blocks anything (D-008, D-009).
    always_ff @(posedge clk) if (rst_n && fence_hit)
        $error("ESCAPE: fence blocked an access (ctx %0d, us %0d: code %0b/%0h stack %0b/%0h cstack %0b/%0h globals %0b/%0h table %0b/%0h mem %0b/%0h)",
               cur, us, ca_req, ca_off, sa_req, sa_off, ka_req, ka_off, ga_req, ga_off,
               ta_req, ta_off, ma_req, ma_off);
`endif
`endif

`ifdef FORMAL
`include "wpu_core_props.svh"
`endif
    /* verilator lint_on UNUSEDSIGNAL */
endmodule

`default_nettype wire
