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
// - Slots (VERSION 11, D-089): with SLOTS on, time is cut into slots of SLOT_LEN
//   cycles on a fixed grid, each given to a domain (DOM, a group of contexts) by a
//   schedule the host writes ahead. Only the slot's domain runs; in the last
//   SLOT_PAD cycles of a slot the context in the core leaves at its next instruction,
//   both caches are emptied and DDR made current, and the next domain starts on the
//   grid, whatever the last one did (SLOT_LATE counts a switch the pad did not hold).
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
//   0x5  table pool           (64-bit entries {16'b0, type_id[15:0], entry_pc[31:0]};
//        after a context's table its gates, see R_GATES)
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
    parameter int MEM_AW     = 20,   // linear-memory window in DDR: bytes = 2**MEM_AW
    parameter int CACHE_AW   = 10,   // memory cache lines (64 bytes each)
    parameter int IC_AW      = 10,   // instruction cache lines (64 bytes each)
    parameter int NBP        = 4,    // hardware breakpoints
    parameter int NWP        = 2,    // hardware watchpoints
    parameter int NKW        = 8,    // kept-wait addresses of the notify filter (R2, 1..16)
    parameter int CORES      = 1,    // cores in the build (1..16), for FEATURES: each is alike
    parameter bit FPU        = 1,    // the float unit (0: FLT and FCV are illegal instructions)
    parameter bit LINK       = 0,    // the link to another core (D-114, docs/r4.md §9)
    parameter bit LK_ID      = 0,    // which of the two this one is
    parameter logic [31:0] SL_TAIL = 32'd512, // the pad's last cycles, in which no DDR word starts
    parameter logic [31:0] BUILD_ID = 32'h0  // git hash of the build (BUILD register)
) (
    input  wire              clk,
    input  wire              rst_n,

    input  wire              h_valid,
    input  wire              h_we,
    input  wire  [31:0]      h_addr,
    input  wire  [31:0]      h_wdata,
    input  wire  [3:0]       h_be,           // byte enables of a linear-memory write (R2)
    output logic             h_ready,
    output logic [31:0]      h_rdata,

    output logic             o_running,      // a context is loaded in the core
    output logic [NCTX-1:0]  o_run,          // contexts in state RUNNING
    output logic             o_irq,          // a context stopped (IRQ_PEND & IRQ_EN != 0)

    // linear memory in DDR: AXI4 master, 128-bit (single ID; INCR bursts)
    output logic [31:0]      m_axi_araddr,
    output logic             m_axi_arvalid,
    input  wire              m_axi_arready,
    input  wire  [127:0]     m_axi_rdata,
    input  wire  [1:0]       m_axi_rresp,
    input  wire              m_axi_rlast,
    input  wire              m_axi_rvalid,
    output logic             m_axi_rready,
    output logic [31:0]      m_axi_awaddr,
    output logic             m_axi_awvalid,
    input  wire              m_axi_awready,
    output logic [127:0]     m_axi_wdata,
    output logic [15:0]      m_axi_wstrb,
    output logic             m_axi_wvalid,
    input  wire              m_axi_wready,
    input  wire  [1:0]       m_axi_bresp,
    input  wire              m_axi_bvalid,
    output logic             m_axi_bready,

    // the link: to and from the other core, registers on both sides (link_t)
    output logic [2*MEM_AW+75:0] o_link,
    input  wire  [2*MEM_AW+75:0] i_link
);
    localparam int SW  = STACK_AW + 1;      // width of sp/fp/nloc (can equal the size)
    localparam int CSW = CSTACK_AW + 1;
    localparam int CW  = (NCTX > 1) ? $clog2(NCTX) : 1;

    // every pool must fit its window of the host address map
    if (CODE_AW > 24 || STACK_AW + 3 > 24 || CSTACK_AW + 3 > 24 || GLOBALS_AW + 3 > 24 ||
        TABLE_AW + 3 > 24 || MEM_AW > 28 || NCTX < 1 || NCTX > 16 || NKW < 1 ||
        NKW > 16) begin : g_bad_params
        $error("wpu_core: a pool does not fit its host address window, or bad NCTX");
    end

    // Several registers are wider than the slice used (full ISA fields, 33-bit addresses).
    /* verilator lint_off UNUSEDSIGNAL */
    // ------------------------------------------------------------ constants
    // S_WAITING (R2, D-076): the context executed a wait that blocks; it is not
    // scheduled until a notify on its wait address wakes it (or the host: CMD_WAKE)
    // S_CALLING (VERSION 13, D-105): in a host call the core made itself: another
    // context, entered through the import's gate, runs it. It ends by that context's
    // return (RUNNING), or becomes an ordinary HOSTCALL: when the callee stops in any
    // other way, or by HALT; the host then makes the call, and finds the callee in it
    localparam logic [3:0] S_READY = 4'd0, S_RUNNING = 4'd1, S_DONE = 4'd2,
                           S_TRAPPED = 4'd3, S_HOSTCALL = 4'd4, S_HALTED = 4'd5,
                           S_PREEMPTED = 4'd6, S_WAITING = 4'd7, S_CALLING = 4'd8;
    // host-call kinds (HC_KIND): an import, memory.grow, the rest of a notify (D-076), the
    // rest of a LENT_COPY whose caller does not wait in CALLING (any more)
    localparam logic [1:0] HC_IMPORT = 2'd0, HC_GROW = 2'd1, HC_NOTIFY = 2'd2, HC_LENT = 2'd3;
    // ATOM class: op = {kind[5:3], i64[2], log2 size[1:0]} (isa.md, D-075)
    localparam logic [2:0] AK_LOAD = 3'd0, AK_STORE = 3'd1, AK_CMPXCHG = 3'd2,
                           AK_WAIT = 3'd3, AK_NOTIFY = 3'd4, AK_FENCE = 3'd5;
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
        G_SWITCHES = 12'h044, G_FILL_BUSY = 12'h048, G_NDBG = 12'h04C,
        G_DDR_BASE = 12'h050, G_DDR_SIZE = 12'h054, G_MCACHE = 12'h058, G_MEM_WIN = 12'h05C,
        G_ICACHE = 12'h060, G_IC_FILLS = 12'h064, G_IRQ_EN = 12'h068, G_IRQ_PEND = 12'h06C,
        G_CODE_OFF = 12'h070, G_PORT_BASE = 12'h074, G_SWAIT = 12'h078, G_NKW = 12'h07C;
    // slots (VERSION 11, D-089): SLOTS [0] on (rw), and read: [1] a domain runs, [7:4]
    // the slot's domain, [11:8] its index in the schedule; SLOT_LEN, SLOT_PAD (cycles,
    // rw); SCHED_N (slots in a round, 1..16, rw) and SCHED0/1 (slot i's domain in bits
    // [4i+3:4i] of SCHED0 for i < 8, SCHED1 for the rest; rw); SLOT_AT (CYCLES when the
    // current slot's grid started); SLOT_LATE (slots that started after their grid
    // start: the pad was too short); SW_MAX (the longest switch, from the pad's start
    // to both caches idle). The schedule, SLOT_LEN and SLOT_PAD are read at each slot's
    // start, so the host changes them ahead of time, never a slot under way.
    localparam logic [11:0] G_SLOTS = 12'h0C0, G_SLOT_LEN = 12'h0C4, G_SLOT_PAD = 12'h0C8,
        G_SCHED_N = 12'h0CC, G_SCHED0 = 12'h0D0, G_SCHED1 = 12'h0D4, G_SLOT_AT_LO = 12'h0D8,
        G_SLOT_AT_HI = 12'h0DC, G_SLOT_LATE = 12'h0E0, G_SW_MAX = 12'h0E4;
    // VERSION 12 (D-093): PORT_DOM [3:0] a domain (0 none): with slots on, a host access
    // to linear memory (region 8) that would start outside that domain's run window is
    // dropped (reads 0, the write is lost) and sets [8] (read; any write clears it);
    // ENGINE (read): [0] the save engine is busy, [7:4] its context, [31:16] the copies
    // it has finished (a command it ignored leaves them as they were)
    localparam logic [11:0] G_PORT_DOM = 12'h0E8, G_ENGINE = 12'h0EC;
    // VERSION 13 (D-105): the calls the core made through gates (read)
    localparam logic [11:0] G_CALLS = 12'h0F0;
    // what this core has (read): [0] the float unit
    // [1] (VERSION 16) the link to another core
    localparam logic [11:0] G_FEATURES = 12'h0F4;
    // VERSION 16 (D-114): XLINK [0] the link on (rw; it is on if either core's bit is set);
    // read: [1] it is on
    localparam logic [11:0] G_XLINK = 12'h0F8;
    // the notify filter (VERSION 10): kept-wait address i at 0x080 + 4*i (bit 0 valid,
    // [MEM_AW-1:2] a physical address in the window, as WAIT_PA)
    localparam logic [11:0] G_KW = 12'h080;
    // The DDR window is the buffer the manager gives (DDR_SIZE, at most 2**MEM_AW):
    // win_top. The code area is 2**CODE_AW bytes at code_off: by default the top of the
    // window, set with DDR_SIZE; CODE_OFF moves it (D-069). Linear memory is anywhere
    // else in the window (mem_lim). The three registers can be written only while no
    // context is RUNNING or in the core and no fill runs, so the window never changes
    // under a descriptor the core checked.
    localparam logic [32:0] WIN_MAX = 33'd1 << MEM_AW;
    localparam logic [32:0] CODE_SZ = 33'd1 << CODE_AW;
    function automatic logic [32:0] win_of(input logic [32:0] size);
        return size < WIN_MAX ? size : WIN_MAX;
    endfunction
    function automatic logic [32:0] top_of(input logic [32:0] size);
        return win_of(size) >= CODE_SZ ? win_of(size) - CODE_SZ : 33'd0;
    endfunction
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
        R_DEBUG = 8'hD8, R_DBG = 8'hDC, R_GEN = 8'hE0,
        R_WAIT_PA = 8'hB0, R_WAIT_INFO = 8'hB4, R_HC = 8'hB8, R_GROW = 8'hBC,
        R_DOM = 8'hE4,                  // the context's domain (VERSION 11, D-089)
        R_FILL_LEFT = 8'hE8,            // bytes left of the context's fill (VERSION 11)
        R_IMG = 8'hEC,                  // the context's image in the window (VERSION 12)
        // VERSION 13 (D-105): GATES: how many gates follow the context's table in its
        // region of the table pool, one an import from import 0 on. A gate: [31:0] the
        // callee's entry ([23:0]), [47:32] its tag, [51:48] the arguments, [63] valid; two
        // windows of the caller's memory it lends (VERSION 15), {[58:56], [55:52]} and
        // {[30:28], [27:24]}: 1 + the argument that is the window's address (0: none),
        // the next one is its length, in units of 1 << [58:56] bytes. LINK: [31:16]
        // the context's tag (rw); read: [0] open, [1] entered through a gate and not
        // returned to its caller, [11:8] that caller
        R_GATES = 8'hF0, R_LINK = 8'hF4,
        // VERSION 16 (D-114): GROUP [3:0]: the program's number if its threads may run on
        // both cores (alike on both), 0: a program on this core only
        R_GROUP = 8'hF8;
    // Commands (CMD register of a context; bits [31:16] = GEN for RESUME and WAKE):
    //   INVOKE: call ENTRY with the arguments the host placed on the stack.
    //   RESUME: continue after HALTED / PREEMPTED, or complete a host call.
    //   HALT:   stop after the current instruction; a RUNNING context out of the core
    //           stops at once (VERSION 11): HALTED, or HOSTCALL again if a host call it
    //           was resumed from has not completed yet (its results stay on its stack)
    //   FILL:   zero FILL_LEN bytes of the context's linear memory from FILL_ADDR.
    //   WAKE:   a WAITING context runs again (the manager's wakeups and timeouts)
    //   PARK:   a WAITING context goes to HALTED, its wait kept in WAIT_PA and WAIT_INFO
    //           (VERSION 10, D-080: the manager takes a waiter out to give its context
    //           away; decided against a notify in the same cycle, as WAKE is), only if
    //           its notifies reach the host: its address in the filter, or its SWAIT bit
    //   OPEN:   (VERSION 13) a READY or DONE context may be entered through a gate that
    //           names its tag, by a context of its domain. Any other write to one of its
    //           registers shuts it. A return through the gate opens it again.
    // A WAITING context leaves WAITING only by a notify, WAKE or PARK: INVOKE and STATE
    // writes are ignored while it waits.
    localparam logic [7:0] CMD_INVOKE = 8'd1, CMD_RESUME = 8'd2, CMD_HALT = 8'd3,
                           CMD_FILL = 8'd4, CMD_WAKE = 8'd5, CMD_PARK = 8'd6,
                           CMD_SAVE = 8'd7, CMD_LOAD = 8'd8,   // VERSION 12 (D-093)
                           CMD_OPEN = 8'd9;                    // VERSION 13 (D-105)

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
        logic [1:0]     hc_kind;        // HC_IMPORT, HC_GROW, HC_NOTIFY
        logic [5:0]     hc_idx;
        logic [15:0]    hc_nargs;
        logic [3:0]     hc_nres;
        logic [4:0]     wkn;            // HC_NOTIFY: waiters the core already woke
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
        logic [5:0]            n_gates;        // gates after the table (VERSION 13)
        logic [MEM_AW-1:0]     mem_base;       // bytes, word-aligned
        logic [32:0]           mem_bytes;
        logic [63:0]           import_cap;
        logic                  debug_en;       // debug capability
        logic [31:0]           fill_addr;
        logic [31:0]           fill_len;
    } desc_t;

    arch_t       abank [NCTX];      // architectural state of contexts not in the core
    desc_t       dbank [NCTX];      // descriptors (host writes only), but for linear memory:
    // the linear-memory region of each context (desc_t's mem_base and mem_bytes) is kept
    // in registers, so that a grow by region (R_GROW, VERSION 10) raises every
    // matching context's size in one cycle; `bank(c)` is the descriptor with them
    logic [MEM_AW-1:0] mb_base  [NCTX];
    logic [32:0]       mb_bytes [NCTX];
    logic [3:0]  st_b   [NCTX];     // context states
    logic [1:0]  rs_b   [NCTX];     // how to continue
    logic        halt_b [NCTX];     // HALT requested
    logic [15:0] gen_b  [NCTX];     // generation: +1 per INVOKE, checked by RESUME
    // calls between contexts (VERSION 13, D-105). open_b: the context may be entered
    // through a gate (it is READY or DONE). cl_v: it was, by context cl_from, and has not
    // returned there; cl_nr: with a result. cl_to: the context a CALLING one waits for.
    logic          open_b  [NCTX];
    logic [15:0]   tag_b   [NCTX];
    logic          cl_v    [NCTX];
    logic          cl_nr   [NCTX];
    logic [CW-1:0] cl_from [NCTX];
    logic [CW-1:0] cl_to   [NCTX];
    logic [31:0]   calls;
    // the windows a call lends its callee (VERSION 15): the caller's memory base, and
    // the start and end of each in that memory. Checked against the caller's memory as
    // the call is made; read only while the caller waits in CALLING, which keeps its
    // memory where it is.
    logic [MEM_AW-1:0] lw_b  [NCTX];
    logic [31:0]       lw_p0 [NCTX], lw_p1 [NCTX];
    logic [32:0]       lw_e0 [NCTX], lw_e1 [NCTX];
    // wait/notify (R2, D-076). A WAITING context waits on the word at wt_pa (an offset
    // in the DDR window: physical, so a notify matches only waiters in its own memory
    // region). w_old[i][j]: i started waiting before j (notify wakes the oldest first).
    // A timed wait (wt_tm) is the manager's: notify never wakes it, but stops to the
    // host when it matches one, as when the notifier's SWAIT bit is set (waiters the
    // manager parked).
    logic [MEM_AW-1:0] wt_pa [NCTX];
    logic        wt_tm  [NCTX];
    logic [NCTX-1:0] w_old [NCTX];
    logic [NCTX-1:0] swait;
    // the notify filter (VERSION 10): the addresses of the waits the manager keeps
    // (parked waiters); a notify on one of them with a count left stops to the host,
    // as one with the notifier's SWAIT bit set does for any address
    logic [MEM_AW-1:0] kw_pa [NKW];
    logic              kw_v  [NKW];

    arch_t          a;              // the active context
    desc_t          d;
    logic [CW-1:0]  cur;
    logic           loaded;
    logic           skip_bp;        // resumed: do not stop at a breakpoint before the first fetch

    // global
    logic [63:0]    cycles;
    logic [31:0]    quantum, q_cnt, fence_cnt, switches;
    // Fills (VERSION 11), one per context: the next word (physical), the bytes left,
    // and the region and domain the context had at the FILL. No context whose linear
    // memory starts at a filling region's base is loaded meanwhile; with slots on a
    // fill writes only in its domain's run windows, so one domain's fill never holds
    // another's (the engine takes the lowest context of the slot's domain with one
    // pending); nothing else waits for a fill.
    logic [MEM_AW-1:0] fx_addr [NCTX];
    logic [31:0]       fx_len  [NCTX];
    logic [MEM_AW-1:0] fx_base [NCTX];
    logic [3:0]        fx_dom  [NCTX];
    logic [CW-1:0]  f_sel;          // the context whose fill word is in the memory cache
    logic           f_hold;         // a word of a fill is in the memory cache
    // FILL_BUSY: the bytes left of every fill
    logic [31:0] f_left;
    always_comb begin
        f_left = '0;
        for (int c = 0; c < NCTX; c++) f_left = f_left + fx_len[c];
    end
    logic           hm_on;          // a host DDR access is in the memory cache
    logic [3:0]     port_dom;       // PORT_DOM (VERSION 12)
    logic           pd_miss;
    // The save engine (VERSION 12, D-093): CMD_SAVE copies a context's pool regions (the
    // stack up to SP and the host call's values above it, the call stack up to CSP, the
    // globals, the table) into its image in DDR (IMG, a window offset), one after the
    // other, a 64-bit slot as two words; CMD_LOAD copies them back, as many as the
    // context's registers say then. One copy at a time, of a context that is neither
    // RUNNING nor WAITING nor in the core; the context is busy (h_ctx_busy) until it
    // ends. It takes words while slots are off, in the pad once the switch is done, or
    // in its context's domain's run window, so it never shares the core's time with
    // another domain.
    localparam logic [2:0] E_NEXT = 3'd0, E_P = 3'd1, E_L = 3'd2, E_W0 = 3'd3,
                           E_W1 = 3'd4, E_R0 = 3'd5, E_R1 = 3'd6;
    logic [MEM_AW-1:0] img_b [NCTX];    // IMG
    logic           e_on, e_ld;         // busy; a load (else a save)
    logic [CW-1:0]  e_ctx;
    logic [2:0]     e_st;
    logic [1:0]     e_pool;             // 0 stack, 1 call stack, 2 globals, 3 table
    logic [31:0]    e_i;                // the slot in the pool's region
    logic [31:0]    e_n [4];            // slots to copy of each
    logic [STACK_AW-1:0]   e_sb;        // the regions' bases, as the copy began
    logic [CSTACK_AW-1:0]  e_cb;
    logic [GLOBALS_AW-1:0] e_gb;
    logic [TABLE_AW-1:0]   e_tb;
    logic [MEM_AW-1:0] e_addr;          // the next word in DDR
    logic [32:0]    e_lo, e_hi;         // the image, [e_lo, e_hi)
    logic [63:0]    e_buf;
    logic           e_mhold;            // a word of the engine's is in the memory cache
    logic [15:0]    e_cnt;              // copies finished
    // slots (VERSION 11, D-089)
    logic [3:0]     dom_b [NCTX];   // each context's domain (DOM)
    logic [3:0]     grp_b [NCTX];   // each context's program on both cores (GROUP), 0: none
    logic           sl_on;          // SLOTS[0]
    logic [31:0]    sl_len_r, sl_pad_r;   // as written
    logic [31:0]    sl_len, sl_runw;      // the current slot's: its length, its run window
    logic [31:0]    sl_t;           // cycles since the current slot's grid start
    logic [63:0]    sl_at;          // CYCLES then
    logic [4:0]     sched_n;
    logic [3:0]     sched [16];
    logic [3:0]     sl_idx, sl_dom; // the slot's index in the schedule, its domain
    logic           sl_run;         // the slot's domain has started (its switch is done)
    logic           sl_tq;          // the slot's last SL_TAIL cycles (from the cycle before)
    logic           sl_due;         // the grid has reached the next slot's start
    logic           sl_first;       // just switched on: the first slot's grid starts with it
    logic           sl_inv;         // the switch has emptied the caches; waiting for idle
    logic           sl_flushed;     // the switch is done: nothing loaded, caches empty
    logic [31:0]    sl_late, sw_t, sw_max;
    // a domain may run: slots off, or the slot's run window, its switch done
    wire            sl_go = sl_run && sl_t < sl_runw;
    logic           bp_en  [NBP];
    logic [3:0]     bp_ctx [NBP];
    logic [31:0]    bp_pc  [NBP];
    logic [1:0]     wp_mode [NWP];  // bit 0 loads, bit 1 stores
    logic [3:0]     wp_ctx  [NWP];
    logic [31:0]    wp_lo   [NWP];
    logic [31:0]    wp_hi   [NWP];

    // ------------------------------------------------------------ micro-states
    // Fast path (docs/core.md §2): F fetch, D decode, X execute. A simple instruction
    // retires in X and fetches the next one there, so it takes two cycles (D, X).
    typedef enum logic [5:0] {
        U_IDLE, U_F, U_D, U_F2, U_D2, U_X,
        U_MR, U_MW, U_LW, U_SW, U_MUL, U_DIV, U_SEL, U_TR, U_TRW, U_FPU,
        U_BT1, U_BT2, U_MVR, U_MVW, U_MVDONE, U_RETPOP, U_RETW,
        U_CI, U_CIW, U_CF0, U_CF1, U_CZ, U_RET1, U_RET2, U_HCR,
        U_AA, U_NTF, U_APUSH,               // atomics (R2): address, notify, push
        // a program on both cores (VERSION 16): take the link (LK), the writes are at the
        // other core (LQ)
        U_LK, U_LQ,
        // calls through a gate (VERSION 13): read the gate (G0, G1), match its tag (G2),
        // take the arguments (G0 .. GA), enter the callee (GC), put them on its stack
        // (GW); GR: back to the caller. GL: the windows it lends
        U_G0, U_G1, U_G2, U_GA, U_GL, U_GC, U_GW, U_GR,
        // a piece of a memory copy or fill (VERSION 15): the ends (B0), the checks and
        // the piece (B1, B2), read its source (BR), write it (BW), the rest (BE)
        U_B0, U_B1, U_B2, U_BR, U_BW, U_BE,
        U_SWITCH
    } ustate_t;
    ustate_t us;
    // the core saves the active context and loads another in this cycle: the host's
    // writes to contexts wait
    wire     u_sw = us == U_SWITCH || us == U_GC || us == U_GR;

    // current instruction
    logic [31:0] w0, ib;
    logic [63:0] imm;
    logic [31:0] next_pc;
    wire  [9:0]  opc = w0[11:2];
    wire  [3:0]  icls = w0[5:2];
    wire  [5:0]  iop = w0[11:6];
    wire  [3:0]  ik = w0[15:12];
    wire  [15:0] ia = w0[31:16];

    // Top of stack: a copy of stack[sp - 1], valid whenever sp > fp + nloc in U_D, U_X
    // and the states after them (the stack RAM stays complete: writes go through).
    // In U_X, stk_rdata holds stack[sp - 2] (or the local of LOCAL_GET), read in U_D.
    logic [63:0] tos;
    logic        from_pf;           // U_D: fetched by the previous instruction's U_X
    logic        nf_v;              // U_X: code_rdata holds the next sequential instruction
    logic        dl_v;              // U_D: decode dl_w, not code_rdata
    logic        dl_ok;             // U_LW/U_SW: dl_w holds the next instruction
    logic [63:0] dl_w;
    logic        fw_v;              // U_X: the operand is fw_d (written while it was read)
    logic [63:0] fw_d;
    logic        tr_ret;            // U_TR: retire after reloading tos (else fetch)
    logic [63:0] p0, p1;            // tos and the second operand, kept for slow paths
    // memory access (word-wide: up to three words for an unaligned 8-byte access)
    logic [32:0] ea;
    logic [3:0]  msize;
    logic [1:0]  mi, mw_n;          // word counter, number of words
    logic [63:0] mval;
    logic [95:0] mbuf, ms_d;        // load words; store data shifted into place
    logic [11:0] ms_be;             // store byte enables
    // commit record: folded into the signature (and the trace) the cycle after retire
    logic        cr_v, cr_tv, cr_st;
    logic [CW-1:0] cr_ctx;
    logic [63:0] cr_ret, cr_tos, cr_val;
    logic [31:0] cr_pc;
    logic [9:0]  cr_opc;
    logic [SW-1:0] cr_sp;
    logic [32:0] cr_ea;
    logic [3:0]  cr_size;
    // value moves (branch keep/drop, return)
    logic [SW-1:0] mv_src, mv_dst;
    logic [3:0]    mv_n, mv_i;
    logic          mv_ret;              // 1: return sequence, 0: branch
    logic          mv_tail;             // with mv_ret: a tail call (enter c_target after)
    logic [15:0]   mv_drop;
    logic [31:0]   mv_target;
    // calls
    logic [31:0]   c_target, c_ret, zcnt;
    logic          c_tail;              // the call is a tail call: no call-stack push
    logic          c_invoke;
    // calls through a gate: the gate, the arguments on their way
    logic [63:0]   g_ent;
    logic [63:0]   g_buf [16];
    logic [3:0]    g_i, g_qi;           // next argument; the one arriving now (g_q)
    logic          g_q;
    wire           g_take = (us == U_G0 || us == U_G1 || us == U_G2 || us == U_GA) &&
                            16'(g_i) < a.hc_nargs;
    logic [NCTX-1:0] g_m;               // open contexts with the gate's tag, of cur's domain
    logic [CW-1:0] g_to;                // the callee
    // the windows it lends: which argument (+ 1), its unit, address, length and end
    wire  [3:0]    gw_a0 = g_ent[55:52], gw_a1 = g_ent[27:24];
    logic [31:0]   gw_p [2], gw_n;
    logic [32:0]   gw_e [2];
    logic          gw_bad;
    logic [2:0]    gw_i;                // [2] which window, [1:0] the step
    wire  [3:0]    gw_a   = gw_i[2] ? gw_a1 : gw_a0;
    wire  [38:0]   gw_len = 39'(gw_n) << (gw_i[2] ? g_ent[30:28] : g_ent[58:56]);
    // br_table
    logic [35:0]   bt_ent;
    // memory.copy and memory.fill (VERSION 15, D-106): an execution moves one piece, at
    // most a line of the destination, and leaves the operands of the rest on the stack;
    // a copy to a higher address goes from the end down. The operands: the destination
    // bk_d, the source (the value of a fill) p1, the length p0. A piece's source goes
    // through g_buf, shifted to the destination's place in a word, so that a piece may
    // overlap its own source.
    logic [31:0]   bk_d;
    logic [32:0]   bk_de, bk_se;        // the ends of destination and source
    logic          bk_down, bk_last;    // from the end down; the piece is the last one
    logic [6:0]    bk_m;                // its bytes; its destination is ea
    logic [32:0]   bk_a;                // the next word's address
    logic [1:0]    bk_r;                // the source's place in a word
    logic [31:0]   bk_nd, bk_ns, bk_nn; // the operands of the rest
    logic [1:0]    bk_w;                // the next of them to go on the stack
    logic [4:0]    bk_i;                // the next word
    logic [31:0]   bk_prev;             // the source word before the one arriving
    wire           bk_fill = opc == OPC_MEMORY_FILL;
    wire           bk_lent = opc == OPC_LENT_COPY;
    logic          bk_live;             // the caller waits in CALLING (in the last cycle)
    logic [MEM_AW-1:0] bk_lb;           // the window: its base, start, end
    logic [31:0]   bk_lp;
    logic [32:0]   bk_le, bk_la;        // the source's address in the caller's memory
    wire           ln_rd = us == U_BR && bk_lent;       // the core reads the window
    wire  [4:0]    bk_dw   = 5'((7'(ea[1:0]) + bk_m + 7'd3) >> 2);     // words written
    wire  [4:0]    bk_sw   = 5'((7'(bk_r) + bk_m + 7'd3) >> 2);        // words read
    wire           bk_off  = bk_r > ea[1:0];   // the first word written needs two read
    wire  [1:0]    bk_sh   = bk_r - ea[1:0];
    wire  [1:0]    bk_end  = ea[1:0] + bk_m[1:0] - 2'd1;                // the last byte's place
    // (a lent piece may still be the host's while it is read: its operands stay)
    wire           bk_sreq = ((us == U_BR && !bk_lent) || us == U_BW || us == U_BE) && !bk_last && bk_w != 2'd3;
    logic [31:0]   bk_word;             // the word for g_buf
    // multiplier (pipelined: inputs, product, 2 more stages, so DSP48 cascades meet timing)
    logic [63:0]   mul_a, mul_b, mul_s0, mul_s1, mul_s2;
    logic [2:0]    mul_cnt;
    // float unit (D-064): started from U_X, U_FPU waits for it
    logic          fp_go, fp_cv, fp_done;
    logic [5:0]    fp_op;
    logic [63:0]   fp_a, fp_b, fp_y;
    logic [1:0]    fp_trap;
    // divider
    logic [63:0]   dv_q, dv_r, dv_d;
    logic [6:0]    dv_cnt;
    logic          dv_negq, dv_negr, dv_rem, dv_w64;
    // atomics (R2, D-075, D-076): U_AA checks the address, then U_MR reads, U_MW
    // writes, U_APUSH pushes a_res; a notify wakes waiters in U_NTF, one per cycle
    logic          at_push;             // U_MW: an atomic store, then push a_res
    logic          a_yld;               // D-081: the atomic left memory unchanged
    logic [63:0]   a_res;               // the atomic's result
    logic          wt_go;               // retire enters WAITING (a wait that blocks)
    logic          wt_tmn;              // ... a timed one
    logic [MEM_AW-1:0] n_pa;            // the physical address of the wait or notify
    logic [31:0]   n_left;              // notify: waiters it may still wake
    logic [4:0]    n_woken;             // notify: waiters it woke
    // retire bookkeeping
    logic          r_done;
    logic          st_valid;
    logic          wp_pend;             // a watchpoint matched this instruction
    logic [3:0]    wp_idx;

    // ------------------------------------------------------------ memories
    // core side (port A): request + offset in the context's region, then the fence
    // code: a fetch reads the word at cf_off and, with cf_two, the next one (the pool is
    // two banks of 32-bit words, even and odd, so both arrive in the same cycle)
    logic            cf_req, cf_two;  logic [32:0] cf_off;
    wire  [32:0]     ca0_off = cf_off, ca1_off = cf_off + 33'd4;
    wire             ca0_req = cf_req, ca1_req = cf_req && cf_two;
    logic            sa_req;  logic sa_we; logic [SW-1:0] sa_off; logic [63:0] sa_wdata;
    logic            sr_req;  logic [SW-1:0] sr_off;     // stack read of the next instruction (U_X)
    logic            ka_req;  logic ka_we; logic [CSW-1:0] ka_off; logic [63:0] ka_wdata;
    logic            ga_req;  logic ga_we; logic [31:0] ga_off; logic [63:0] ga_wdata;
    logic            ta_req;  logic [31:0] ta_off;
    logic            ma_req;  logic [3:0] ma_we; logic [32:0] ma_off; logic [31:0] ma_wdata;

    wire ca0_ok = ca0_off < {1'b0, d.code_len};
    wire ca1_ok = ca1_off < {1'b0, d.code_len};
    wire sa_ok = sa_off < d.stack_limit;
    wire sr_ok = sr_off < d.stack_limit;
    wire ka_ok = ka_off < d.cstack_limit;
    wire ga_ok = ga_off < d.n_globals;
    // (a gate is after the table: U_G0 alone reads there)
    wire ta_ok = us == U_G0 ? a.hc_idx < d.n_gates : ta_off < d.table_len;
    // (the source of a LENT_COPY: the window, in the memory of the caller)
    wire ma_ok = ln_rd ? bk_live && ma_off >= {1'b0, bk_lp[31:2], 2'b00} && ma_off < bk_le :
                         ma_off < d.mem_bytes;
    wire fence_hit = (ca0_req && !ca0_ok) || (ca1_req && !ca1_ok) || (sa_req && !sa_ok) || (sr_req && !sr_ok) || (ka_req && !ka_ok) ||
                     (ga_req && !ga_ok) || (ta_req && !ta_ok) || (ma_req && !ma_ok);

    wire [CODE_AW-1:0]    code_phys0 = d.code_base + CODE_AW'(ca0_off);
    wire [CODE_AW-1:0]    code_phys1 = d.code_base + CODE_AW'(ca1_off);
    wire [STACK_AW-1:0]   stk_phys  = d.stack_base + STACK_AW'(sa_off);
    wire [STACK_AW-1:0]   stk_rphys = d.stack_base + STACK_AW'(sr_off);
    wire [CSTACK_AW-1:0]  cs_phys   = d.cstack_base + CSTACK_AW'(ka_off);
    wire [GLOBALS_AW-1:0] gl_phys   = d.globals_base + GLOBALS_AW'(ga_off);
    wire [TABLE_AW-1:0]   tb_phys   = d.table_base + TABLE_AW'(ta_off);
    wire [MEM_AW-1:0]     mm_phys   = (ln_rd ? bk_lb : d.mem_base) + MEM_AW'(ma_off);

    logic            m_stall;           // the memory cache holds the core this cycle
    logic            i_stall;           // the instruction cache holds the core
    wire             stall = m_stall || i_stall;
    // While a cache holds the core (stall) no other RAM is accessed: their outputs keep
    // what the frozen state is using (U_X executes from code_rdata and stk_rdata while
    // it fetches the next ones), and the requests go out in the cycle that proceeds.
    // Each cache takes requests only when the other one does not hold the core.
    wire             code0_a_en = ca0_req && ca0_ok;
    wire             code1_a_en = ca1_req && ca1_ok;
    // stack: the core reads on port A and writes on port B (the host uses port B when
    // the core does not write), so U_X can write and read for the next instruction at once
    wire             stk_a_en  = ((sa_req && !sa_we && sa_ok) || (sr_req && sr_ok)) && !stall;
    wire             stk_w_en  = sa_req && sa_we && sa_ok && !stall;
    wire             cs_a_en   = ka_req && ka_ok && !stall;
    wire             gl_a_en   = ga_req && ga_ok && !stall;
    wire             tb_a_en   = ta_req && ta_ok && !stall;
    wire             mm_a_en   = ma_req && ma_ok && !i_stall;
    logic [63:0]     code_rdata;    // {word at cf_off + 4, word at cf_off}
    logic [31:0]     mm_rdata;
    logic            mm_b_done;
    logic [31:0]     ddr_base;          // DDR window (manager; second barrier)
    logic [32:0]     ddr_size;
    logic [32:0]     win_top;           // win_of(ddr_size)
    // what of the window the caches may address: all of it, or nothing if it passes 4 GiB.
    // A register, written with the two above: it begins the caches' longest paths
    logic [32:0]     win_size;
    function automatic logic [32:0] fit_of(input logic [31:0] base, input logic [32:0] size);
        return 34'(base) + 34'(size) <= 34'h1_0000_0000 ? size : 33'd0;
    endfunction
    logic [32:0]     code_off;          // the code area's offset in the window
    // the host port's linear-memory region (128 MiB) shows the window from here
    // (D-072: the window may be 256 MiB, MEM_AW 28)
    logic [MEM_AW-1:0] port_base;
    // linear memory below the code area ends here
    wire  [32:0]     lo_top = code_off < win_top ? code_off : win_top;
    wire             layout_ok;         // the window registers may be written
    logic            mc_inv, mc_idle, mc_drained;
    logic [15:0]     mc_err;
    logic            ic_idle, ic_inv_req, ic_inv_ack;
    logic [15:0]     ic_err;
    logic [31:0]     ic_fills;
    logic [63:0]     stk_rdata, cs_rdata, gl_rdata, tb_rdata;

    // host side (port B)
    logic            hq_we;         // the pending host access (host port, below)
    logic [31:0]     hq_addr, hq_wdata;
    logic [3:0]      hq_be;
    logic            stk_b_en;  logic [7:0] stk_b_we;  logic [STACK_AW-1:0] stk_b_addr;
    logic            cs_b_en;   logic [7:0] cs_b_we;   logic [CSTACK_AW-1:0] cs_b_addr;
    logic            gl_b_en;   logic [7:0] gl_b_we;   logic [GLOBALS_AW-1:0] gl_b_addr;
    logic            tb_b_en;   logic [7:0] tb_b_we;   logic [TABLE_AW-1:0] tb_b_addr;
    logic            mm_b_en;   logic [3:0] mm_b_we;   logic [MEM_AW-3:0] mm_b_addr;
    logic [31:0]     b_wdata32, mm_b_rdata;
    logic [31:0]     mm_b_wdata;        // the memory cache's port b: the host's word or the fill's zero
    logic [63:0]     stk_b_rdata, cs_b_rdata, gl_b_rdata, tb_b_rdata;
    logic [63:0]     p_b_wdata [4];     // the pools' port b data, each its own: the host's word, or the engine's slot

    // code: the code area of the DDR window behind the instruction cache (D-067); a
    // fetch of word 1 is enabled only inside the region, like word 0
    logic [31:0]     ic_araddr, mc_araddr;
    logic            ic_arvalid, ic_arready, ic_rvalid, ic_rready;
    logic            mc_arvalid, mc_arready, mc_rvalid, mc_rready;
    /* verilator lint_off UNUSEDSIGNAL */
    wire             unused_cphys1 = ^code_phys1;
    /* verilator lint_on UNUSEDSIGNAL */
    // the cache never covers the whole code area (a tag needs at least one bit)
    localparam int IC_LINES_AW = IC_AW < CODE_AW - 7 ? IC_AW : CODE_AW - 7;
    wpu_icache #(.CODE_AW(CODE_AW), .MEM_AW(MEM_AW), .IC_AW(IC_LINES_AW)) u_code (.clk, .rst_n,
        .en0(code0_a_en), .en1(code1_a_en), .hold(m_stall), .addr(code_phys0[CODE_AW-1:2]),
        .rdata(code_rdata), .stall(i_stall),
        .drained(mc_drained), .inv_all(mc_inv), .inv_req(ic_inv_req),
        .inv_line(hq_addr[CODE_AW-1:6]), .inv_ack(ic_inv_ack),
        .ddr_base, .win_size, .code_off(code_off), .idle(ic_idle), .axi_err(ic_err), .fills(ic_fills),
        .m_araddr(ic_araddr), .m_arvalid(ic_arvalid), .m_arready(ic_arready),
        .m_rdata(m_axi_rdata), .m_rresp(m_axi_rresp), .m_rlast(m_axi_rlast),
        .m_rvalid(ic_rvalid), .m_rready(ic_rready));
    wpu_rd_arb u_rd_arb (.clk, .rst_n,
        .s0_araddr(mc_araddr), .s1_araddr(ic_araddr), .s0_arvalid(mc_arvalid),
        .s1_arvalid(ic_arvalid), .s0_arready(mc_arready), .s1_arready(ic_arready),
        .s0_rvalid(mc_rvalid), .s1_rvalid(ic_rvalid), .s0_rready(mc_rready),
        .s1_rready(ic_rready), .m_araddr(m_axi_araddr), .m_arvalid(m_axi_arvalid),
        .m_arready(m_axi_arready), .m_rvalid(m_axi_rvalid), .m_rlast(m_axi_rlast),
        .m_rready(m_axi_rready));
    wpu_ram2 #(.W(64), .AW(STACK_AW)) u_stack (.clk,
        .a_en(stk_a_en), .a_we(8'b0), .a_addr(sr_req ? stk_rphys : stk_phys), .a_wdata(64'b0),
        .a_rdata(stk_rdata), .b_en(stk_w_en || stk_b_en), .b_we(stk_w_en ? 8'hFF : stk_b_we),
        .b_addr(stk_w_en ? stk_phys : stk_b_addr), .b_wdata(stk_w_en ? sa_wdata : p_b_wdata[0]),
        .b_rdata(stk_b_rdata));
    wpu_ram2 #(.W(64), .AW(CSTACK_AW)) u_cstack (.clk,
        .a_en(cs_a_en), .a_we({8{ka_we}}), .a_addr(cs_phys), .a_wdata(ka_wdata),
        .a_rdata(cs_rdata), .b_en(cs_b_en), .b_we(cs_b_we), .b_addr(cs_b_addr),
        .b_wdata(p_b_wdata[1]), .b_rdata(cs_b_rdata));
    wpu_ram2 #(.W(64), .AW(GLOBALS_AW)) u_globals (.clk,
        .a_en(gl_a_en), .a_we({8{ga_we}}), .a_addr(gl_phys), .a_wdata(ga_wdata),
        .a_rdata(gl_rdata), .b_en(gl_b_en), .b_we(gl_b_we), .b_addr(gl_b_addr),
        .b_wdata(p_b_wdata[2]), .b_rdata(gl_b_rdata));
    wpu_ram2 #(.W(64), .AW(TABLE_AW)) u_table (.clk,
        .a_en(tb_a_en), .a_we(8'b0), .a_addr(tb_phys), .a_wdata(64'b0),
        .a_rdata(tb_rdata), .b_en(tb_b_en), .b_we(tb_b_we), .b_addr(tb_b_addr),
        .b_wdata(p_b_wdata[3]), .b_rdata(tb_b_rdata));
    // the link (D-114): all of it from registers of the core that sends it
    typedef struct packed {
        // the cache: a write; the answer to one of the other's; the counts of writes
        logic v; logic [MEM_AW-3:0] addr; logic [31:0] data; logic [3:0] be;
        logic clash; logic [4:0] snap, in, done;
        logic ph, on;                       // this cycle is the sender's; its XLINK bit
        logic hold; logic [3:0] grp;        // it holds the link, for this program
        logic sl_on; logic [3:0] sl_dom;    // its slots
        // a notify for the other core's waiters, and the answer to one
        logic nreq; logic [MEM_AW-1:0] npa; logic [4:0] nleft;
        logic nack; logic [4:0] ncnt; logic nneed;
    } link_t;
    link_t lo, li;
    assign o_link = lo;
    assign li     = LINK ? i_link : '0;
    logic        lk_set, lk_on, lk_all, lk_ph, lk_same, lk_off, lk_quiet;
    logic [3:0]  lk_dly;                    // on for so long on both sides
    logic        hold, lk_w;
    logic [3:0]  a_grp;                     // the loaded context's GROUP
    wire         lk_ctx = LINK && lk_on && a_grp != 0;
    logic        nr_req, nr_done, nr_need, nr_first;            // a notify's part at the other core
    // which core's waiters come first: a step a notify through a sequence of 127. (In strict turn,
    // a program that notifies two addresses one after the other would ask the same core first for each, always.)
    logic [6:0]  nr_seq;
    logic        rn_on, rn_ack, rn_need, rn_kw;                 // the other core's notify here
    logic [4:0]  rn_cnt, rn_left;
    logic [NCTX-1:0] rn_m;                  // waiters at its address
    if (LINK) begin : g_lk
        assign {lo.ph, lo.on, lo.hold, lo.grp} = {lk_ph, lk_set, hold, a_grp};
        assign {lo.sl_on, lo.sl_dom} = {sl_on, sl_dom};
        assign {lo.nreq, lo.npa, lo.nleft} = {nr_req, n_pa, n_left > 32'd31 ? 5'd31 : n_left[4:0]};
        assign {lo.nack, lo.ncnt, lo.nneed} = {rn_ack, rn_cnt, rn_need};
        always_ff @(posedge clk) begin
            // the cycles are taken in turn: core 1 follows core 0, whenever it left reset
            lk_ph   <= rst_n && (LK_ID ? li.ph : !lk_ph);
            lk_on   <= rst_n && (lk_set || li.on);
            // both cores keep to their cycles before the first write goes over the link
            lk_dly  <= {lk_dly[2:0], lk_on && rst_n};
            lk_all  <= &lk_dly && lk_on && rst_n;
            // with slots a write under way is of the slot's domain (each switch ends with
            // DDR current): only that domain's own requests wait for it
            lk_same <= !sl_on || !li.sl_on || sl_dom == li.sl_dom;
            lk_off  <= rst_n && li.hold && li.grp == a_grp;
        end
    end else begin : g_lk
        assign {lo.ph, lo.on, lo.hold, lo.grp, lo.sl_on, lo.sl_dom, lo.nreq, lo.npa, lo.nleft,
                lo.nack, lo.ncnt, lo.nneed} = '0;
        assign {lk_ph, lk_on, lk_dly, lk_all, lk_same, lk_off} = '0;
    end
    // linear memory: the DDR window behind the cache (port b: host and fill engine)
    wpu_mcache #(.MEM_AW(MEM_AW), .CACHE_AW(CACHE_AW), .LINK(LINK)) u_mem (.clk, .rst_n,
        .a_lk(lk_ctx), .b_lk(lk_all),
        .link_on(lk_on), .link_ph(lk_ph), .lk_same, .lk_off, .lk_quiet,
        .x_v(lo.v), .x_addr(lo.addr), .x_data(lo.data), .x_be(lo.be), .x_clash(lo.clash),
        .x_snap(lo.snap), .x_in(lo.in), .x_done(lo.done),
        .y_v(li.v), .y_addr(li.addr), .y_data(li.data), .y_be(li.be), .y_clash(li.clash),
        .y_snap(li.snap), .y_in(li.in), .y_done(li.done),
        .a_en(mm_a_en), .a_want(ma_req && !i_stall), .a_we(ma_we),
        .a_addr(mm_phys[MEM_AW-1:2]), .a_wdata(ma_wdata),
        .a_rdata(mm_rdata), .a_stall(m_stall),
        .b_req(mm_b_en), .b_we(mm_b_we), .b_addr(mm_b_addr), .b_wdata(mm_b_wdata),
        .b_done(mm_b_done), .b_rdata(mm_b_rdata),
        .ddr_base, .win_size, .inv_req(mc_inv), .idle(mc_idle), .drained(mc_drained),
        .axi_err(mc_err),
        .m_araddr(mc_araddr), .m_arvalid(mc_arvalid), .m_arready(mc_arready),
        .m_rdata(m_axi_rdata), .m_rresp(m_axi_rresp), .m_rlast(m_axi_rlast),
        .m_rvalid(mc_rvalid), .m_rready(mc_rready),
        .m_awaddr(m_axi_awaddr), .m_awvalid(m_axi_awvalid), .m_awready(m_axi_awready),
        .m_wdata(m_axi_wdata), .m_wstrb(m_axi_wstrb), .m_wvalid(m_axi_wvalid),
        .m_wready(m_axi_wready), .m_bresp(m_axi_bresp), .m_bvalid(m_axi_bvalid),
        .m_bready(m_axi_bready));

    // ------------------------------------------------------------ helpers
    assign o_running = loaded;
    // live: RUNNING, or WAITING for a notify (a timed wait is the manager's, a stop), or
    // CALLING (its callee is live, or it leaves CALLING in this cycle)
    always_comb for (int c = 0; c < NCTX; c++)
        o_run[c] = st_b[c] == S_RUNNING || (st_b[c] == S_WAITING && !wt_tm[c]) ||
                   st_b[c] == S_CALLING;
    logic [NCTX-1:0] f_pend;        // contexts with a fill pending
    always_comb for (int c = 0; c < NCTX; c++) f_pend[c] = fx_len[c] != 0;
    assign layout_ok = !loaded && o_run == '0 && f_pend == '0 && !e_on;
    // Stop interrupt (D-069): a context leaving RUNNING sets its IRQ_PEND bit; the host
    // clears bits by writing 1s; the line is high while an enabled bit is pending.
    logic [NCTX-1:0] run_q, irq_en, irq_pend;
    // (a callee's return to its caller, which opens it, is no stop: VERSION 13)
    logic [NCTX-1:0] run_fell;
    always_comb for (int c = 0; c < NCTX; c++) run_fell[c] = run_q[c] && !o_run[c] && !open_b[c];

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

    // the gates of a table that ends at `at`: inside the pool, none behind its end. (With the
    // table's length as the bank has it: where `lim` shortens it, no gate fits either way,
    // and this need not wait for `lim`: it was the longest path.)
    function automatic logic [5:0] gates_lim(input logic [5:0] v, input logic [32:0] at);
        logic [32:0] room;
        room = (33'd1 << TABLE_AW) - at;
        return (at >= (33'd1 << TABLE_AW)) ? 6'd0 : (33'(v) > room) ? 6'(room) : v;
    endfunction

    // limit for a linear-memory region at `base`: inside the window, not into the code
    // area (below it, or above it)
    function automatic logic [32:0] mem_lim(input logic [31:0] v, input logic [31:0] base);
        logic [32:0] room;
        if (33'(base) < lo_top) room = lo_top - 33'(base);
        else if (34'(base) >= 34'(code_off) + 34'(CODE_SZ) && 33'(base) < win_top)
            room = win_top - 33'(base);
        else room = 33'd0;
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
        y.n_gates      = gates_lim(x.n_gates, 33'(x.table_base) + 33'(x.table_len));
        y.mem_base     = {x.mem_base[MEM_AW-1:2], 2'b00};
        y.mem_bytes    = (x.mem_bytes > mem_lim(32'hFFFF_FFFF, 32'(y.mem_base)))
                         ? mem_lim(32'hFFFF_FFFF, 32'(y.mem_base)) : x.mem_bytes;
        return y;
    endfunction

    // context c's descriptor: the bank's, with its linear-memory region from mb_*
    function automatic desc_t bank(input logic [CW-1:0] c);
        desc_t y;
        y = dbank[c];
        y.mem_base  = mb_base[c];
        y.mem_bytes = mb_bytes[c];
        return y;
    endfunction

    wire [33:0] frame_base = 34'(a.fp) + 34'(a.nloc);      // fp + nloc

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
    wire is_flt = icls == CLS_FLT || icls == CLS_FCV;
    wire fp_unary = icls == CLS_FCV || iop[4:0] < 5'd7;     // FLT: abs .. sqrt take one
    wire is_mul = (icls == CLS_ALU) && (iop[4:0] == 5'd5);
    // one ALU: unary ops take the top of stack, binary ops (a = second popped, b = top)
    wire        alu_unary = (icls == CLS_CONV) || (icls == CLS_ALU && iop[4:0] < 5'd3) ||
                            (icls == CLS_CMP && iop[4:0] == 5'd0);
    wire [63:0] nos = fw_v ? fw_d : stk_rdata;   // in U_X: stack[sp - 2] or the local
    wire [63:0] alu_y = alu(icls, iop, alu_unary ? tos : nos, alu_unary ? 64'd0 : tos);

    // the source word that arrives and the one before it, shifted
    always_comb case (bk_sh)
        2'd0: bk_word = mm_rdata;
        2'd1: bk_word = {mm_rdata[7:0], bk_prev[31:8]};
        2'd2: bk_word = {mm_rdata[15:0], bk_prev[31:16]};
        2'd3: bk_word = {mm_rdata[23:0], bk_prev[31:24]};
    endcase
    wire       bk_g  = us == U_BR && bk_i > 5'(bk_off);
    wire [3:0] bk_gi = 4'(bk_i - 5'd1 - 5'(bk_off));
    wire [63:0] g_out = g_buf[us == U_BW ? bk_i[3:0] : us != U_GL ? g_i :
                              gw_i[0] ? gw_a : gw_a - 4'd1];
    always_ff @(posedge clk)
        if ((g_q || bk_g) && !stall)
            g_buf[bk_g ? bk_gi : g_qi] <= {stk_rdata[63:32], bk_g ? bk_word : stk_rdata[31:0]};

    always_ff @(posedge clk) begin
        mul_a  <= p1;              // the low bits of a product depend only on the low bits
        mul_b  <= p0;
        mul_s0 <= mul_a * mul_b;
        mul_s1 <= mul_s0;
        mul_s2 <= mul_s1;
    end

    if (FPU) begin : g_fpu
        wpu_fpu u_fpu (.clk, .rst_n, .start(fp_go), .cv(fp_cv), .op(fp_op), .a(fp_a), .b(fp_b),
                       .done(fp_done), .y(fp_y), .trap(fp_trap));
    end else begin : g_no_fpu
        assign {fp_done, fp_y, fp_trap} = '0;
    end
    // done is one cycle; a cache may hold the core in that cycle, so keep it until the
    // next start (y and trap stay until then)
    logic fp_got;
    wire  fp_fin = fp_done || (fp_got && !fp_go);  // not the last result while starting
    always_ff @(posedge clk) begin
        if (!rst_n || fp_go) fp_got <= 0;
        else if (fp_done) fp_got <= 1;
    end

    // Commit signature: folds one commit-log line into a 64-bit hash (sw/wpu/model.py
    // commit_sig computes the same from the model's state).
    function automatic logic [63:0] rotl64(input logic [63:0] v, input int n);
        return (v << n) | (v >> (64 - n));
    endfunction
    function automatic logic [63:0] sig_next(
            input logic [63:0] s, input logic [31:0] cpc, input logic [9:0] code,
            input logic [15:0] csp_, input logic tos_v, input logic [63:0] tv,
            input logic stv, input logic [32:0] stea, input logic [3:0] stsz,
            input logic [63:0] stval);
        logic [63:0] x, y, z, v, t;
        x = {cpc, tos_v, stv, 4'd0, code, csp_};
        y = tos_v ? tv : 64'd0;
        z = stv ? {27'd0, stea, stsz} : 64'd0;
        v = stv ? stval : 64'd0;
        t = rotl64(s, 7) ^ x;
        t = t + y;
        t = rotl64(t, 17) ^ (z << 20);
        return t + v;
    endfunction
    wire [32:0] ea_w = {ea[32:2], 2'b00} + {29'd0, mi, 2'b00};   // word mi of the access

    // ------------------------------------------------------------ scheduler
    // A context may be loaded: RUNNING; with slots on, of the slot's domain while it
    // runs (VERSION 11); and its linear memory is not being filled (a fill of its
    // region, at instantiation or memory.grow, ends before it runs).
    logic [NCTX-1:0] can_run, may_load, f_blk;
    always_comb for (int c = 0; c < NCTX; c++) begin
        f_blk[c] = 0;
        for (int k = 0; k < NCTX; k++)
            if (fx_len[k] != 0 && fx_base[k] == mb_base[c]) f_blk[c] = 1;
        may_load[c] = (!sl_on || (sl_go && dom_b[c] == sl_dom)) && !f_blk[c];
        can_run[c] = st_b[c] == S_RUNNING && may_load[c];
    end
    // next context that may run after `cur`, round-robin (cur itself last)
    logic          nxt_v;
    logic [CW-1:0] nxt;
    always_comb begin
        nxt_v = 0;
        nxt = cur;
        for (int i = NCTX; i >= 1; i--) begin
            logic [CW:0] j;
            j = (CW+1)'(cur) + (CW+1)'(i);
            if (j >= (CW+1)'(NCTX)) j = j - (CW+1)'(NCTX);
            if (can_run[CW'(j)]) begin nxt_v = 1; nxt = CW'(j); end
        end
    end
    // the context a load takes: the scheduler's, or a call's other end (VERSION 13)
    wire [CW-1:0] ld_n = us == U_GC ? g_to : us == U_GR ? cl_from[cur] : nxt;
    // a call may enter its callee now: still open with the gate's tag (g_m is a cycle
    // old, and whatever the host writes to a context shuts it), and it may be loaded
    wire g_enter = g_m[g_to] && open_b[g_to] && may_load[g_to] && !halt_b[cur];
    // the callee may return to its caller now: that still waits for it, is of its domain
    // still (the host may give a WAITING context another), and gets as many results as
    // it expects
    wire g_live  = cl_v[cur] && st_b[cl_from[cur]] == S_CALLING && cl_to[cl_from[cur]] == cur;
    wire g_back  = g_live &&
                   dom_b[cl_from[cur]] == dom_b[cur] &&
                   a.sp == SW'(cl_nr[cur]) && may_load[cl_from[cur]];
    logic others_running;
    always_comb begin
        others_running = 0;
        for (int c = 0; c < NCTX; c++)
            if (can_run[c] && CW'(c) != cur) others_running = 1;
    end
    // the slot's pad has started (or the first slot not yet): the context in the core
    // leaves at its next instruction, as at the end of a quantum
    wire sl_stop = sl_on && !sl_go;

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
    function automatic logic [4:0] wp_match(input logic [32:0] e, input logic [6:0] size,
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
    logic [1:0]  hs;                 // 0 idle, 1 RAM access, 2 RAM data, 3 code line invalidation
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
    // (VERSION 12) nor while the save engine copies it
    // (VERSION 13) nor while it waits for a context it called
    wire         h_ctx_busy = st_b[hctx] == S_RUNNING || st_b[hctx] == S_CALLING ||
                              (loaded && cur == hctx) ||
                              (e_on && e_ctx == hctx);
    // the signature with the last commit folded in (the fold is one cycle late)
    wire [63:0] sig_f = cr_v ? sig_next(a.sig, cr_pc, cr_opc, 16'(cr_sp), cr_tv, cr_tos,
                                        cr_st, cr_ea, cr_size, cr_val) : a.sig;
    arch_t a_sv;                    // the active context as it is saved
    always_comb begin a_sv = a; a_sv.sig = sig_f; end

    // what the host sees of a context: live values while it is in the core
    arch_t ha;
    desc_t hd;
    assign ha = (loaded && cur == hctx) ? a_sv : abank[hctx];
    assign hd = bank(hctx);
    // the same, sanitized. A named signal: Vivado 2025.1 mis-synthesized a member select
    // on the function's result (`sanitize(hd).mem_bytes`): FILL never started on the
    // board while every simulation passed.
    desc_t hd_s;
    assign hd_s = sanitize(hd);
    // CMD_SAVE and CMD_LOAD (VERSION 12): the slots of each region the copy takes (the
    // stack to SP and the larger of the host call's arguments and results above it;
    // the call stack to CSP; all globals; the whole table and the gates), each at most its limit, and
    // whether the image then lies inside the window and out of the code area (below it,
    // or above it, as linear memory may: p2_mem)
    wire [31:0] ec_top = 32'(ha.sp) + 32'(ha.hc_nargs > 16'(ha.hc_nres) ? ha.hc_nargs : 16'(ha.hc_nres));
    wire [31:0] ec_n0  = ec_top < 32'(hd_s.stack_limit) ? ec_top : 32'(hd_s.stack_limit);
    wire [31:0] ec_n1  = 32'(ha.csp) < 32'(hd_s.cstack_limit) ? 32'(ha.csp) : 32'(hd_s.cstack_limit);
    wire [31:0] ec_n3  = hd_s.table_len + 32'(hd_s.n_gates);
    wire [35:0] ec_bytes = (36'(ec_n0) + 36'(ec_n1) + 36'(hd_s.n_globals) + 36'(ec_n3)) << 3;
    wire [35:0] ec_end   = 36'(img_b[hctx]) + ec_bytes;
    wire        ec_fits  = ec_end <= 36'(lo_top) ||
                           (36'(img_b[hctx]) >= 36'(code_off) + 36'(CODE_SZ) && ec_end <= 36'(win_top));
    wire        e_start  = h_new && h_we && h_isctx && h_ctx_ok && !u_sw &&
                           h_off == R_CMD && (h_wdata[7:0] == CMD_SAVE || h_wdata[7:0] == CMD_LOAD) &&
                           !h_ctx_busy && !e_on && st_b[hctx] != S_WAITING && ec_fits;

    function automatic logic is_arch_reg(input logic [7:0] o);
        return o == R_PC || o == R_FP || o == R_NLOC || o == R_SP || o == R_CSP ||
               o == R_RET_LO || o == R_RET_HI || o == R_FUEL_LO || o == R_FUEL_HI ||
               o == R_CYC_LO || o == R_CYC_HI || o == R_SIG_LO || o == R_SIG_HI ||
               o == R_TRAP || o == R_HC_KIND || o == R_HC_IDX || o == R_HC_NARGS ||
               o == R_HC_NRES;
    endfunction
    function automatic logic is_desc_reg(input logic [7:0] o);
        return o == R_CTRL || o == R_ENTRY || o == R_STOP_LO || o == R_STOP_HI ||
               o == R_CODE_LEN || o == R_STACK_LIM || o == R_CSTACK_LIM ||
               o == R_N_GLOBALS || o == R_TABLE_LEN || o == R_MEM_LO || o == R_CAP_LO ||
               o == R_CAP_HI || o == R_FILL_ADDR || o == R_FILL_LEN || o == R_CODE_BASE ||
               o == R_STACK_BASE || o == R_CSTACK_BASE || o == R_GLOBALS_BASE ||
               o == R_TABLE_BASE || o == R_MEM_BASE || o == R_DEBUG || o == R_GATES;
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
            // the manager answers a host call with a trap (e.g. a float conversion,
            // R1): TRAP, then STATE = TRAPPED
            R_TRAP:    begin y.trap_code = v[4:0]; y.trap_pc = x.pc; end
            // a context saved in a host call (D-072)
            R_HC_KIND:  y.hc_kind = v[1:0];
            R_HC_IDX:   y.hc_idx = v[5:0];
            R_HC_NARGS: y.hc_nargs = v[15:0];
            R_HC_NRES:  y.hc_nres = v[3:0];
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
            R_TABLE_BASE:   begin y.table_base = TABLE_AW'(v); y.table_len = '0; y.n_gates = '0; end
            R_TABLE_LEN:    y.table_len = 32'(lim(v, TABLE_AW, 32'(x.table_base)));
            R_GATES:        y.n_gates = v[5:0];         // (clamped as it is loaded: sanitize)
            R_MEM_BASE:     begin y.mem_base = {v[MEM_AW-1:2], 2'b00}; y.mem_bytes = '0; end
            R_MEM_LO:       y.mem_bytes = mem_lim(v, 32'(x.mem_base));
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
            R_STATE:        return {28'd0, st_b[c]};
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
            R_HC_KIND:      return {30'd0, x.hc_kind};
            R_HC_IDX:       return {26'd0, x.hc_idx};
            R_HC_NARGS:     return {16'd0, x.hc_nargs};
            R_HC_NRES:      return {28'd0, x.hc_nres};
            // a host call in one read (R2, D-078): SP (0xFFFF: read SP), the argument
            // count (15: read HC_NARGS), results, index, kind
            R_HC:           return {(32'(x.sp) < 32'hFFFF) ? 16'(x.sp) : 16'hFFFF,
                                    (x.hc_nargs < 16'd15) ? x.hc_nargs[3:0] : 4'hF,
                                    x.hc_nres, x.hc_idx, x.hc_kind};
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
            R_DOM:          return {28'd0, dom_b[c]};
            R_GROUP:        return {28'd0, grp_b[c]};
            R_FILL_LEFT:    return fx_len[c];
            R_IMG:          return 32'(img_b[c]);
            R_GATES:        return {26'd0, y.n_gates};
            R_LINK:         return {tag_b[c], 4'd0, 4'(cl_from[c]), 6'd0, cl_v[c], open_b[c]};
            // what a WAITING context waits on, or a notify stopped to the host
            // (HC_NOTIFY) notifies: an offset in the DDR window
            R_WAIT_PA:      return 32'(wt_pa[c]);
            R_WAIT_INFO:    return {19'd0, x.wkn, 7'd0, wt_tm[c]};
            default:        return 32'd0;
        endcase
    endfunction

    function automatic logic [31:0] glob_read(input logic [11:0] o);
        logic [63:0] states;
        states = '0;
        for (int c = 0; c < NCTX; c++) states[4*c +: 4] = st_b[c];
        case (o)
            G_ID:          return 32'h5750_5531;          // "WPU1"
            G_VERSION:     return 32'd16;  // the link, GROUP (D-114); 15: copy and fill (D-106); 14: FEATURES (D-107); 13: calls through gates (D-105); 12: save engine, PORT_DOM (D-093)
            G_PORT_DOM:    return {23'd0, pd_miss, 4'd0, port_dom};
            G_CALLS:       return calls;
            G_FEATURES:    return {24'd0, 4'(CORES - 1), 2'd0, LINK, FPU};
            G_XLINK:       return {30'd0, lk_on, lk_set};
            G_ENGINE:      return {e_cnt, 8'd0, 4'(e_ctx), 3'd0, e_on};
            // [2] (VERSION 12): a pad, its switch done (the save engine may take any
            // context's words)
            G_SLOTS:       return {20'd0, sl_idx, sl_dom, 1'd0, sl_on && !sl_go && sl_flushed,
                                   sl_on && sl_go, sl_on};
            G_SLOT_LEN:    return sl_len_r;
            G_SLOT_PAD:    return sl_pad_r;
            G_SCHED_N:     return 32'(sched_n);
            G_SCHED0:      return {sched[7], sched[6], sched[5], sched[4],
                                   sched[3], sched[2], sched[1], sched[0]};
            G_SCHED1:      return {sched[15], sched[14], sched[13], sched[12],
                                   sched[11], sched[10], sched[9], sched[8]};
            G_SLOT_AT_LO:  return sl_at[31:0];
            G_SLOT_AT_HI:  return sl_at[63:32];
            G_SLOT_LATE:   return sl_late;
            G_SW_MAX:      return sw_max;
            G_NKW:         return 32'(NKW);
            G_SWAIT:       return 32'(swait);
            G_NCTX:        return 32'(NCTX);
            G_BUILD:       return BUILD_ID;
            G_CODE_MAX:    return 32'(1) << CODE_AW;
            G_STACK_MAX:   return 32'(1) << STACK_AW;
            G_CSTACK_MAX:  return 32'(1) << CSTACK_AW;
            G_GLOBALS_MAX: return 32'(1) << GLOBALS_AW;
            G_TABLE_MAX:   return 32'(1) << TABLE_AW;
            G_MEM_MAX:     return 32'(lo_top);
            G_CODE_OFF:    return 32'(code_off);
            G_PORT_BASE:   return 32'(port_base);
            G_MEM_WIN:     return 32'(1) << MEM_AW;
            G_DDR_BASE:    return ddr_base;
            G_DDR_SIZE:    return 32'(ddr_size);
            G_MCACHE:      return {mc_err, 15'd0, mc_idle};
            G_ICACHE:      return {ic_err, 15'd0, ic_idle};
            G_IC_FILLS:    return ic_fills;
            G_IRQ_EN:      return 32'(irq_en);
            G_IRQ_PEND:    return 32'(irq_pend);
            G_CYC_LO:      return cycles[31:0];
            G_CYC_HI:      return cycles[63:32];
            G_QUANTUM:     return quantum;
            G_CUR:         return {loaded, 27'd0, 4'(cur)};
            G_STATES0:     return states[31:0];
            G_STATES1:     return states[63:32];
            G_FENCE:       return fence_cnt;
            G_SWITCHES:    return switches;
            G_FILL_BUSY:   return f_left;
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
                for (int i = 0; i < NKW; i++)
                    if (o == G_KW + 12'(4 * i)) return 32'(kw_pa[i]) | 32'(kw_v[i]);
                return 32'd0;
            end
        endcase
    endfunction

    // A context register write the host makes this cycle (it waits while a switch
    // uses the bank's write port to save the active context).
    wire h_ctx_wr  = h_new && h_we && h_isctx && h_ctx_ok && !u_sw && !h_ctx_busy;
    wire h_arch_wr = h_ctx_wr && is_arch_reg(h_off);
    wire h_desc_wr = h_ctx_wr && is_desc_reg(h_off);

    // ------------------------------------------------------------ wait and notify (D-076)
    // The host's CMD_WAKE: a WAITING context runs again (timeouts, the manager's wakeups)
    wire h_wake = h_new && h_we && h_isctx && h_ctx_ok && !u_sw &&
                  h_off == R_CMD && h_wdata[7:0] == CMD_WAKE &&
                  !h_ctx_busy && h_wdata[31:16] == gen_b[hctx] && st_b[hctx] == S_WAITING;
    // The host's CMD_PARK (VERSION 10, D-080): a WAITING context goes to HALTED, with
    // its wait (WAIT_PA, WAIT_INFO) as it was, if a notify on its address will reach
    // the host from then on: the address is in the filter, or the context's SWAIT bit
    // is set (the manager sets it for all of a program's contexts). A notify waits out
    // the cycle (n_hold), so the manager reads STATE after it: HALTED, parked; WAITING,
    // its address is not kept (it may have waited again elsewhere); else woken first.
    logic pk_kept;
    always_comb begin
        pk_kept = swait[hctx];
        for (int i = 0; i < NKW; i++) if (kw_v[i] && kw_pa[i] == wt_pa[hctx]) pk_kept = 1;
    end
    wire h_park = h_new && h_we && h_isctx && h_ctx_ok && !u_sw &&
                  h_off == R_CMD && h_wdata[7:0] == CMD_PARK && !h_ctx_busy &&
                  h_wdata[31:16] == gen_b[hctx] && st_b[hctx] == S_WAITING && pk_kept;
    // Grow by region (R_GROW, VERSION 10, D-080): a write of a size to context c's GROW
    // gives it to every context whose linear memory starts where c's does (the threads
    // of one program, wherever they are), the loaded one too, if it is larger than its
    // MEM; clamped as a MEM write is. It waits while the core may load a context (a
    // switch, or idle with one to run), so a context loaded with the old size is
    // never missed; it is taken in any state of c.
    wire h_grow_req = h_new && h_we && h_isctx && h_ctx_ok && h_off == R_GROW;
    wire h_grow_wait = u_sw || (us == U_IDLE && nxt_v);
    wire h_grow = h_grow_req && !h_grow_wait;
    wire [MEM_AW-1:0] g_base  = mb_base[hctx];
    wire [32:0]       g_bytes = mem_lim(h_wdata, 32'(g_base));
    // Notify (U_NTF): the untimed waiters on n_pa (n_m) and the timed ones (n_tm).
    // While the host writes one of n_m, notify waits a cycle (n_hold): the host and the
    // core never change one context's state in the same cycle, and the oldest waiter
    // is never passed over (nor the only one missed). (A woken waiter whose memory is
    // being filled is not loaded until the fill ends: can_run.)
    logic [NCTX-1:0] n_m, n_tm;
    logic [CW-1:0]   n_oi;                  // the oldest of n_m
    logic            n_hold;
    // of the two cores' waiters, the notifier's own come first or second (nr_seq)
    wire n_here = !LINK || nr_done || !nr_first;
    always_comb begin
        n_hold = 0;
        for (int c = 0; c < NCTX; c++) begin
            logic here;
            here = st_b[c] == S_WAITING && wt_pa[c] == n_pa;
            n_m[c]  = here && !wt_tm[c];
            n_tm[c] = here && wt_tm[c];
            if (n_m[c] && h_new && h_we && h_isctx && h_ctx_ok && hctx == CW'(c)) n_hold = 1;
        end
        n_oi = '0;
        for (int c = NCTX - 1; c >= 0; c--) begin
            logic older;
            older = 0;                      // another candidate started waiting before c
            for (int j = 0; j < NCTX; j++) if (j != c && n_m[j] && w_old[j][c]) older = 1;
            if (n_m[c] && !older) n_oi = CW'(c);
        end
    end
    wire n_wake = loaded && us == U_NTF && !stall && !n_hold && n_here && n_left != 0 && n_m != '0;
    // the notify's address is one the manager keeps waits on (the filter, VERSION 10)
    logic n_kw;
    always_comb begin
        n_kw = 0;
        for (int i = 0; i < NKW; i++) if (kw_v[i] && kw_pa[i] == n_pa) n_kw = 1;
    end

    // The other core's notify (VERSION 16): its waiters here, the oldest first, one a cycle,
    // apart from this core's own notify, which so takes as long as without it. The notifier
    // holds the link, so none of its program begins to wait meanwhile.
    logic [NCTX-1:0] rn_c;
    logic [CW-1:0]   rn_i;
    logic            rn_hold;
    always_comb begin
        rn_hold = u_sw;
        for (int c = 0; c < NCTX; c++) begin
            rn_c[c] = LINK && rn_m[c] && st_b[c] == S_WAITING && !wt_tm[c];
            if (rn_c[c] && h_new && h_we && h_isctx && h_ctx_ok && hctx == CW'(c)) rn_hold = 1;
        end
        rn_i = '0;
        for (int c = NCTX - 1; c >= 0; c--) begin
            logic older;
            older = 0;
            for (int j = 0; j < NCTX; j++) if (j != c && rn_c[j] && w_old[j][c]) older = 1;
            if (rn_c[c] && !older) rn_i = CW'(c);
        end
    end
    wire rn_wake = LINK && rn_on && !rn_hold && rn_left != 0 && rn_c != '0;

    // HALT of a RUNNING context out of the core (VERSION 11): it stops at once, where it
    // left the core (a context of another domain may not be loaded for a while). One
    // resumed from a host call that has not completed goes back to HOSTCALL (its
    // results are still on its stack: RESUME completes the call again); one INVOKEd
    // but not started halts at its entry, as before. Not in a cycle the core may load it.
    wire h_halt_now = h_new && h_we && h_isctx && h_ctx_ok && h_off == R_CMD &&
                      h_wdata[7:0] == CMD_HALT && st_b[hctx] == S_RUNNING &&
                      !(loaded && cur == hctx) && rs_b[hctx] != RS_INVOKE;
    wire h_halt_wait = (us == U_SWITCH || us == U_IDLE) && nxt_v && nxt == hctx;
    wire h_halt_go = h_halt_now && !h_halt_wait && !u_sw;

    // the bank write ports: one each
    logic          abank_we;
    logic [CW-1:0] abank_wa;
    arch_t         abank_wd;
    always_comb begin
        abank_we = 0; abank_wa = cur; abank_wd = a_sv;
        if (u_sw && loaded) begin
            abank_we = 1; abank_wa = cur; abank_wd = a_sv;
        end else if (h_arch_wr) begin
            abank_we = 1; abank_wa = hctx; abank_wd = arch_write(abank[hctx], h_off, h_wdata);
        end else if (h_halt_go) begin
            // DBG HALT: also for one that goes back to HOSTCALL (its results still to
            // push), which a host call proper stops with DBG 0: so the manager tells
            // the call it answered from a new one (VERSION 11)
            abank_we = 1; abank_wa = hctx; abank_wd = abank[hctx];
            abank_wd.dbg = {4'd0, DBG_HALT};
        end
    end
    always_ff @(posedge clk) if (abank_we) abank[abank_wa] <= abank_wd;
    // the linear-memory region: a host write to the context (MEM_BASE, MEM), as the
    // rest of the descriptor, or a grow of its region, which only raises the size
    desc_t h_dw;
    assign h_dw = desc_write(hd, h_off, h_wdata);
    always_ff @(posedge clk) if (h_desc_wr) dbank[hctx] <= h_dw;
    // DOM (VERSION 11): written as the descriptor is, while the context is neither
    // RUNNING nor in the core
    always_ff @(posedge clk)
        if (!rst_n) for (int c = 0; c < NCTX; c++) dom_b[c] <= '0;
        else if (h_ctx_wr && h_off == R_DOM) dom_b[hctx] <= h_wdata[3:0];
    // GROUP (VERSION 16): as DOM; without the link it stays 0
    always_ff @(posedge clk)
        if (!rst_n || !LINK) for (int c = 0; c < NCTX; c++) grp_b[c] <= '0;
        else if (h_ctx_wr && h_off == R_GROUP) grp_b[hctx] <= h_wdata[3:0];
    // IMG (VERSION 12): as DOM; 8-byte aligned
    always_ff @(posedge clk)
        if (!rst_n) for (int c = 0; c < NCTX; c++) img_b[c] <= '0;
        else if (h_ctx_wr && h_off == R_IMG) img_b[hctx] <= {h_wdata[MEM_AW-1:3], 3'b000};
    always_ff @(posedge clk) begin
        if (h_desc_wr) begin
            mb_base[hctx]  <= h_dw.mem_base;
            mb_bytes[hctx] <= h_dw.mem_bytes;
        end
        if (h_grow)
            for (int c = 0; c < NCTX; c++)
                if (mb_base[c] == g_base && g_bytes > mb_bytes[c]) mb_bytes[c] <= g_bytes;
        // (nothing else is reset: whatever the registers held, the base is of a word)
        if (!rst_n) for (int c = 0; c < NCTX; c++) mb_base[c][1:0] <= 2'b00;
    end

`ifndef SYNTHESIS
`ifndef FORMAL
    initial for (int c = 0; c < NCTX; c++) begin
        abank[c] = '0; dbank[c] = '0; mb_base[c] = '0; mb_bytes[c] = '0;
    end
`endif
`endif

    // ------------------------------------------------------------ execute stage (U_X)
    // What an instruction does in U_X, computed once and used both by the RAM requests
    // and by the FSM. A "simple" instruction completes here: it pops, writes at most one
    // stack slot or global, sets tos, retires, and fetches the next instruction.
    wire [31:0] seq_pc = a.pc + ((w0[1:0] == LEN_128) ? 32'd16 : 32'd8);
    logic [1:0]    x_pops;          // values the instruction pops (checked: underflow)
    logic          x_simple, x_sw, x_gw;
    logic          x_push;          // pushes one value after its pops
    logic          x_grow;          // ... and so grows the stack (overflow check)
    logic [SW-1:0] x_sp, x_woff;
    logic [63:0]   x_wdata, x_tos;
    logic [31:0]   x_npc;
    always_comb begin
        logic taken;
        x_pops = 0; x_simple = 0; x_sw = 0; x_gw = 0; x_push = 0; x_grow = 0;
        x_woff = a.sp; x_wdata = '0; x_tos = tos; x_npc = seq_pc;
        taken = (tos[31:0] != 0) ^ (opc == OPC_BR_UNLESS);
        case (icls)
            CLS_FLT, CLS_FCV: x_pops = !FPU ? 2'd0 : fp_unary ? 2'd1 : 2'd2;   // slow path: U_FPU
            CLS_ALU, CLS_CMP, CLS_CONV: begin
                x_pops = alu_unary ? 2'd1 : 2'd2;
                if (!is_mul && !is_div) begin
                    x_simple = 1; x_sw = 1; x_push = 1; x_woff = a.sp - SW'(x_pops);
                    x_wdata = alu_y; x_tos = alu_y;
                end
            end
            CLS_VAR: begin
                x_simple = 1;
                case (opc)
                    OPC_LOCAL_GET:  begin x_grow = 1; x_sw = 1; x_wdata = nos; x_tos = nos; end
                    OPC_LOCAL_SET:  begin x_pops = 1; x_sw = 1; x_woff = a.fp + SW'(ib);
                                          x_wdata = tos; x_tos = nos; end
                    OPC_LOCAL_TEE:  begin x_pops = 1; x_sw = 1; x_woff = a.fp + SW'(ib);
                                          x_wdata = tos; x_push = 1; end   // pop + push
                    OPC_GLOBAL_GET: begin x_grow = 1; x_sw = 1; x_wdata = gl_rdata; x_tos = gl_rdata; end
                    OPC_GLOBAL_SET: begin x_pops = 1; x_gw = 1; x_tos = nos; end
                    OPC_I32_CONST:  begin x_grow = 1; x_sw = 1; x_wdata = {32'd0, ib}; x_tos = {32'd0, ib}; end
                    default:        begin x_grow = 1; x_sw = 1; x_wdata = imm; x_tos = imm; end   // I64_CONST
                endcase
            end
            CLS_LOAD:  x_pops = 1;
            CLS_STORE: x_pops = 2;
            // atomics: slow path through U_AA; fence only waits for the link
            CLS_ATOM:
                case (iop[5:3])
                    AK_LOAD:              x_pops = 1;
                    AK_STORE, AK_NOTIFY:  x_pops = 2;
                    AK_CMPXCHG, AK_WAIT:  x_pops = 2'd3;
                    AK_FENCE:             x_simple = !lk_ctx;
                    default: ;
                endcase
            CLS_RMW:   x_pops = 2;
            CLS_BLK:   x_pops = 2'd3;
            default: begin   // CLS_CTRL
                case (opc)
                    OPC_NOP:  x_simple = 1;
                    OPC_DROP: begin x_pops = 1; x_simple = 1; x_tos = nos; end
                    OPC_BR:   if (ia == 0) begin x_simple = 1; x_npc = ib; end
                    OPC_BR_IF, OPC_BR_UNLESS: begin
                        x_pops = 1;
                        if (!taken || ia == 0) begin
                            x_simple = 1; x_tos = nos;
                            if (taken) x_npc = ib;
                        end
                    end
                    OPC_BR_TABLE, OPC_CALL_INDIRECT, OPC_RETURN_CALL_INDIRECT,
                    OPC_MEMORY_GROW: x_pops = 1;
                    OPC_SELECT: x_pops = 2'd3;
                    OPC_MEMORY_SIZE: begin
                        x_simple = 1; x_grow = 1; x_sw = 1;
                        x_wdata = {47'd0, d.mem_bytes[32:16]}; x_tos = x_wdata;
                    end
                    default: ;
                endcase
            end
        endcase
        if (x_grow) x_push = 1;
        x_sp = a.sp - SW'(x_pops) + (x_push ? SW'(1) : SW'(0));
    end
    wire x_uf  = x_pops != 0 && need_fail(a.sp, frame_base, 34'(x_pops));
    wire x_ovf = x_grow && a.sp >= d.stack_limit;
    // the next instruction can be fetched now: aligned and inside the code region
    wire x_pf  = x_simple && x_npc[1:0] == 0 && {1'b0, x_npc} + 33'd4 <= {1'b0, d.code_len};
    wire x_go  = us == U_X && !x_uf && x_simple && !x_ovf;     // completes in U_X
    // loads and stores within one 32-bit word go to memory straight from U_X
    wire [32:0] xm_e   = {1'b0, (icls == CLS_LOAD) ? tos[31:0] : nos[31:0]} + {1'b0, ib};
    wire [3:0]  xm_sz  = 4'd1 << iop[1:0];
    wire        xm_in  = {1'b0, xm_e} + 34'(xm_sz) <= {1'b0, d.mem_bytes};
    wire        xm_one = 4'(xm_e[1:0]) + xm_sz <= 4'd4;
    wire        x_mem1 = us == U_X && (icls == CLS_LOAD || icls == CLS_STORE) && !x_uf &&
                         xm_in && xm_one;
    // atomics (R2, D-075): the address is the top (load), the second operand (store,
    // read-modify-write, notify) or the third (cmpxchg, wait: read in U_X from
    // stack[sp - 3], arriving in U_AA)
    wire        is_atom = icls == CLS_ATOM || icls == CLS_RMW;
    wire [2:0]  akind   = iop[5:3];
    wire        a_ld    = icls == CLS_ATOM && akind == AK_LOAD;
    wire        a_three = icls == CLS_ATOM && (akind == AK_CMPXCHG || akind == AK_WAIT);
    wire        a_cont  = is_atom && !a_ld;     // continues after its read (U_MR)
    // calls: fetch the target's ENTER early (X for CALL, CIW for CALL_INDIRECT)
    function automatic logic call_ok(input logic [31:0] t);
        return t[1:0] == 0 && {1'b0, t} + 33'd8 <= {1'b0, d.code_len};
    endfunction
    wire x_cf = us == U_X && icls == CLS_CTRL && opc == OPC_CALL && call_ok(ib);
    // CF1 passes every check: push the frame now
    wire cf1_ok = code_rdata[11:0] == {OPC_ENTER, LEN_64} && (c_tail || a.csp < d.cstack_limit) &&
                  !need_fail(a.sp, frame_base, 34'(code_rdata[31:16])) &&
                  {1'b0, 33'(a.sp)} + {2'b0, code_rdata[63:32]} <= 34'(d.stack_limit);
    // the body after ENTER can be fetched with the last step of the call
    wire body_ok = {1'b0, c_target} + 33'd12 <= {1'b0, d.code_len};
    // returns with at most one result to a caller frame: X writes the result (tos) to
    // fp and reads the call-stack entry; RET1 pops the frame and fetches the return pc
    wire x_rf = us == U_X && icls == CLS_CTRL && opc == OPC_RETURN && ik <= 4'd1 &&
                !need_fail(a.sp, frame_base, 34'(ik)) &&
                a.csp != 0 && a.csp - 1'b1 < d.cstack_limit &&
                (ik == 0 || (a.fp < d.stack_limit && a.sp <= d.stack_limit));
    wire [31:0] r_ret = cs_rdata[31:0];
    wire        r_pf  = r_ret != HOST_RET && r_ret[1:0] == 0 &&
                        {1'b0, r_ret} + 33'd4 <= {1'b0, d.code_len};

    // ---- the pipeline: while U_X executes instruction i, it decodes i+1 (in code_rdata,
    // fetched by the previous cycle) and fetches i+2. Only when i completes in U_X,
    // continues in sequence, and i+1 passes every check U_D would make; otherwise i+1
    // goes through U_D (from dl_w) as before.
    // LW and SW (one-word load/store) do the same with i+1 kept in dl_w
    wire        n_lws = us == U_LW || us == U_SW;
    wire [63:0] n_src = n_lws ? dl_w : code_rdata;
    wire        n_v   = n_lws ? dl_ok : nf_v;
    // sp after i: X computes it; LW pushes on a.sp, SW popped in X already
    wire [SW-1:0] n_sp = us == U_LW ? a.sp + 1'b1 : us == U_SW ? a.sp : x_sp;
    wire [31:0] n_w  = n_src[31:0];
    wire [31:0] n_b  = n_src[63:32];
    wire [9:0]  n_op = n_w[11:2];
    wire        x_seq = x_npc == seq_pc;
    wire [32:0] n2_off = {1'b0, seq_pc} + 33'd8;                 // i+2, if i+1 is 64-bit
    wire        n2_ok  = n2_off[1:0] == 0 && n2_off + 33'd8 <= {1'b0, d.code_len};
    function automatic logic bp_at(input logic [31:0] pc);
        logic h;
        h = 0;
        for (int i = 0; i < NBP; i++) if (bp_en[i] && bp_ctx[i] == 4'(cur) && bp_pc[i] == pc) h = 1;
        return h;
    endfunction
    logic n_ok;
    always_comb begin
        n_ok = n_v && n_w[1:0] == LEN_64 && op_valid(n_op) && !op_is128(n_op) &&
               {1'b0, seq_pc} + 33'd8 <= {1'b0, d.code_len} &&
               !(d.debug_en && bp_at(seq_pc)) && !(fuel_en && a.fuel == 64'd1);
        case (n_op)
            OPC_LOCAL_GET, OPC_LOCAL_SET, OPC_LOCAL_TEE:
                if ({1'b0, n_b} >= 33'(a.nloc)) n_ok = 0;
            OPC_GLOBAL_GET: if (n_b >= d.n_globals || x_gw) n_ok = 0;   // one globals port
            OPC_GLOBAL_SET: if (n_b >= d.n_globals) n_ok = 0;
            OPC_UNREACHABLE, OPC_ENTER, OPC_BRK, OPC_HOSTCALL: n_ok = 0;
            default: ;
        endcase
    end
    wire x_pipe = x_go && x_seq && n_ok;
    // U_D fetches the instruction after its own (64-bit forms), for U_X
    wire [63:0] d_wb = dl_v ? dl_w : code_rdata;
    wire [32:0] d_n_off = {1'b0, a.pc} + 33'd8;
    wire        d_n_ok  = d_wb[1:0] == LEN_64 && d_n_off[1:0] == 0 &&
                          d_n_off + 33'd8 <= {1'b0, d.code_len};
    wire x_lat  = x_seq && nf_v;            // i+1 is in code_rdata: keep it (fetch i+2)
    // the stack read for i+1: its local, or stack[sp' - 2] after i
    wire          n_lg   = n_op == OPC_LOCAL_GET;
    wire [SW-1:0] n_roff = n_lg ? a.fp + SW'(n_b) : n_sp - SW'(2);
    wire          n_rd   = n_lg || (n_sp >= SW'(2) && n_sp - SW'(2) < d.stack_limit);
    wire          lws_pipe = n_lws && n_ok;
    // stack pointer after a failed pop: the model pops one value at a time
    wire [SW-1:0] uf_sp = ({{(34-SW){1'b0}}, a.sp} > frame_base) ? SW'(frame_base) : a.sp;

    // slow paths that end by pushing one value and retiring (the push may overflow)
    logic        pv_go;
    logic [63:0] pv;
    always_comb begin
        logic [95:0] lw;
        logic [63:0] v, r, mask;
        pv_go = 0; pv = '0;
        lw = mbuf; lw[{mw_n - 2'd1, 5'b00000} +: 32] = mm_rdata;          // last word arrives now
        v = 64'(lw >> {ea[1:0], 3'b000});
        v = (msize == 8) ? v : (v & ((64'd1 << {msize, 3'b000}) - 1));
        r = iop[2] ? sx(v, 8 * int'(msize)) : v;
        mask = dv_w64 ? 64'hFFFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF;
        case (us)
            // atomic reads zero-extend (v is the value read, of its own size)
            U_MR:  begin pv_go = mi == mw_n; pv = is_atom ? v : iop[3] ? r : (r & 64'hFFFF_FFFF); end
            U_APUSH: begin pv_go = 1; pv = a_res; end
            U_LW:  begin pv_go = 1; pv = iop[3] ? r : (r & 64'hFFFF_FFFF); end
            U_MUL: begin pv_go = mul_cnt == 0; pv = iop[5] ? mul_s2 : {32'd0, mul_s2[31:0]}; end
            U_DIV: begin
                pv_go = dv_cnt == 0;
                pv = (dv_rem ? (dv_negr ? ~dv_r + 1 : dv_r) : (dv_negq ? ~dv_q + 1 : dv_q)) & mask;
            end
            U_SEL: begin pv_go = 1; pv = (p0[31:0] != 0) ? stk_rdata : p1; end
            U_FPU: begin pv_go = fp_fin && fp_trap == 0; pv = fp_y; end
            default: ;
        endcase
    end

    // ------------------------------------------------------------ RAM port requests
    // core side: what the current micro-state accesses (offsets in the context's region)
    task automatic fetch(input logic [32:0] off);
        cf_req = 1; cf_off = off;
        cf_two = off + 33'd8 <= {1'b0, d.code_len};
    endtask
    always_comb begin
        logic [9:0]  dop;
        logic [31:0] db;
        cf_req = 0; cf_two = 0; cf_off = '0;
        sa_req = 0; sa_we = 0; sa_off = '0; sa_wdata = '0;
        ka_req = 0; ka_we = 0; ka_off = '0; ka_wdata = '0;
        ga_req = 0; ga_we = 0; ga_off = '0; ga_wdata = '0;
        ta_req = 0; ta_off = '0;
        ma_req = 0; ma_we = '0; ma_off = '0; ma_wdata = '0;
        sr_req = 0; sr_off = '0;
        dop = dl_v ? dl_w[11:2] : code_rdata[11:2];
        db  = dl_v ? dl_w[63:32] : code_rdata[63:32];
        if (loaded) begin
            case (us)
                U_F: if (a.pc[1:0] == 0 && {1'b0, a.pc} + 33'd4 <= {1'b0, d.code_len} &&
                         !(bp_hit && d.debug_en && !skip_bp))
                    fetch({1'b0, a.pc});
                // operands for U_X: the local of LOCAL_GET, else stack[sp - 2]; a global
                U_D: begin
                    if (dop == OPC_LOCAL_GET) begin
                        if ({1'b0, db} < 33'(a.nloc)) begin sa_req = 1; sa_off = a.fp + SW'(db); end
                    end else if (a.sp >= SW'(2) && a.sp - SW'(2) < d.stack_limit) begin
                        sa_req = 1; sa_off = a.sp - SW'(2);
                    end
                    if (dop == OPC_GLOBAL_GET && db < d.n_globals) begin ga_req = 1; ga_off = db; end
                    // the next instruction in sequence, for U_X
                    if (d_n_ok) fetch(d_n_off);
                end
                U_F2: fetch({1'b0, a.pc} + 33'd8);
                U_X: begin
                    if (x_go) begin
                        if (x_sw) begin sa_req = 1; sa_we = 1; sa_off = x_woff; sa_wdata = x_wdata; end
                        if (x_gw) begin ga_req = 1; ga_we = 1; ga_off = ib; ga_wdata = tos; end
                    end
                    if (x_lat) begin
                        if (n2_ok) fetch(n2_off);
                    end else if (x_pf) fetch({1'b0, x_npc});
                    if (x_pipe) begin
                        if (n_rd) begin sr_req = 1; sr_off = n_roff; end
                        if (n_op == OPC_GLOBAL_GET) begin ga_req = 1; ga_off = n_b; end
                    end
                    // one-word load or store; a store also reloads tos = stack[sp - 3]
                    if (x_mem1) begin
                        ma_req = 1; ma_off = {xm_e[32:2], 2'b00};
                        if (icls == CLS_STORE) begin
                            ma_we    = 4'((16'd1 << xm_sz) - 16'd1) << xm_e[1:0];
                            ma_wdata = tos[31:0] << {xm_e[1:0], 3'b000};
                            if (a.sp >= SW'(3) && a.sp - SW'(3) < d.stack_limit) begin
                                sr_req = 1; sr_off = a.sp - SW'(3);
                            end
                        end
                    end
                    // SELECT: the third operand
                    if (!x_uf && icls == CLS_CTRL && opc == OPC_SELECT) begin
                        sa_req = 1; sa_off = a.sp - SW'(3);
                    end
                    // cmpxchg, wait: the address is the third operand (copy, fill: the
                    // destination)
                    if (!x_uf && (a_three || icls == CLS_BLK) && a.sp >= SW'(3) && a.sp - SW'(3) < d.stack_limit) begin
                        sa_req = 1; sa_off = a.sp - SW'(3);
                    end
                    if (x_cf) fetch({1'b0, ib});
                    if (x_rf) begin
                        ka_req = 1; ka_off = a.csp - 1'b1;
                        if (ik == 1) begin sa_req = 1; sa_we = 1; sa_off = a.fp; sa_wdata = tos; end
                    end
                end
                U_CIW: if (call_ok(tb_rdata[31:0])) fetch({1'b0, tb_rdata[31:0]});
                U_CF1: if (cf1_ok) begin
                    if (!c_tail) begin
                        ka_req = 1; ka_we = 1; ka_off = a.csp;
                        ka_wdata = {16'(a.nloc), 16'(a.fp), c_ret};
                    end
                    if (code_rdata[63:32] == 0 && body_ok) fetch({1'b0, c_target} + 33'd8);
                end
                U_RET1: begin
                    if (r_pf) fetch({1'b0, r_ret});
                    // no result: reload tos = stack[fp - 1] (the caller's top)
                    if (ik == 0 && a.fp != 0 && a.fp - 1'b1 < d.stack_limit) begin
                        sa_req = 1; sa_off = a.fp - 1'b1;
                    end
                end
                U_LW, U_SW: begin
                    if (us == U_LW && a.sp < d.stack_limit) begin
                        sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = pv;
                    end
                    if (lws_pipe) begin
                        if (n_rd) begin sr_req = 1; sr_off = n_roff; end
                        if (n_op == OPC_GLOBAL_GET) begin ga_req = 1; ga_off = n_b; end
                        if (n2_ok) fetch(n2_off);
                    end
                end
                U_MR, U_MUL, U_DIV, U_SEL, U_FPU, U_APUSH: begin
                    if (us == U_MR && mi < mw_n) begin ma_req = 1; ma_off = ea_w; end
                    // (an atomic that continues after its read pushes later, in U_APUSH)
                    if (pv_go && a.sp < d.stack_limit && !(us == U_MR && a_cont)) begin
                        sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = pv;
                    end
                end
                U_MW: if (mi < mw_n) begin
                    ma_req = 1; ma_off = ea_w;
                    ma_we = ms_be[{mi, 2'b00} +: 4]; ma_wdata = ms_d[{mi, 5'b00000} +: 32];
                end
                // reload tos = stack[sp - 1]
                U_TR: if (a.sp != 0 && a.sp - 1'b1 < d.stack_limit) begin
                    sa_req = 1; sa_off = a.sp - 1'b1;
                end
                U_BT1: fetch(bt_ent[32:0]);
                U_MVR: begin sa_req = 1; sa_off = mv_src + SW'(mv_i); end
                U_MVW: begin sa_req = 1; sa_we = 1; sa_off = mv_dst + SW'(mv_i);
                             sa_wdata = stk_rdata; end
                U_RETPOP: if (a.csp != 0) begin ka_req = 1; ka_off = a.csp - 1'b1; end
                U_CI: begin ta_req = 1; ta_off = p0[31:0]; end
                // a call through a gate: the gate; the arguments, one a cycle; then onto
                // the callee's stack (it is the active context then)
                U_G0, U_G1, U_G2, U_GA: begin
                    if (us == U_G0 && a.hc_idx < d.n_gates) begin
                        ta_req = 1; ta_off = d.table_len + 32'(a.hc_idx);
                    end
                    if (g_take) begin sa_req = 1; sa_off = a.sp + SW'(g_i); end
                end
                U_GW: if (a.sp < d.stack_limit) begin
                    sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = g_out;
                end
                U_BR: if (bk_i < bk_sw && (!bk_lent || bk_live)) begin
                    ma_req = 1; ma_off = {bk_a[32:2], 2'b00};
                end
                U_BW: begin
                    ma_req = 1; ma_off = {bk_a[32:2], 2'b00};
                    ma_we = (bk_i == 0 ? 4'hF << ea[1:0] : 4'hF) &
                            (bk_i + 5'd1 == bk_dw ? 4'hF >> (2'd3 - bk_end) : 4'hF);
                    ma_wdata = bk_fill ? {4{p1[7:0]}} : g_out[31:0];
                end
                U_CF0: if (c_target[1:0] == 0 && {1'b0, c_target} + 33'd8 <= {1'b0, d.code_len})
                    fetch({1'b0, c_target});
                U_CZ: begin
                    sa_req = 1; sa_we = 1; sa_off = a.sp; sa_wdata = '0;
                    if (zcnt == 1 && body_ok) fetch({1'b0, c_target} + 33'd8);
                end
                default: ;
            endcase
            // the operands of a copy's or fill's rest, while its piece moves
            if (bk_sreq) begin
                sa_req = 1; sa_we = 1; sa_off = a.sp + SW'(bk_w);
                sa_wdata = {32'd0, bk_w == 2'd0 ? bk_nd : bk_w == 2'd1 ? bk_ns : bk_nn};
            end
        end
    end

    // host side: the pending host RAM access, or the fill engine on linear memory. The
    // fill writes while it may (f_ok: slots off, or its domain's run window), and lets
    // a host access to DDR go first between its words; a word started is finished.
    // the fill the engine may take a word of now: the lowest context with one pending,
    // of the slot's domain in its run window (slots off: of any)
    logic          f_ok;
    logic [CW-1:0] f_pick;
    always_comb begin
        f_ok = 0; f_pick = '0;
        for (int c = NCTX - 1; c >= 0; c--)
            if (fx_len[c] != 0 && (!sl_on || (sl_go && fx_dom[c] == sl_dom))) begin
                f_ok = 1; f_pick = CW'(c);
            end
    end
    wire h_mm  = hs == 2'd1 && (hq_region == 4'h8 || hq_region == 4'h1);
    // the switch (VERSION 11): from the pad until both caches are idle no host DDR
    // access starts (one in flight ends), so the switch's length depends on no one's
    // traffic: the context's last instruction, one host access, the walks
    wire sl_sw = sl_on && !sl_go && !sl_flushed;
    // the pad's last SL_TAIL cycles: no host or engine word starts in DDR, so what the
    // pad's work left has ended when the next slot is due (a word may miss and write a
    // line back). Only when the slot has a window longer than that: with a SLOT_LEN too
    // small for its pad a host access could otherwise wait for ever.
    wire sl_tail = sl_on && !sl_go && !sl_due && sl_tq;
    wire h_mm_go = hm_on || (!sl_sw && !sl_tail);
    // PORT_DOM (VERSION 12): a host access to linear memory not yet in the cache is
    // dropped outside the domain's run window (one in the cache ends)
    wire pd_drop = hq_region == 4'h8 && port_dom != 0 && sl_on && !hm_on &&
                   !(sl_go && sl_dom == port_dom);
    // the save engine (VERSION 12) may take a word now: slots off, the pad once the
    // switch is done (not its tail, nor once the next slot is due), or its context's
    // domain's run window
    wire e_go = !sl_on || (!sl_go && sl_flushed && !sl_tail && !sl_due) ||
                (sl_go && sl_dom == dom_b[e_ctx]);
    wire e_mreq = e_on && (e_st == E_W0 || e_st == E_W1 || e_st == E_R0 || e_st == E_R1);
    // port b of the memory cache: the host's access first, between the others' words;
    // then the engine's (bounded), then the fill's
    wire e_use = e_mhold || (e_mreq && e_go && !h_mm && !f_hold);
    wire f_use = f_hold || (f_ok && !h_mm && !e_mhold && !(e_mreq && e_go));
    wire h_mm_ok = !f_use && !e_use && h_mm_go && !pd_drop;
    // port b of a pool: the engine's slot when neither the host nor the core's stack
    // write has it
    wire e_pa = e_on && e_go && e_st == E_P;
    wire e_pgrant = e_pa && !(hs == 2'd1 && hq_region == 4'(3'd2 + 3'(e_pool))) &&
                    !(e_pool == 2'd0 && stk_w_en);
    wire [CW-1:0] f_cur = f_hold ? f_sel : f_pick;   // the fill whose word it is
    always_comb begin
        b_wdata32 = hq_wdata;
        mm_b_wdata = hq_wdata;
        stk_b_en = 0;  stk_b_we = '0;  stk_b_addr = hq_addr[STACK_AW+2:3];
        cs_b_en = 0;   cs_b_we = '0;   cs_b_addr = hq_addr[CSTACK_AW+2:3];
        gl_b_en = 0;   gl_b_we = '0;   gl_b_addr = hq_addr[GLOBALS_AW+2:3];
        tb_b_en = 0;   tb_b_we = '0;   tb_b_addr = hq_addr[TABLE_AW+2:3];
        mm_b_en = 0;   mm_b_we = '0;
        mm_b_addr = port_base[MEM_AW-1:2] + (MEM_AW-2)'(hq_addr[26:2]);
        // code region: the code area at the top of the window
        if (hq_region == 4'h1) mm_b_addr = (MEM_AW-2)'(code_off >> 2) + (MEM_AW-2)'(hq_addr[CODE_AW-1:2]);
        ic_inv_req = hs == 2'd3;
        // the pools have ports of their own: a host access to them never waits for the
        // fill (VERSION 11); one to DDR takes the cache's port b between its words
        // (the host may write one pool in the cycle the engine has another: the engine's
        // slot goes only to the pool it was granted)
        for (int p = 0; p < 4; p++)
            p_b_wdata[p] = (e_pgrant && e_pool == 2'(p)) ? e_buf : {2{b_wdata32}};
        if (f_use) begin
            mm_b_en = 1; mm_b_we = 4'hF; mm_b_addr = fx_addr[f_cur][MEM_AW-1:2]; mm_b_wdata = '0;
        end
        if (e_use) begin
            mm_b_en = 1; mm_b_addr = e_addr[MEM_AW-1:2];
            mm_b_we = (e_st == E_W0 || e_st == E_W1) ? 4'hF : 4'h0;
            mm_b_wdata = e_st == E_W1 ? e_buf[63:32] : e_buf[31:0];
        end
        if (e_pgrant) begin
            case (e_pool)
                2'd0: begin stk_b_en = 1; stk_b_we = {8{e_ld}}; stk_b_addr = e_sb + STACK_AW'(e_i); end
                2'd1: begin cs_b_en = 1;  cs_b_we = {8{e_ld}};  cs_b_addr = e_cb + CSTACK_AW'(e_i); end
                2'd2: begin gl_b_en = 1;  gl_b_we = {8{e_ld}};  gl_b_addr = e_gb + GLOBALS_AW'(e_i); end
                default: begin tb_b_en = 1; tb_b_we = {8{e_ld}}; tb_b_addr = e_tb + TABLE_AW'(e_i); end
            endcase
        end
        if (hs == 2'd1) begin
            case (hq_region)
                4'h1: if (!f_use && !e_use && h_mm_go) begin mm_b_en = 1;  mm_b_we = {4{hq_we}}; end
                4'h2: if (!stk_w_en && !(e_pgrant && e_pool == 2'd0)) begin
                    stk_b_en = 1; stk_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00;
                end
                4'h3: begin cs_b_en = 1;  cs_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h4: begin gl_b_en = 1;  gl_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                4'h5: begin tb_b_en = 1;  tb_b_we = hq_we ? (hq_addr[2] ? 8'hF0 : 8'h0F) : 8'h00; end
                // linear memory: the host's byte enables, so a manager writing a few
                // bytes never rewrites the others (another thread may store them, R2)
                4'h8: if (h_mm_ok) begin mm_b_en = 1;  mm_b_we = hq_we ? hq_be : 4'h0; end
                default: ;
            endcase
        end
    end

    // ------------------------------------------------------------ main sequential logic
    // stop the active context; it leaves the core in U_SWITCH
    task automatic stop(input logic [3:0] s, input logic [7:0] why);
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
                              input logic invoke, input logic fetched);
        c_target <= target;
        c_ret    <= ret;
        c_invoke <= invoke;
        c_tail   <= 0;
        us       <= fetched ? U_CF1 : U_CF0;      // CF0 fetches, or traps
    endtask

    // RETURN_CALL(_INDIRECT): move the K arguments to the frame base (the RETURN move),
    // then enter the target in this frame (U_MVDONE -> U_CF0 with c_tail)
    task automatic tail_move(input logic [31:0] target);
        if (need_fail(a.sp, frame_base, 34'(ik))) begin
            trap(TRAP_STACK_UNDERFLOW);
        end else begin
            c_target <= target;
            mv_src   <= a.sp - SW'(ik);
            mv_dst   <= a.fp;
            mv_n     <= ik;
            mv_i     <= 0;
            mv_ret   <= 1;
            mv_tail  <= 1;
            us       <= (ik == 0) ? U_MVDONE : U_MVR;
        end
    endtask

    // start a taken branch with keep/drop (sp: the stack pointer after the pops)
    task automatic branch(input logic [3:0] k, input logic [15:0] dr, input logic [31:0] t,
                          input logic [SW-1:0] spv);
        if (dr == 0) begin
            next_pc <= t;
            tr_ret  <= 1;
            us      <= U_TR;
        end else if (need_fail(spv, frame_base, 34'(k) + 34'(dr))) begin
            trap(TRAP_STACK_UNDERFLOW);
        end else begin
            mv_src    <= spv - SW'(k);
            mv_dst    <= spv - SW'(k) - SW'(dr);
            mv_n      <= k;
            mv_i      <= 0;
            mv_ret    <= 0;
            mv_tail   <= 0;
            mv_drop   <= dr;
            mv_target <= t;
            us        <= (k == 0) ? U_MVDONE : U_MVR;
        end
    endtask

    // Retire the current instruction: count it, record its commit (the signature is
    // folded in the next cycle), then stop or continue. How to continue (U_X only):
    // RT_F fetch in U_F; RT_D the next instruction is being fetched: U_D; RT_X it was
    // decoded in this cycle: U_X; RT_DL it is in dl_w: U_D.
    localparam logic [1:0] RT_F = 2'd0, RT_D = 2'd1, RT_X = 2'd2, RT_DL = 2'd3;
    task automatic retire(input logic [31:0] npc, input logic [SW-1:0] spn, input logic tv,
                          input logic [63:0] tn, input logic [1:0] pf);
        a.retired <= a.retired + 1;
        if (fuel_en) a.fuel <= a.fuel - 1;
        a.pc      <= npc;
        cr_v      <= 1;
        cr_ctx    <= cur;
        cr_ret    <= a.retired + 1;
        cr_pc     <= a.pc;
        cr_opc    <= opc;
        cr_sp     <= spn;
        cr_tv     <= tv;
        cr_tos    <= tn;
        cr_st     <= st_valid;
        cr_ea     <= ea;
        cr_size   <= msize;
        cr_val    <= (msize == 8) ? mval : (mval & ((64'd1 << {msize, 3'b000}) - 1));
        st_valid  <= 0;
        wp_pend   <= 0;
        r_done    <= 0;
        wt_go     <= 0;
        a_yld     <= 0;
        from_pf   <= 0;
        if (r_done && cl_v[cur]) begin
            us <= U_GR;                         // entered through a gate: to its caller
        end else if (r_done) begin
            st_b[cur] <= S_DONE;
            us <= U_SWITCH;
        end else if (wt_go) begin
            // a wait that blocks (D-076): it retired with 0; it waits, the youngest
            // waiter, and leaves the core. Debug stops wait for the next instruction.
            st_b[cur]  <= S_WAITING;
            wt_pa[cur] <= n_pa;
            wt_tm[cur] <= wt_tmn;
            for (int j = 0; j < NCTX; j++) begin
                w_old[cur][j] <= 1'b0;
                if (CW'(j) != cur) w_old[j][cur] <= 1'b1;
            end
            us <= U_SWITCH;
        end else if (wp_pend && d.debug_en) begin
            stop(S_HALTED, {wp_idx, DBG_WP});
        end else if (halt_b[cur]) begin
            stop(S_HALTED, {4'd0, DBG_HALT});
            halt_b[cur] <= 0;
        end else if (step_on) begin
            stop(S_HALTED, {4'd0, DBG_STEP});
        end else if (stop_on && a.retired + 1 == d.stop_at) begin
            stop(S_HALTED, {4'd0, DBG_STOP});
        end else if (sl_stop) begin
            // the slot's pad (VERSION 11): out of the core, still RUNNING
            rs_b[cur] <= RS_F0;
            us <= U_SWITCH;
        end else if (quantum != 0 && (q_cnt + 1 >= quantum || a_yld) && others_running) begin
            // preempted by the scheduler: the quantum is used up, or (D-081) an atomic
            // read-modify-write or compare-exchange left memory unchanged: the thread
            // waits for another, which cannot run while it keeps the core
            rs_b[cur] <= RS_F0;
            us <= U_SWITCH;
        end else begin
            q_cnt <= q_cnt + 1;
            case (pf)
                RT_D:    begin from_pf <= 1; us <= U_D; end
                RT_X:    us <= U_X;
                RT_DL:   begin from_pf <= 1; dl_v <= 1; us <= U_D; end
                default: us <= U_F;
            endcase
        end
    endtask

    // the call's frame is set up (sp: after the locals): continue in the body
    task automatic end_call(input logic [SW-1:0] spn);
        if (c_invoke) begin
            // INVOKE: the frame is set up, nothing has retired. With step (or a stop
            // at the current count) halt at the entry.
            a.pc <= c_target + 32'd8;
            if (step_on || (stop_on && a.retired == d.stop_at))
                stop(S_HALTED, {4'd0, DBG_ENTRY});
            else
                us <= U_F;
        end else
            // the new frame has no operands yet: no tos
            retire(c_target + 32'd8, spn, 1'b0, tos, body_ok ? RT_D : RT_F);
    endtask

    // LW/SW continue in the pipeline: i+1 (from dl_w) goes to U_X; its operand read
    // and the fetch of i+2 are in the request block. They write the stack only above
    // what i+1 reads, so nothing to forward.
    task automatic lws_next();
        w0   <= n_w;
        ib   <= n_b;
        imm  <= '0;
        nf_v <= n2_ok;
        fw_v <= 0;
    endtask

    // push pv (slow paths: load, mul, div, select) and retire; the RAM write is above
    task automatic push_retire(input logic [63:0] v, input logic [1:0] how);
        if (a.sp >= d.stack_limit) trap(TRAP_STACK_OVERFLOW);
        else begin
            a.sp <= a.sp + 1'b1;
            tos  <= v;
            retire(next_pc, a.sp + 1'b1, {{(34-SW){1'b0}}, a.sp + 1'b1} > frame_base, v, how);
        end
    endtask

    // atomics: write nw (U_MW), then push old (U_APUSH)
    task automatic a_store(input logic [63:0] nw, input logic [63:0] old);
        mval    <= nw;
        ms_d    <= 96'(nw) << {ea[1:0], 3'b000};
        ms_be   <= 12'((16'd1 << msize) - 16'd1) << ea[1:0];
        mi      <= 0;
        at_push <= 1;
        a_res   <= old;
        us      <= U_MW;
    endtask

    // a LENT_COPY without its caller in CALLING: the host does what is left of it. The
    // operands are at stack[sp] and above it, as a host call's arguments
    task automatic lent_host();
        a.hc_kind  <= HC_LENT;
        a.hc_idx   <= 6'(ik);
        a.hc_nargs <= 16'd3;
        a.hc_nres  <= '0;
        stop(S_HOSTCALL, 8'd0);
    endtask

    // an atomic that read `old` (zero-extended): read-modify-write, cmpxchg or wait
    task automatic a_done(input logic [63:0] old);
        logic [63:0] sm, nw;
        sm = (msize == 4'd8) ? 64'hFFFF_FFFF_FFFF_FFFF : ((64'd1 << {msize, 3'b000}) - 64'd1);
        if (icls == CLS_RMW) begin
            case (akind)
                3'd0:    nw = old + p0;            // add
                3'd1:    nw = old - p0;            // sub
                3'd2:    nw = old & p0;            // and
                3'd3:    nw = old | p0;            // or
                3'd4:    nw = old ^ p0;            // xor
                default: nw = p0;                  // xchg
            endcase
            a_store(nw & sm, old);
            a_yld <= (nw & sm) == old;
        end else if (akind == AK_CMPXCHG) begin    // p1 expected, p0 replacement
            if (old == (p1 & sm)) a_store(p0 & sm, old);
            else begin a_res <= old; us <= U_APUSH; end
            // a failed compare-exchange, or one that writes what was there (musl's
            // spin hint, 0 with 0): another thread has what this one wants
            a_yld <= old != (p1 & sm) || (p0 & sm) == old;
        end else begin                              // wait: p1 expected, p0 timeout (ns)
            if (old != (p1 & sm)) a_res <= 64'd1;           // not-equal
            else if (p0 == 64'd0) a_res <= 64'd2;           // timed out
            else begin                                       // ok, once woken
                a_res  <= 64'd0;
                wt_go  <= 1;
                wt_tmn <= !p0[63];                           // > 0: timed (the manager's)
            end                                              // (n_pa: set in U_AA)
            us <= U_APUSH;
        end
    endtask

    // checks before execution (the model's order): fuel, then the instruction's own
    // index and capability checks; instructions that stop the context stop here
    task automatic dispatch(input logic [31:0] w, input logic [31:0] b);
        logic [9:0] o;
        o = w[11:2];
        if (fuel_en && a.fuel == 0) begin
            if (yield_on) stop(S_PREEMPTED, 8'd0);   // the host may add fuel
            else trap(TRAP_FUEL);
        end else begin
            us <= U_X;
            case (o)
                OPC_LOCAL_GET, OPC_LOCAL_SET, OPC_LOCAL_TEE:
                    if ({1'b0, b} >= 33'(a.nloc)) trap(TRAP_LOCAL_OOB);
                OPC_GLOBAL_GET, OPC_GLOBAL_SET:
                    if (b >= d.n_globals) trap(TRAP_GLOBAL_OOB);
                // (B = 1: software's conversion of a NaN to an integer, D-108)
                OPC_UNREACHABLE: trap(b == 32'd1 ? TRAP_BAD_CONVERSION : TRAP_UNREACHABLE);
                OPC_ENTER:       trap(TRAP_ILLEGAL_OP);
                // BRK stops for the debugger only with the debug capability
                OPC_BRK: if (d.debug_en) stop(S_HALTED, {4'd0, DBG_BRK});
                         else trap(TRAP_ILLEGAL_OP);
                OPC_HOSTCALL: begin
                    if (b >= 32'd64 || !d.import_cap[b[5:0]])
                        trap(TRAP_IMPORT_DENIED);
                    else if (need_fail(a.sp, frame_base, 34'(w[31:16])))
                        trap(TRAP_STACK_UNDERFLOW);
                    else begin
                        a.sp       <= a.sp - SW'(w[31:16]);
                        a.hc_kind  <= HC_IMPORT;
                        a.hc_idx   <= b[5:0];
                        a.hc_nargs <= w[31:16];
                        a.hc_nres  <= w[15:12];
                        if (d.n_gates == 0) stop(S_HOSTCALL, 8'd0);
                        else begin
                            // (VERSION 13) by the core itself, if the import has a gate and
                            // its callee is open; any step below may still stop here
                            a.dbg <= 8'd0;
                            g_i <= '0; g_q <= 0;
                            us  <= U_G0;
                        end
                    end
                end
                default: ;
            endcase
        end
    endtask

    // load context ld_n into the core and continue it as its rs_b says
    task automatic load();
        logic [CW-1:0] n;
        n = ld_n;
        a        <= abank[n];
        d        <= sanitize(bank(n));
        cur      <= n;
        a_grp    <= grp_b[n];
        loaded   <= 1;
        q_cnt    <= '0;
        skip_bp  <= 0;
        from_pf  <= 0;
        st_valid <= 0;
        r_done   <= 0;
        wt_go    <= 0;
        a_yld    <= 0;
        wp_pend  <= 0;
        switches <= switches + 1;
        case (rs_b[n])
            RS_F0:     begin tr_ret <= 0; us <= U_TR; end
            RS_F0SKIP: begin skip_bp <= 1; tr_ret <= 0; us <= U_TR; end
            RS_HCR: begin
                // complete a host call: the instruction is HOSTCALL, MEMORY_GROW or
                // MEMORY_ATOMIC_NOTIFY (the manager's part of a notify)
                w0      <= {20'd0, abank[n].hc_kind == HC_NOTIFY ? OPC_MEMORY_ATOMIC_NOTIFY :
                                   abank[n].hc_kind == HC_LENT ? OPC_LENT_COPY :
                                   abank[n].hc_kind == HC_GROW ? OPC_MEMORY_GROW : OPC_HOSTCALL,
                            LEN_64};
                next_pc <= abank[n].pc + 32'd8;
                us      <= U_HCR;
            end
            default: begin                              // INVOKE
                a.pc <= HOST_RET;                       // traps during the call report pc -1
                start_call(dbank[n].entry, HOST_RET, 1'b1, 1'b0);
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
            for (int c = 0; c < NCTX; c++) begin
                open_b[c] <= 0; tag_b[c] <= '0; cl_v[c] <= 0; cl_nr[c] <= 0;
                cl_from[c] <= '0; cl_to[c] <= '0;
            end
            calls <= '0; g_ent <= '0; gw_i <= '0; gw_n <= '0; gw_bad <= 0; bk_live <= 0;
            for (int k = 0; k < 2; k++) begin gw_p[k] <= '0; gw_e[k] <= '0; end
            g_i <= '0; g_qi <= '0; g_q <= 0; g_m <= '0; g_to <= '0;
            cycles <= '0; quantum <= 32'd64; q_cnt <= '0; fence_cnt <= '0; switches <= '0;
            for (int c = 0; c < NCTX; c++) begin
                fx_addr[c] <= '0; fx_len[c] <= '0; fx_base[c] <= '0; fx_dom[c] <= '0;
            end
            f_sel <= '0; f_hold <= 0; hm_on <= 0;
            port_dom <= '0; pd_miss <= 0;
            lk_set <= 0; hold <= 0; lk_w <= 0; a_grp <= '0;
            {nr_req, nr_done, nr_need, nr_first} <= '0; nr_seq <= 7'(LINK);
            {rn_on, rn_ack, rn_need, rn_kw, rn_cnt, rn_left} <= '0; rn_m <= '0;
            e_on <= 0; e_ld <= 0; e_ctx <= '0; e_st <= E_NEXT; e_pool <= '0; e_i <= '0;
            for (int i = 0; i < 4; i++) e_n[i] <= '0;
            e_sb <= '0; e_cb <= '0; e_gb <= '0; e_tb <= '0; e_addr <= '0;
            e_lo <= '0; e_hi <= '0; e_buf <= '0; e_mhold <= 0; e_cnt <= '0;
            sl_on <= 0; sl_len_r <= '0; sl_pad_r <= '0; sl_len <= '0; sl_runw <= '0;
            sl_t <= '0; sl_at <= '0; sched_n <= 5'd1; sl_idx <= '0; sl_dom <= '0;
            sl_run <= 0; sl_due <= 0; sl_tq <= 0; sl_first <= 0; sl_inv <= 0; sl_flushed <= 0;
            sl_late <= '0; sw_t <= '0; sw_max <= '0;
            for (int i = 0; i < 16; i++) sched[i] <= '0;
            ddr_base <= '0; ddr_size <= '0; win_size <= '0; win_top <= '0; code_off <= '0; mc_inv <= 0;
            port_base <= '0;
            next_pc <= '0;
            us <= U_IDLE; hs <= '0; h_ready <= 0; h_rdata <= '0;
            st_valid <= 0; r_done <= 0; wp_pend <= 0; c_tail <= 0;
            run_q <= '0; irq_en <= '0; irq_pend <= '0; o_irq <= 0;
            wt_go <= 0; at_push <= 0; a_yld <= 0; swait <= '0;
            for (int i = 0; i < NKW; i++) begin kw_v[i] <= 0; kw_pa[i] <= '0; end
            for (int c = 0; c < NCTX; c++) begin wt_pa[c] <= '0; wt_tm[c] <= 0; w_old[c] <= '0; end
        end else begin
            cycles  <= cycles + 1;
            h_ready <= 0;
            run_q    <= o_run;
            irq_pend <= irq_pend | run_fell;
            o_irq    <= |(irq_pend & irq_en);
            if (fence_hit) fence_cnt <= fence_cnt + 1;

            // ------------------------------------------------ fill engine
            mc_inv <= 0;
            f_hold <= f_use && !mm_b_done;
            if (f_use) f_sel <= f_cur;
            hm_on  <= h_mm && h_mm_ok && !mm_b_done;

            // ------------------------------------------------ save engine (VERSION 12)
            e_mhold <= e_use && !mm_b_done;
            if (e_on) begin
                case (e_st)
                    E_NEXT:
                        if (e_i < e_n[e_pool]) e_st <= e_ld ? E_R0 : E_P;
                        else if (e_pool == 2'd3) begin e_on <= 0; e_cnt <= e_cnt + 16'd1; end
                        else begin e_pool <= e_pool + 2'd1; e_i <= '0; end
                    E_P: if (e_pgrant) begin
                        if (e_ld) begin e_i <= e_i + 32'd1; e_st <= E_NEXT; end
                        else e_st <= E_L;
                    end
                    E_L: begin
                        case (e_pool)
                            2'd0: e_buf <= stk_b_rdata;
                            2'd1: e_buf <= cs_b_rdata;
                            2'd2: e_buf <= gl_b_rdata;
                            default: e_buf <= tb_b_rdata;
                        endcase
                        e_st <= E_W0;
                    end
                    default: if (e_use && mm_b_done) begin       // a word in DDR
                        e_addr <= e_addr + MEM_AW'(4);
                        case (e_st)
                            E_W0: e_st <= E_W1;
                            E_W1: begin e_i <= e_i + 32'd1; e_st <= E_NEXT; end
                            E_R0: begin e_buf[31:0] <= mm_b_rdata; e_st <= E_R1; end
                            default: begin e_buf[63:32] <= mm_b_rdata; e_st <= E_P; end
                        endcase
                    end
                endcase
            end
            if (f_use && mm_b_done) begin               // one word per cache write
                fx_addr[f_cur] <= fx_addr[f_cur] + MEM_AW'(4);
                fx_len[f_cur]  <= fx_len[f_cur] - 32'd4;
            end

            // ------------------------------------------------ slots (VERSION 11)
            if (sl_on) begin
                sl_t <= sl_t + 32'd1;
                sl_tq <= sl_runw > SL_TAIL && sl_t >= sl_len - SL_TAIL;
                if (sl_run && sl_t >= sl_runw) sl_run <= 0;     // the pad starts
                // the switch: the context in the core leaves at its next instruction
                // (sl_stop), then both caches are emptied and DDR made current
                if (!sl_go && !sl_flushed) begin
                    sw_t <= sw_t + 32'd1;
                    if (!loaded && !sl_inv) begin
                        mc_inv <= 1; sl_inv <= 1;
                    end else if (sl_inv && mc_idle && ic_idle) begin
                        sl_inv <= 0; sl_flushed <= 1;
                        if (sw_t > sw_max) sw_max <= sw_t;
                    end
                end
                // the next slot: its domain starts once the switch is done, on the
                // grid when the pad held it (else it counts in SLOT_LATE)
                // (VERSION 12: and no host or engine word in the cache, its writes in
                // DDR: whatever the pad's work left never reaches the next slot)
                if (sl_due && sl_flushed && mc_idle && !e_mhold && !hm_on) begin
                    sl_due <= 0; sl_flushed <= 0; sl_run <= 1; sw_t <= '0;
                    sl_idx <= 4'(5'(sl_idx) + 5'd1 >= sched_n ? 5'd0 : 5'(sl_idx) + 5'd1);
                    sl_dom <= sched[5'(sl_idx) + 5'd1 >= sched_n ? 4'd0 : sl_idx + 4'd1];
                    if (sl_first) begin
                        sl_first <= 0; sl_t <= 32'd1; sl_at <= cycles;
                    end else if (sl_t != 0) sl_late <= sl_late + 32'd1;
                end
                // the grid: slot after slot of SLOT_LEN cycles
                if (!sl_first && sl_t + 32'd1 >= sl_len) begin
                    sl_t <= '0; sl_at <= cycles + 64'd1; sl_due <= 1;
                    sl_len <= sl_len_r;
                    sl_runw <= sl_len_r > sl_pad_r ? sl_len_r - sl_pad_r : 32'd0;
                end
            end

            // ------------------------------------------------ host port
            if (h_new) begin
                if (h_isglob) begin
                    h_rdata <= glob_read(h_addr[11:0]);
                    h_ready <= 1;
                    if (h_we) begin
                        if (h_addr[11:0] == G_QUANTUM) quantum <= h_wdata;
                        if (h_addr[11:0] == G_IRQ_EN) irq_en <= NCTX'(h_wdata);
                        // write 1s to clear; a stop in this very cycle stays pending
                        if (h_addr[11:0] == G_IRQ_PEND)
                            irq_pend <= (irq_pend & ~NCTX'(h_wdata)) | run_fell;
                        if (h_addr[11:0] == G_DDR_BASE && layout_ok) begin
                            ddr_base <= {h_wdata[31:6], 6'd0};
                            win_size <= fit_of({h_wdata[31:6], 6'd0}, ddr_size);
                        end
                        if (h_addr[11:0] == G_DDR_SIZE && layout_ok) begin
                            ddr_size <= {1'b0, h_wdata[31:6], 6'd0};
                            win_size <= fit_of(ddr_base, {1'b0, h_wdata[31:6], 6'd0});
                            win_top  <= win_of({1'b0, h_wdata[31:6], 6'd0});
                            code_off <= top_of({1'b0, h_wdata[31:6], 6'd0});
                        end
                        // 64-byte aligned, and the whole area inside 2**MEM_AW (the
                        // host port addresses it from code_off)
                        if (h_addr[11:0] == G_CODE_OFF && layout_ok)
                            code_off <= (33'({h_wdata[31:6], 6'd0}) > WIN_MAX - CODE_SZ)
                                        ? WIN_MAX - CODE_SZ : 33'({h_wdata[31:6], 6'd0});
                        // [1] (VERSION 11): only in the run window of domain [7:4] (with
                        // slots on): the manager empties the caches after writing a
                        // program's memory in DDR, never in another domain's slot (the
                        // switch before the program's next slot empties them anyway)
                        if (h_addr[11:0] == G_MCACHE && h_wdata[0] &&
                            (!h_wdata[1] || !sl_on || (sl_go && sl_dom == h_wdata[7:4])))
                            mc_inv <= 1;
                        if (h_addr[11:0] == G_PORT_BASE) port_base <= {h_wdata[MEM_AW-1:6], 6'd0};
                        if (h_addr[11:0] == G_PORT_DOM) begin port_dom <= h_wdata[3:0]; pd_miss <= 0; end
                        if (h_addr[11:0] == G_SWAIT) swait <= NCTX'(h_wdata);
                        if (h_addr[11:0] == G_XLINK) lk_set <= LINK && h_wdata[0];
                        // slots (VERSION 11): switched on, the first slot starts after
                        // a switch (whatever was in the core leaves, the caches are
                        // emptied) with the schedule's first domain
                        if (h_addr[11:0] == G_SLOTS) begin
                            if (h_wdata[0] && !sl_on) begin
                                sl_on <= 1; sl_run <= 0; sl_due <= 1; sl_first <= 1;
                                sl_inv <= 0; sl_flushed <= 0; sw_t <= '0; sl_t <= '0;
                                sl_idx <= 4'(sched_n - 5'd1);
                                sl_len <= sl_len_r;
                                sl_runw <= sl_len_r > sl_pad_r ? sl_len_r - sl_pad_r : 32'd0;
                            end else if (!h_wdata[0]) begin
                                sl_on <= 0; sl_run <= 0; sl_due <= 0; sl_inv <= 0;
                                sl_flushed <= 0;
                            end
                        end
                        if (h_addr[11:0] == G_SLOT_LEN) sl_len_r <= h_wdata;
                        if (h_addr[11:0] == G_SLOT_PAD) sl_pad_r <= h_wdata;
                        if (h_addr[11:0] == G_SCHED_N)
                            sched_n <= h_wdata == 0 ? 5'd1 : h_wdata > 16 ? 5'd16 : 5'(h_wdata);
                        if (h_addr[11:0] == G_SCHED0)
                            for (int i = 0; i < 8; i++) sched[i] <= h_wdata[4*i +: 4];
                        if (h_addr[11:0] == G_SCHED1)
                            for (int i = 0; i < 8; i++) sched[8 + i] <= h_wdata[4*i +: 4];
                        if (h_addr[11:0] == G_SLOT_LATE) sl_late <= '0;
                        if (h_addr[11:0] == G_SW_MAX) sw_max <= '0;
                        for (int i = 0; i < NKW; i++)
                            if (h_addr[11:0] == G_KW + 12'(4 * i)) begin
                                kw_v[i]  <= h_wdata[0];
                                kw_pa[i] <= {h_wdata[MEM_AW-1:2], 2'b00};
                            end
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
                    end else if (h_grow_req) begin
                        // grow by region: waits while the core may load a context
                        h_rdata <= 32'd0;
                        h_ready <= !h_grow_wait;
                        if (h_grow && loaded && d.mem_base == g_base && g_bytes > d.mem_bytes)
                            d.mem_bytes <= g_bytes;         // the loaded copy, at once
                    end else if (!u_sw) begin       // writes wait out a switch
                        h_rdata <= 32'd0;
                        h_ready <= 1;
                        // (VERSION 13) a write shuts the context (but OPEN, below)
                        if (!h_ctx_busy) open_b[hctx] <= 0;
                        if (!h_ctx_busy && h_off == R_LINK) tag_b[hctx] <= h_wdata[31:16];
                        if (h_off == R_CMD) begin
                            case (h_wdata[7:0])
                                CMD_HALT: if (h_halt_now) begin
                                    if (h_halt_wait) h_ready <= 0;   // it may load now
                                    else if (rs_b[hctx] == RS_HCR) begin
                                        st_b[hctx] <= S_HOSTCALL; rs_b[hctx] <= RS_F0;
                                    end else st_b[hctx] <= S_HALTED;
                                end else if (st_b[hctx] == S_RUNNING) halt_b[hctx] <= 1;
                                // (VERSION 13) a caller: its call is the host's from here
                                else if (st_b[hctx] == S_CALLING) st_b[hctx] <= S_HOSTCALL;
                                // (a context whose memory is being filled is not loaded
                                // until the fill ends: can_run; not while WAITING: only
                                // a notify, WAKE or PARK ends a wait)
                                CMD_INVOKE: if (!h_ctx_busy && st_b[hctx] != S_WAITING) begin
                                    st_b[hctx]   <= S_RUNNING;
                                    rs_b[hctx]   <= RS_INVOKE;
                                    halt_b[hctx] <= 0;
                                    gen_b[hctx]  <= gen_b[hctx] + 1'b1;
                                    cl_v[hctx]   <= 0;
                                end
                                CMD_OPEN: if (!h_ctx_busy && (st_b[hctx] == S_READY ||
                                                              st_b[hctx] == S_DONE)) begin
                                    open_b[hctx] <= 1; cl_v[hctx] <= 0;
                                end
                                CMD_RESUME: if (!h_ctx_busy && h_wdata[31:16] == gen_b[hctx]) begin
                                    if (st_b[hctx] == S_HALTED || st_b[hctx] == S_PREEMPTED) begin
                                        st_b[hctx] <= S_RUNNING; rs_b[hctx] <= RS_F0SKIP;
                                        halt_b[hctx] <= 0;
                                    end else if (st_b[hctx] == S_HOSTCALL) begin
                                        st_b[hctx] <= S_RUNNING; rs_b[hctx] <= RS_HCR;
                                        halt_b[hctx] <= 0;
                                    end
                                end
                                // a WAITING context runs again (h_wake: GEN and state
                                // checked)
                                CMD_WAKE: if (h_wake) begin
                                    st_b[hctx] <= S_RUNNING; rs_b[hctx] <= RS_F0;
                                end
                                // a WAITING context out of the core's waits (h_park: GEN
                                // and state checked); it continues after its wait with
                                // RESUME, wherever the manager puts it
                                CMD_PARK: if (h_park) begin
                                    st_b[hctx] <= S_HALTED; rs_b[hctx] <= RS_F0;
                                end
                                // ignored while the context's own fill runs (VERSION
                                // 11: the host waits for its FILL_LEFT 0 first); a fill
                                // paused outside its domain's slots holds nobody's
                                // the save engine (VERSION 12): ignored while it is busy,
                                // or if the image would not fit in the window out of the code area
                                CMD_SAVE, CMD_LOAD: if (e_start) begin
                                    e_on <= 1; e_ld <= h_wdata[7:0] == CMD_LOAD; e_ctx <= hctx;
                                    e_st <= E_NEXT; e_pool <= '0; e_i <= '0;
                                    e_n[0] <= ec_n0; e_n[1] <= ec_n1;
                                    e_n[2] <= hd_s.n_globals; e_n[3] <= ec_n3;
                                    e_sb <= hd_s.stack_base; e_cb <= hd_s.cstack_base;
                                    e_gb <= hd_s.globals_base; e_tb <= hd_s.table_base;
                                    e_addr <= img_b[hctx];
                                    e_lo <= 33'(img_b[hctx]); e_hi <= 33'(ec_end);
                                end
                                CMD_FILL: if (!h_ctx_busy && fx_len[hctx] == 0) begin
                                    // whole words only, even if the bank holds garbage
                                    // (it is not reset)
                                    if (34'({hd.fill_addr[31:2], 2'b00}) +
                                        34'({hd.fill_len[31:2], 2'b00}) <=
                                        34'(hd_s.mem_bytes)) begin
                                        fx_addr[hctx] <= hd_s.mem_base +
                                                         MEM_AW'({hd.fill_addr[31:2], 2'b00});
                                        fx_len[hctx]  <= {hd.fill_len[31:2], 2'b00};
                                        fx_base[hctx] <= hd_s.mem_base;
                                        fx_dom[hctx]  <= dom_b[hctx];
                                    end
                                end
                                default: ;
                            endcase
                        end else if (h_off == R_STATE && !h_ctx_busy && st_b[hctx] != S_WAITING) begin
                            // READY, or HALTED to continue at PC with RESUME (checkpoints),
                            // or TRAPPED (a host call the manager answers with a trap);
                            // not while WAITING (PARK takes a waiter out)
                            if (h_wdata[3:0] == S_READY || h_wdata[3:0] == S_HALTED ||
                                h_wdata[3:0] == S_TRAPPED) begin
                                st_b[hctx] <= h_wdata[3:0];
                                rs_b[hctx] <= RS_F0;
                            end
                            // or HOSTCALL: a context saved in a host call, restored
                            // (D-072); RESUME completes the call as usual
                            if (h_wdata[3:0] == S_HOSTCALL) begin
                                st_b[hctx] <= S_HOSTCALL;
                                rs_b[hctx] <= RS_F0;
                            end
                        end
                        // arch/desc registers: written through the bank ports above
                    end
                end else begin                            // pools and DDR
                    hq_we <= h_we; hq_addr <= h_addr; hq_wdata <= h_wdata; hq_be <= h_be;
                    hs <= 2'd1;
                end
            end else if (hs == 2'd1) begin
                if (pd_drop) begin                        // PORT_DOM (VERSION 12)
                    h_rdata <= 32'd0; h_ready <= 1; hs <= 2'd0; pd_miss <= 1;
                end else if (hq_region == 4'h8 || hq_region == 4'h1) begin  // DDR: through the cache
                    if (mm_b_done && !f_use && !e_use) begin  // (between the others' words)
                        h_rdata <= mm_b_rdata;
                        // a code write: then drop the line from the instruction cache
                        if (hq_region == 4'h1 && hq_we) hs <= 2'd3;
                        else begin h_ready <= 1; hs <= 2'd0; end
                    end
                end else if (!(hq_region == 4'h2 && stk_w_en)) hs <= 2'd2;   // the core writes the stack: wait
            end else if (hs == 2'd2) begin
                case (hq_region)
                    4'h2: h_rdata <= hq_addr[2] ? stk_b_rdata[63:32] : stk_b_rdata[31:0];
                    4'h3: h_rdata <= hq_addr[2] ? cs_b_rdata[63:32] : cs_b_rdata[31:0];
                    4'h4: h_rdata <= hq_addr[2] ? gl_b_rdata[63:32] : gl_b_rdata[31:0];
                    4'h5: h_rdata <= hq_addr[2] ? tb_b_rdata[63:32] : tb_b_rdata[31:0];
                    default: h_rdata <= 32'd0;
                endcase
                h_ready <= 1;
                hs <= 2'd0;
            end else if (hs == 2'd3 && ic_inv_ack) begin      // the code line is dropped
                h_ready <= 1;
                hs <= 2'd0;
            end

            // ------------------------------------------------ core
            if (loaded) a.cyc <= a.cyc + 1;
            // fold the last commit into the signature (U_SWITCH saves sig_f directly)
            if (cr_v) begin a.sig <= sig_f; cr_v <= 0; end
            fp_go <= 0;
            // (VERSION 13) a caller whose callee stopped otherwise than by returning to it:
            // the call is the host's
            for (int c = 0; c < NCTX; c++)
                if (st_b[c] == S_CALLING && !o_run[cl_to[c]]) st_b[c] <= S_HOSTCALL;
            for (int c = 0; c < NCTX; c++)
                g_m[c] <= open_b[c] && tag_b[c] == g_ent[47:32] && dom_b[c] == dom_b[cur];
            bk_live <= g_live;
            // the arguments of a call through a gate, one a cycle
            if (!stall) begin
                g_q  <= g_take;
                g_qi <= g_i;
                if (g_take) g_i <= g_i + 1'b1;
            end
            // the link is free again once the atomic that took it has ended, however it did
            if (LINK && hold && us != U_LK && us != U_MR && us != U_MW && us != U_LQ &&
                us != U_NTF && us != U_APUSH) hold <= 0;
            // the other core's notify
            if (LINK) begin
                // (a context that has left its wait is no longer meant, should it wait again)
                if (rn_on) for (int c = 0; c < NCTX; c++) if (st_b[c] != S_WAITING) rn_m[c] <= 0;
                if (!li.nreq) rn_ack <= 0;
                else if (!rn_on && !rn_ack) begin
                    rn_on <= 1; rn_cnt <= '0; rn_left <= li.nleft;
                    for (int c = 0; c < NCTX; c++) rn_m[c] <= st_b[c] == S_WAITING && wt_pa[c] == li.npa;
                    rn_kw <= 0;
                    for (int i = 0; i < NKW; i++) if (kw_v[i] && kw_pa[i] == li.npa) rn_kw <= 1;
                end else if (rn_wake) begin
                    st_b[rn_i] <= S_RUNNING; rs_b[rn_i] <= RS_F0;
                    rn_left <= rn_left - 1'b1; rn_cnt <= rn_cnt + 1'b1;
                end else if (rn_on && (!rn_hold || rn_c == '0 || rn_left == 0)) begin
                    rn_on <= 0; rn_ack <= 1; rn_need <= rn_kw;
                    for (int c = 0; c < NCTX; c++)
                        if (rn_m[c] && st_b[c] == S_WAITING && wt_tm[c]) rn_need <= 1;
                end
            end
            // a cache holds the core: the cycle repeats (its requests too)
            if (!stall) case (us)
                U_IDLE: if (nxt_v) load();

                // the active context stopped, or its quantum ended: save it (bank write
                // port, above) and load the next RUNNING context in the same cycle
                U_SWITCH: begin
                    if (nxt_v && nxt == cur && st_b[cur] == S_RUNNING) begin
                        q_cnt <= '0;                  // nobody else to run: continue
                        us    <= U_F;
                    end else if (nxt_v) begin
                        load();
                    end else begin
                        loaded <= 0;
                        us     <= U_IDLE;
                    end
                end

                // ---------------------------------------- fetch and decode
                U_F: begin
                    if (bp_hit && d.debug_en && !skip_bp)
                        stop(S_HALTED, {bp_idx, DBG_BP});
                    else if (a.pc[1:0] != 0 || {1'b0, a.pc} + 33'd4 > {1'b0, d.code_len})
                        trap(TRAP_CODE_OOB);
                    else
                        us <= U_D;
                    skip_bp  <= 0;
                    st_valid <= 0;
                    r_done   <= 0;
                    wt_go    <= 0;
                    wp_pend  <= 0;
                end
                U_D: begin
                    logic [31:0] w;
                    w = d_wb[31:0];
                    w0 <= w;
                    ib <= d_wb[63:32];
                    imm <= '0;
                    dl_v <= 0;
                    fw_v <= 0;
                    nf_v <= d_n_ok;
                    // a fetch ahead skipped U_F's breakpoint check (alignment and bounds
                    // were checked before fetching)
                    if (from_pf && bp_hit && d.debug_en)
                        stop(S_HALTED, {bp_idx, DBG_BP});
                    else if (w[1:0] != LEN_64 && w[1:0] != LEN_128)
                        trap(TRAP_ILLEGAL_OP);
                    else if ({1'b0, a.pc} + (w[1:0] == LEN_128 ? 33'd16 : 33'd8)
                             > {1'b0, d.code_len})
                        trap(TRAP_CODE_OOB);
                    else if (!op_valid(w[11:2]) || op_is128(w[11:2]) != (w[1:0] == LEN_128))
                        trap(TRAP_ILLEGAL_OP);
                    else if (w[1:0] == LEN_128)
                        us <= U_F2;
                    else
                        dispatch(w, d_wb[63:32]);
                    from_pf <= 0;
                end
                U_F2: us <= U_D2;
                U_D2: begin imm <= code_rdata; nf_v <= 0; fw_v <= 0; dispatch(w0, ib); end

                // ---------------------------------------- execute
                U_X: begin
                    p0      <= tos;
                    p1      <= nos;
                    next_pc <= seq_pc;
                    if (x_uf) begin
                        a.sp <= uf_sp;
                        trap(TRAP_STACK_UNDERFLOW);
                    end else if (x_simple) begin
                        if (x_ovf) trap(TRAP_STACK_OVERFLOW);
                        else begin
                            a.sp <= x_sp;
                            tos  <= x_tos;
                            retire(x_npc, x_sp, {{(34-SW){1'b0}}, x_sp} > frame_base, x_tos,
                                   x_pipe ? RT_X : x_lat ? RT_DL : x_pf ? RT_D : RT_F);
                            // decode i+1 (used only if it continues in U_X or U_D)
                            dl_w <= code_rdata;
                            if (x_pipe) begin
                                w0   <= n_w;
                                ib   <= n_b;
                                imm  <= '0;
                                nf_v <= n2_ok;
                                fw_v <= n_rd && x_sw && n_roff == x_woff;
                                fw_d <= x_wdata;
                            end
                        end
                    end else begin
                        a.sp <= a.sp - SW'(x_pops);
                        case (icls)
                            CLS_FLT, CLS_FCV: if (!FPU) trap(TRAP_ILLEGAL_OP);
                            else begin                    // a = second popped, b = top
                                fp_go <= 1;
                                fp_cv <= icls == CLS_FCV;
                                fp_op <= iop[5:0];
                                fp_a  <= fp_unary ? tos : nos;
                                fp_b  <= tos;
                                us    <= U_FPU;
                            end
                            CLS_ALU, CLS_CMP, CLS_CONV: begin
                                if (is_mul) begin
                                    mul_cnt <= 3'd4;
                                    us      <= U_MUL;
                                end else begin   // div/rem: x = second operand, y = top
                                    logic [63:0] x, y, mask;
                                    logic w, sgn;
                                    w = iop[5];
                                    mask = w ? 64'hFFFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF;
                                    x = nos & mask;
                                    y = tos & mask;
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
                                end
                            end
                            CLS_LOAD, CLS_STORE: begin
                                /* verilator lint_off UNUSEDSIGNAL */
                                logic [63:0] addr;
                                /* verilator lint_on UNUSEDSIGNAL */
                                logic [32:0] e;
                                logic [4:0]  wm;
                                logic [3:0]  sz;
                                addr = (icls == CLS_LOAD) ? tos : nos;
                                e  = {1'b0, addr[31:0]} + {1'b0, ib};
                                sz = 4'd1 << iop[1:0];
                                wm = wp_match(e, 7'(sz), icls == CLS_STORE);
                                ea      <= e;
                                msize   <= sz;
                                mi      <= 0;
                                mw_n    <= 2'((4'(e[1:0]) + sz + 4'd3) >> 2);
                                mbuf    <= '0;
                                mval    <= (icls == CLS_STORE) ? tos : 64'd0;
                                ms_d    <= 96'(tos) << {e[1:0], 3'b000};
                                ms_be   <= 12'((16'd1 << sz) - 16'd1) << e[1:0];
                                at_push <= 0;
                                wp_pend <= wm[4];
                                wp_idx  <= wm[3:0];
                                if ({1'b0, e} + 34'(sz) > {1'b0, d.mem_bytes})
                                    trap(TRAP_OOB_MEMORY);
                                else if (xm_one) begin
                                    // one word: done in the next cycle, then the next
                                    // instruction (kept in dl_w) goes through U_D
                                    dl_w  <= code_rdata;
                                    dl_ok <= nf_v;
                                    if (icls == CLS_STORE) st_valid <= 1;
                                    us <= (icls == CLS_LOAD) ? U_LW : U_SW;
                                end else
                                    us <= (icls == CLS_LOAD) ? U_MR : U_MW;
                            end
                            // (fence is simple, but for a program on both cores)
                            CLS_ATOM, CLS_RMW: begin
                                at_push <= 0;
                                us <= lk_ctx && icls == CLS_ATOM && iop[5:3] == AK_FENCE ? U_LQ : U_AA;
                            end
                            CLS_BLK: us <= U_B0;
                            default: begin   // CLS_CTRL
                                case (opc)
                                    OPC_BR:        branch(ik, ia, ib, a.sp);
                                    OPC_BR_IF, OPC_BR_UNLESS: branch(ik, ia, ib, a.sp - 1'b1);
                                    OPC_BR_TABLE: begin
                                        logic [31:0] idx;
                                        logic [35:0] ent;
                                        idx = (tos[31:0] < ib) ? tos[31:0] : ib;
                                        ent = 36'(a.pc) + 36'd8 + {idx, 3'b000};
                                        bt_ent <= ent;
                                        if (ent + 36'd8 > 36'(d.code_len)) trap(TRAP_CODE_OOB);
                                        else us <= U_BT1;
                                    end
                                    OPC_RETURN: begin
                                        if (need_fail(a.sp, frame_base, 34'(ik)))
                                            trap(TRAP_STACK_UNDERFLOW);
                                        else if (x_rf)
                                            us <= U_RET1;
                                        else begin
                                            mv_src <= a.sp - SW'(ik);
                                            mv_dst <= a.fp;
                                            mv_n   <= ik;
                                            mv_i   <= 0;
                                            mv_ret <= 1;
                                            mv_tail <= 0;
                                            us     <= (ik == 0) ? U_MVDONE : U_MVR;
                                        end
                                    end
                                    OPC_CALL: start_call(ib, seq_pc, 1'b0, x_cf);
                                    OPC_RETURN_CALL: tail_move(ib);
                                    OPC_CALL_INDIRECT, OPC_RETURN_CALL_INDIRECT: begin
                                        if (tos[31:0] >= d.table_len) trap(TRAP_INDIRECT_OOB);
                                        else us <= U_CI;
                                    end
                                    OPC_SELECT: us <= U_SEL;
                                    OPC_MEMORY_GROW: begin
                                        // host-assisted: the delta stays in stack[sp]
                                        a.hc_kind  <= HC_GROW;
                                        a.hc_idx   <= 0;
                                        a.hc_nargs <= 16'd1;
                                        a.hc_nres  <= 4'd1;
                                        stop(S_HOSTCALL, 8'd0);
                                    end
                                    default: trap(TRAP_ILLEGAL_OP);
                                endcase
                            end
                        endcase
                    end
                end

                // ---------------------------------------- slow paths that push and retire
                U_SEL: push_retire(pv, RT_F);
                U_FPU: if (fp_fin) begin
                    if (fp_trap == 2'd1) trap(TRAP_BAD_CONVERSION);
                    else if (fp_trap != 0) trap(TRAP_INT_OVERFLOW);
                    else push_retire(pv, RT_F);
                end
                U_MUL: begin
                    if (mul_cnt != 0) mul_cnt <= mul_cnt - 1'b1;
                    else push_retire(pv, RT_F);
                end
                U_DIV: begin
                    // While the partial remainder is 0, a 0 dividend bit gives a 0
                    // quotient bit (the divisor is not 0): 8 such steps in one cycle.
                    // i32 operands skip their 32 high bits in 4 cycles, small dividends
                    // most of the rest (R2, D-078).
                    if (dv_cnt >= 7'd8 && dv_r == '0 && dv_q[63:56] == 8'd0) begin
                        dv_q   <= {dv_q[55:0], 8'd0};
                        dv_cnt <= dv_cnt - 7'd8;
                    end else if (dv_cnt != 0) begin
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
                    end else push_retire(pv, RT_F);
                end

                // ---------------------------------------- memory (word-wide)
                // word mi is requested while word mi - 1 arrives
                U_MR: begin
                    if (mi != 0) mbuf[{mi - 2'd1, 5'b00000} +: 32] <= mm_rdata;
                    if (pv_go) begin
                        if (a_cont) a_done(pv);
                        else push_retire(pv, RT_F);
                    end else mi <= mi + 1'b1;
                end
                U_LW: begin
                    push_retire(pv, lws_pipe ? RT_X : dl_ok ? RT_DL : RT_F);
                    if (lws_pipe) lws_next();
                end
                U_SW: begin
                    tos <= stk_rdata;
                    retire(next_pc, a.sp, {{(34-SW){1'b0}}, a.sp} > frame_base, stk_rdata,
                           lws_pipe ? RT_X : dl_ok ? RT_DL : RT_F);
                    if (lws_pipe) lws_next();
                end
                U_MW: begin
                    if (mi + 1'b1 == mw_n) begin
                        st_valid <= 1;
                        if (lk_ctx && is_atom) us <= U_LQ;
                        else if (at_push) us <= U_APUSH; // an atomic: push the old value
                        else begin tr_ret <= 1; us <= U_TR; end
                    end else mi <= mi + 1'b1;
                end

                // ---------------------------------------- atomics (R2, D-075, D-076)
                // U_AA: the address (alignment first, then bounds, as the reference
                // interpreter), then read (U_MR), write (U_MW) or notify (U_NTF)
                U_AA: begin
                    logic [31:0] ad;
                    logic [32:0] e;
                    logic [3:0]  sz;
                    logic [4:0]  wl, ws, wm;
                    ad = a_three ? stk_rdata[31:0] : a_ld ? p0[31:0] : p1[31:0];
                    e  = {1'b0, ad} + {1'b0, ib};
                    sz = 4'd1 << iop[1:0];              // notify: 4 bytes
                    wl = wp_match(e, 7'(sz), 1'b0);
                    ws = wp_match(e, 7'(sz), 1'b1);
                    // watchpoints: loads by atomic loads, read-modify-write and cmpxchg;
                    // stores by atomic stores and both of those (not wait and notify)
                    wm = 5'd0;
                    if (a_ld) wm = wl;
                    else if (icls == CLS_ATOM && akind == AK_STORE) wm = ws;
                    else if (icls == CLS_RMW || akind == AK_CMPXCHG) wm = wl[4] ? wl : ws;
                    ea      <= e;
                    msize   <= sz;
                    mi      <= 0;
                    mw_n    <= (sz == 4'd8) ? 2'd2 : 2'd1;
                    mbuf    <= '0;
                    wp_pend <= wm[4];
                    wp_idx  <= wm[3:0];
                    // the physical address, for wait and notify; used only once the
                    // checks below have passed
                    n_pa    <= d.mem_base + MEM_AW'(e);
                    if ((e[2:0] & 3'(sz - 4'd1)) != 3'd0)
                        trap(TRAP_UNALIGNED_ATOMIC);
                    else if (34'(e) + 34'(sz) > 34'(d.mem_bytes))
                        trap(TRAP_OOB_MEMORY);
                    else if (icls == CLS_ATOM && akind == AK_STORE) begin
                        mval    <= p0;
                        ms_d    <= 96'(p0) << {e[1:0], 3'b000};
                        ms_be   <= 12'((16'd1 << sz) - 16'd1) << e[1:0];
                        at_push <= 0;
                        us      <= lk_ctx && sz == 4'd8 ? U_LK : U_MW;
                    end else if (icls == CLS_ATOM && akind == AK_NOTIFY) begin
                        n_left  <= p0[31:0];
                        n_woken <= '0;
                        nr_done <= !lk_ctx; nr_need <= 0;
                        nr_first <= LINK && nr_seq[0];
                        if (LINK) nr_seq <= {nr_seq[5:0], nr_seq[6] ^ nr_seq[5]};
                        us      <= lk_ctx ? U_LK : U_NTF;
                    end else                            // load, rmw, cmpxchg, wait
                        us <= lk_ctx && !(a_ld && sz != 4'd8) ? U_LK : U_MR;
                end
                // (atomic loads and stores of 8 bytes, two words, hold it too: or the other core
                // could see one word of a store)
                // U_LK: hold the link: taken in this core's own cycle, while the other does
                // not hold it for this program. The other's last write resolves in the next
                // cycle and is in this cache two cycles later.
                U_LK: begin
                    lk_w <= hold;
                    if (!hold) hold <= lk_ph && !(li.hold && li.grp == a_grp);
                    else if (lk_w) us <= icls != CLS_ATOM ? U_MR : akind == AK_NOTIFY ? U_NTF :
                                         akind == AK_STORE ? U_MW : U_MR;
                end
                // U_LQ: every write of this core has reached the other's cache
                U_LQ: if (lk_quiet) begin
                    if (at_push) us <= U_APUSH;
                    else begin tr_ret <= 1; us <= U_TR; end
                end
                // U_NTF: wake the oldest untimed waiter on n_pa, one per cycle, up to
                // the count. The rest goes to the manager (a host call, HC_NOTIFY) if
                // it may have waiters there: a timed waiter, a kept wait's address in
                // the filter, or the notifier's SWAIT bit (any address).
                U_NTF: begin
                    if (n_here && n_hold) begin
                    end else if (n_left != 0 && !nr_done && (nr_first || n_m == '0)) begin
                        // the other core's waiters
                        if (!nr_req) nr_req <= !li.nack;
                        else if (li.nack) begin
                            nr_req  <= 0; nr_done <= 1; nr_need <= li.nneed;
                            n_left  <= n_left - 32'(li.ncnt);
                            n_woken <= n_woken + li.ncnt;
                        end
                    end else if (n_wake) begin
                        st_b[n_oi] <= S_RUNNING;
                        rs_b[n_oi] <= RS_F0;
                        n_left     <= n_left - 1;
                        n_woken    <= n_woken + 1'b1;
                    end else if (n_left != 0 && (swait[cur] || n_tm != '0 || n_kw || nr_need)) begin
                        // the address and count stay at stack[sp], stack[sp + 1]
                        a.hc_kind  <= HC_NOTIFY;
                        a.hc_idx   <= '0;
                        a.hc_nargs <= 16'd2;
                        a.hc_nres  <= 4'd1;
                        a.wkn      <= n_woken;
                        wt_pa[cur] <= n_pa;
                        stop(S_HOSTCALL, 8'd0);
                    end else begin
                        a_res <= 64'(n_woken);
                        us    <= U_APUSH;
                    end
                end
                U_APUSH: push_retire(pv, RT_F);

                // ---------------------------------------- memory.copy, memory.fill (D-106)
                U_B0: begin
                    bk_d    <= stk_rdata[31:0];
                    bk_de   <= {1'b0, stk_rdata[31:0]} + {1'b0, p0[31:0]};
                    bk_se   <= {1'b0, p1[31:0]} + {1'b0, p0[31:0]};
                    bk_down <= !bk_fill && !bk_lent && stk_rdata[31:0] > p1[31:0];
                    bk_lb   <= lw_b[cur];
                    bk_lp   <= ik[0] ? lw_p1[cur] : lw_p0[cur];
                    bk_le   <= ik[0] ? lw_e1[cur] : lw_e0[cur];
                    us      <= U_B1;
                end
                // all that is left is checked, whatever the piece; its length: to the end
                // of the destination's line, or from the start of its last one
                U_B1: begin
                    logic [6:0] room;
                    room    = bk_down ? 7'(6'(bk_de[5:0] - 6'd1)) + 7'd1 : 7'd64 - 7'(bk_d[5:0]);
                    bk_last <= p0[31:0] <= 32'(room);
                    bk_m    <= p0[31:0] <= 32'(room) ? p0[6:0] : room;
                    tr_ret  <= 1;
                    bk_la   <= {1'b0, bk_lp} + {1'b0, p1[31:0]};
                    if (bk_lent && (!bk_live || ik[3:1] != 0)) lent_host();
                    else if (bk_de > d.mem_bytes || (!bk_fill && !bk_lent && bk_se > d.mem_bytes) ||
                             (bk_lent && 34'(bk_lp) + 34'(bk_se) > 34'(bk_le)))
                        trap(TRAP_OOB_MEMORY);
                    else us <= p0[31:0] == 0 ? U_TR : U_B2;
                end
                U_B2: begin
                    logic [32:0] x, y;
                    x = bk_down ? bk_de - 33'(bk_m) : {1'b0, bk_d} + 33'(bk_m);
                    y = bk_down ? bk_se - 33'(bk_m) : {1'b0, p1[31:0]} + 33'(bk_m);
                    ea    <= bk_down ? x : {1'b0, bk_d};
                    bk_nd <= bk_down ? bk_d : x[31:0];
                    bk_ns <= bk_down || bk_fill ? p1[31:0] : y[31:0];
                    bk_nn <= p0[31:0] - 32'(bk_m);
                    bk_a  <= bk_fill ? {1'b0, bk_d} : bk_lent ? bk_la : bk_down ? y : {1'b0, p1[31:0]};
                    bk_r  <= bk_lent ? bk_la[1:0] : bk_down ? y[1:0] : p1[1:0];
                    bk_i  <= '0;
                    bk_w  <= '0;
                    msize <= '0;                    // the commit record: where, no value
                    us    <= bk_fill ? U_BW : U_BR;
                end
                // word bk_i is requested while the one before it arrives
                U_BR, U_BW: begin
                    logic [4:0] wm;
                    wm = wp_match(bk_a, bk_m, us == U_BW);
                    if (bk_i == 0 && wm[4] && !ln_rd) begin wp_pend <= 1; wp_idx <= wm[3:0]; end
                    if (bk_sreq) bk_w <= bk_w + 1'b1;
                    bk_a    <= bk_a + 33'd4;
                    bk_i    <= bk_i + 1'b1;
                    bk_prev <= mm_rdata;
                    if (us == U_BR) begin
                        // the caller does not wait in CALLING any more: nothing is written
                        // yet, so the host may do it
                        if (ln_rd && !bk_live) lent_host();
                        else if (bk_i == bk_dw + 5'(bk_off)) begin
                            bk_i <= '0; bk_a <= ea; us <= U_BW;
                        end
                    end else if (bk_i + 5'd1 == bk_dw) begin
                        st_valid <= 1;
                        us       <= bk_last ? U_TR : U_BE;
                    end
                end
                // the rest: the same instruction again, with its operands on the stack
                U_BE: if (bk_sreq) bk_w <= bk_w + 1'b1;
                else begin
                    a.sp <= a.sp + SW'(3);
                    tos  <= {32'd0, bk_nn};
                    dl_w <= {ib, w0};
                    retire(a.pc, a.sp + SW'(3), 1'b1, {32'd0, bk_nn}, RT_DL);
                end

                // ---------------------------------------- reload tos, then retire or fetch
                U_TR:  us <= U_TRW;
                U_TRW: begin
                    tos <= stk_rdata;
                    if (tr_ret) retire(next_pc, a.sp, {{(34-SW){1'b0}}, a.sp} > frame_base,
                                       stk_rdata, RT_F);
                    else us <= U_F;
                end

                // ---------------------------------------- br_table
                U_BT1: us <= U_BT2;
                U_BT2: branch(code_rdata[15:12], code_rdata[31:16], code_rdata[63:32], a.sp);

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
                        tr_ret  <= 1;
                        us      <= U_TR;
                    end else if (mv_tail) begin
                        // the arguments are the frame's only values: enter the target
                        a.sp     <= a.fp + SW'(mv_n);
                        a.nloc   <= '0;
                        c_invoke <= 0;
                        c_tail   <= 1;
                        us       <= U_CF0;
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
                    tr_ret <= 1;
                    us     <= U_TR;
                end

                // ---------------------------------------- calls
                U_CI: us <= U_CIW;
                U_CIW: begin
                    if (tb_rdata[31:0] == NULL_PC) trap(TRAP_INDIRECT_NULL);
                    else if ({16'd0, tb_rdata[47:32]} != ib) trap(TRAP_INDIRECT_TYPE);
                    else if (opc == OPC_RETURN_CALL_INDIRECT) tail_move(tb_rdata[31:0]);
                    else start_call(tb_rdata[31:0], next_pc, 1'b0, call_ok(tb_rdata[31:0]));
                end
                U_CF0: begin
                    if (c_target[1:0] != 0 || {1'b0, c_target} + 33'd8 > {1'b0, d.code_len})
                        trap(TRAP_BAD_CALL_TARGET);
                    else us <= U_CF1;
                end
                // code_rdata = {nlocals, ENTER nparams}
                U_CF1: begin
                    if (code_rdata[11:0] != {OPC_ENTER, LEN_64}) trap(TRAP_BAD_CALL_TARGET);
                    else if (!c_tail && a.csp >= d.cstack_limit) trap(TRAP_CALL_DEPTH);
                    else if (need_fail(a.sp, frame_base, 34'(code_rdata[31:16])))
                        trap(TRAP_STACK_UNDERFLOW);
                    else if ({1'b0, 33'(a.sp)} + {2'b0, code_rdata[63:32]} > 34'(d.stack_limit))
                        trap(TRAP_STACK_OVERFLOW);
                    else begin
                        // the frame is pushed now (request block); then zero the locals
                        if (!c_tail) a.csp <= a.csp + 1'b1;
                        a.fp   <= a.sp - SW'(code_rdata[31:16]);
                        a.nloc <= SW'(code_rdata[31:16]) + SW'(code_rdata[63:32]);
                        zcnt   <= code_rdata[63:32];
                        if (code_rdata[63:32] == 0) end_call(a.sp);
                        else us <= U_CZ;
                    end
                end
                U_CZ: begin
                    a.sp <= a.sp + 1'b1;
                    zcnt <= zcnt - 1;
                    if (zcnt == 1) end_call(a.sp + 1'b1);
                end

                // ---------------------------------------- returns (fast)
                U_RET1: begin
                    a.csp  <= a.csp - 1'b1;
                    a.fp   <= SW'(cs_rdata[47:32]);
                    a.nloc <= SW'(cs_rdata[63:48]);
                    a.sp   <= a.fp + SW'(ik);
                    if (r_ret == HOST_RET) begin
                        r_done  <= 1;
                        next_pc <= a.pc;
                        tr_ret  <= 1;
                        us      <= U_TR;
                    end else if (ik == 1) begin
                        retire(r_ret, a.fp + 1'b1, 34'(a.fp + 1'b1) >
                               34'(SW'(cs_rdata[47:32])) + 34'(SW'(cs_rdata[63:48])), tos,
                               r_pf ? RT_D : RT_F);
                    end else begin
                        next_pc <= r_ret;
                        dl_ok   <= r_pf;
                        us      <= U_RET2;
                    end
                end
                U_RET2: begin
                    tos  <= stk_rdata;
                    dl_w <= code_rdata;
                    retire(next_pc, a.sp, {{(34-SW){1'b0}}, a.sp} > frame_base, stk_rdata,
                           dl_ok ? RT_DL : RT_F);
                end

                // ---------------------------------------- host-call completion
                U_HCR: begin
                    if ({1'b0, 33'(a.sp)} + 34'(a.hc_nres) > 34'(d.stack_limit))
                        trap(TRAP_STACK_OVERFLOW);
                    else begin
                        a.sp   <= a.sp + SW'(a.hc_nres);
                        tr_ret <= 1;
                        us     <= U_TR;
                    end
                end

                // ---------------------------------------- calls through a gate (D-105)
                // The caller is as a host call leaves it, so any step may stop it in
                // HOSTCALL: the host then makes the call.
                U_G0: if (a.hc_idx < d.n_gates && a.hc_nargs < 16'd16 && a.hc_nres <= 4'd1)
                          us <= U_G1;
                      else stop(S_HOSTCALL, 8'd0);
                U_G1: begin
                    g_ent <= tb_rdata;
                    for (int k = 0; k < 2; k++) begin gw_p[k] <= '0; gw_e[k] <= '0; end
                    us <= U_G2;
                end
                U_G2: if (g_ent[63] && 16'(g_ent[51:48]) == a.hc_nargs &&
                          (gw_a0 == 0 || gw_a0 < g_ent[51:48]) && (gw_a1 == 0 || gw_a1 < g_ent[51:48]))
                          us <= U_GA;
                      else stop(S_HOSTCALL, 8'd0);
                U_GA: begin
                    for (int c = NCTX - 1; c >= 0; c--) if (g_m[c]) g_to <= CW'(c);
                    if (g_m == '0) stop(S_HOSTCALL, 8'd0);
                    else if (16'(g_i) == a.hc_nargs)                // (the last arrives now)
                        us <= (gw_a0 != 0 || gw_a1 != 0) ? U_GL : U_GC;
                    gw_i <= '0;
                end
                // the windows, from the arguments in g_buf: each within the caller's
                // memory, or the call is the host's (none: empty, from 0)
                U_GL: begin
                    gw_i <= gw_i + 1'b1;
                    if (gw_a == 0) begin
                        gw_i <= 3'd4;
                        if (gw_i[2]) us <= U_GC;
                    end else case (gw_i[1:0])
                        2'd0: gw_p[gw_i[2]] <= g_out[31:0];
                        2'd1: gw_n <= g_out[31:0];
                        2'd2: begin
                            gw_e[gw_i[2]] <= {1'b0, gw_p[gw_i[2]]} + {1'b0, gw_len[31:0]};
                            gw_bad        <= gw_len[38:32] != 0;
                        end
                        default: if (gw_bad || gw_e[gw_i[2]] > d.mem_bytes) stop(S_HOSTCALL, 8'd0);
                                 else if (gw_i[2]) us <= U_GC;
                    endcase
                end
                // enter the callee: a new call of the gate's entry on an empty stack, as
                // an INVOKE; the caller waits in CALLING. The quantum goes on: programs
                // that call each other get no more of the core than one
                U_GC: if (!g_enter) stop(S_HOSTCALL, 8'd0);
                else begin
                    st_b[cur]     <= S_CALLING;
                    rs_b[cur]     <= RS_F0;             // (not as an earlier start left it)
                    cl_to[cur]    <= g_to;
                    st_b[g_to]    <= S_RUNNING;
                    rs_b[g_to]    <= RS_F0;
                    halt_b[g_to]  <= 0;
                    gen_b[g_to]   <= gen_b[g_to] + 1'b1;
                    open_b[g_to]  <= 0;
                    cl_v[g_to]    <= 1;
                    cl_from[g_to] <= cur;
                    cl_nr[g_to]   <= a.hc_nres[0];
                    lw_b[g_to]    <= d.mem_base;
                    lw_p0[g_to]   <= gw_p[0]; lw_e0[g_to] <= gw_e[0];
                    lw_p1[g_to]   <= gw_p[1]; lw_e1[g_to] <= gw_e[1];
                    calls         <= calls + 1;
                    load();
                    q_cnt    <= q_cnt;
                    a.sp     <= '0;
                    a.fp     <= '0;
                    a.nloc   <= '0;
                    a.csp    <= '0;
                    a.sig    <= '0;
                    a.pc     <= HOST_RET;               // traps during the call report pc -1
                    g_i      <= '0;
                    c_target <= {8'd0, g_ent[23:0]};
                    c_ret    <= HOST_RET;
                    c_invoke <= 1;
                    c_tail   <= 0;
                    us       <= (a.hc_nargs == 0) ? U_CF0 : U_GW;
                end
                // the arguments onto the callee's stack
                U_GW: if (a.sp >= d.stack_limit) trap(TRAP_STACK_OVERFLOW);
                else begin
                    a.sp <= a.sp + 1'b1;
                    g_i  <= g_i + 1'b1;
                    if (g_i + 1'b1 == g_ent[51:48]) us <= U_CF0;
                end
                // the callee has returned (its result is tos): push it for the caller and
                // retire its HOSTCALL; the callee is open again. A caller that does not
                // wait any more, or cannot run now: DONE, as after an INVOKE
                U_GR: if (!g_back) begin st_b[cur] <= S_DONE; us <= U_SWITCH; end
                else begin
                    st_b[cur]    <= S_DONE;
                    open_b[cur]  <= 1;
                    cl_v[cur]    <= 0;
                    st_b[ld_n]   <= S_RUNNING;
                    rs_b[ld_n]   <= RS_F0;
                    halt_b[ld_n] <= 0;
                    load();
                    q_cnt   <= q_cnt;
                    w0      <= {20'd0, OPC_HOSTCALL, LEN_64};
                    next_pc <= abank[ld_n].pc + 32'd8;
                    a_res   <= tos;
                    us      <= cl_nr[cur] ? U_APUSH : U_HCR;
                end
                default: begin us <= U_IDLE; loaded <= 0; end   // unused encodings
            endcase
        end
    end

`ifdef WPU_TRACE
    // ------------------------------------------------------------ slow switches (simulation)
    // A switch over 1,100 cycles: how long the context took to leave, and what the
    // core was doing when the pad began.
    ustate_t     pad_us;
    logic [31:0] pad_w0;
    logic [31:0] unload_t;
    always_ff @(posedge clk) if (rst_n && sl_on) begin
        if (sl_run && sl_t >= sl_runw) begin
            pad_us <= us; pad_w0 <= w0;
        end
        if (!sl_go && !sl_flushed && !loaded && !sl_inv) unload_t <= sw_t;
        if (!sl_go && !sl_flushed && sl_inv && mc_idle && ic_idle && sw_t > 32'd1100)
            $display("SLOWSWITCH %0d cycles: left after %0d, us %s w0 %08h hm_on %0d",
                     sw_t, unload_t, pad_us.name(), pad_w0, hm_on);
    end

    // ------------------------------------------------------------ commit log (simulation)
    // The model's format with the context in front:
    //   @<ctx> <retired> <pc> <MNEMONIC> sp=<sp> tos=<hex|-> [M[<ea>]/<size>=<value>]
    integer trace_fd = 0;
    initial begin
        string fname;
        if ($value$plusargs("WPU_TRACE=%s", fname)) trace_fd = $fopen(fname, "w");
    end
    // one line per commit, from the commit record; flushed when a context stops, so
    // the host sees its complete log
    always_ff @(posedge clk) if (trace_fd != 0) begin
        if (cr_v) begin
            string tos_s, st;
            tos_s = cr_tv ? $sformatf("%0h", cr_tos) : "-";
            st    = cr_st ? $sformatf(" M[%0h]/%0d=%0h", cr_ea, cr_size, cr_val) : "";
            $fwrite(trace_fd, "@%0d %0d %0h %s sp=%0d tos=%s%s\n", cr_ctx, cr_ret, cr_pc,
                    op_name(cr_opc), cr_sp, tos_s, st);
        end
        // wakeups (R2, D-078): "@<woken> WAKE <notifier>" when a notify wakes a waiter,
        // "@<woken> WAKE host" for the host's CMD_WAKE; in order with the commits, so a
        // replay on the model can switch threads at the same points
        if (n_wake) $fwrite(trace_fd, "@%0d WAKE %0d\n", n_oi, cur);
        if (rn_wake) $fwrite(trace_fd, "@%0d WAKE link\n", rn_i);
        if (h_wake) $fwrite(trace_fd, "@%0d WAKE host\n", hctx);
        // a grow by region (VERSION 10): "@<ctx> GROW <bytes>", the size every thread of
        // the program has from here on (the replay grows the model's memory here)
        if (h_grow) $fwrite(trace_fd, "@%0d GROW %0d\n", hctx, g_bytes);
        if (h_park) $fwrite(trace_fd, "@%0d PARK\n", hctx);
        if (us == U_SWITCH && st_b[cur] != S_RUNNING) $fflush(trace_fd);
    end
`endif

`ifndef SYNTHESIS
`ifndef FORMAL
    // ------------------------------------------------------------ "no escape" check
    // The instruction checks (traps) must catch every out-of-region access before the
    // fence does: in a correct core the fence never blocks anything (D-008, D-009).
    always_ff @(posedge clk) if (rst_n && fence_hit)
        $error("ESCAPE: fence blocked an access (ctx %0d, us %0d: code %0b/%0h/%0b stack %0b/%0h cstack %0b/%0h globals %0b/%0h table %0b/%0h mem %0b/%0h)",
               cur, us, ca0_req, ca0_off, ca1_req, sa_req, sa_off, ka_req, ka_off, ga_req, ga_off,
               ta_req, ta_off, ma_req, ma_off);

    // ------------------------------------------------------------ the link's rules (D-114)
    // Checked here one by one: what a program could see of a break is mostly hidden by the
    // cycles that the next instruction takes anyway.
    if (LINK) begin : g_lkchk
        logic       lc, lq;                 // linked since this instruction began; its writes have arrived
        logic       w_st, w_stall;          // the last cycle's: a write or a fence that others must see
        always_ff @(posedge clk) begin
            w_stall <= stall;
            w_st <= icls == CLS_RMW || (icls == CLS_ATOM && (iop[5:3] == AK_STORE || iop[5:3] == AK_FENCE));
            lc   <= rst_n && lk_ctx && (cr_v || lc);
            lq   <= us == U_LQ && lk_quiet || (lq && !cr_v);
            if (rst_n && lc) begin
                if (cr_v && w_st && !w_stall && !lq)
                    $error("LINK: an atomic write or a fence ended before the other core has the writes");
                if ((us == U_MW || us == U_LQ) && at_push && !hold)
                    $error("LINK: a read-modify-write lets go before the other core has its write");
                if (us == U_NTF && !hold)
                    $error("LINK: a notify without the link: a wait may be about to sleep");
                if (us == U_APUSH && wt_go && !hold)
                    $error("LINK: a wait goes to sleep without the link");
            end
        end
    end
`endif
`endif

`ifdef FORMAL
`include "wpu_core_props.svh"
`endif
    /* verilator lint_on UNUSEDSIGNAL */
endmodule

`default_nettype wire
