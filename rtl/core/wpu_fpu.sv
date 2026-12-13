// wpu_fpu: the core's float unit (D-064). IEEE 754 binary32 and binary64, round to
// nearest even, subnormals, the Wasm rules (canonical NaN results; abs, neg and
// copysign keep the bits). Results round straight to their format, so f32 never
// rounds twice. The reference is sw/wpu/flt.py; tests/rtl/test_fpu.py compares them.
//
// One operation at a time: `start` with the operation, then `done` for one cycle
// with `y` (f32 and i32 results zero-extended) and `trap` (1: NaN to integer,
// 2: integer overflow). Each step is one state and registered, for timing at 100 MHz:
//   unpack -> operation -> [add: align, add, normalise | mul: 4-cycle DSP pipeline |
//   div, sqrt: one bit per cycle] -> round (2 states) -> done
// Comparisons, min/max, abs/neg/copysign, ceil/floor/trunc/nearest and float to
// integer finish in the operation state.
//
// Operations: cv = 0 (class FLT): op = {f64, index}, index 0 abs 1 neg 2 ceil 3 floor
// 4 trunc 5 nearest 6 sqrt 7 add 8 sub 9 mul 10 div 11 min 12 max 13 copysign 14 eq
// 15 ne 16 lt 17 gt 18 le 19 ge. cv = 1 (class FCV): op = index in wpu.isa.FCV_OPS.

`default_nettype none

module wpu_fpu (
    input  wire         clk,
    input  wire         rst_n,
    input  wire         start,
    input  wire         cv,
    input  wire  [5:0]  op,
    input  wire  [63:0] a,          // first operand (the only one for unary operations)
    input  wire  [63:0] b,          // second operand
    output logic        done,
    output logic [63:0] y,
    output logic [1:0]  trap
);
    // ---------------------------------------------------------------- formats
    // (helpers take whole words and use the bits of their format)
    /* verilator lint_off UNUSEDSIGNAL */
    localparam logic [1:0] C_ZERO = 2'd0, C_FIN = 2'd1, C_INF = 2'd2, C_NAN = 2'd3;
    localparam logic [63:0] NAN64 = 64'h7FF8_0000_0000_0000, NAN32 = 64'h7FC0_0000;

    typedef struct packed {
        logic               s;
        logic [1:0]         c;
        logic signed [13:0] e;      // exponent of the leading 1
        logic [52:0]        m;      // significand, leading 1 at bit 52 (finite)
    } unp_t;

    function automatic logic [6:0] lzc64(input logic [63:0] x);
        logic [6:0] n;
        logic       seen;
        n = 7'd64; seen = 0;
        for (int i = 63; i >= 0; i--)
            if (!seen && x[i]) begin n = 7'(63 - i); seen = 1; end
        return n;
    endfunction

    function automatic unp_t unpack(input logic [63:0] x, input logic w);
        unp_t        u;
        logic [10:0] ex;
        logic [51:0] f;
        logic        all1, zero;
        logic [6:0]  lz;
        logic [52:0] t;
        logic signed [13:0] bias, emin;
        if (w) begin
            u.s = x[63]; ex = x[62:52]; f = x[51:0];
            all1 = &x[62:52]; zero = x[62:52] == 0; bias = 14'sd1023; emin = -14'sd1022;
        end else begin
            u.s = x[31]; ex = {3'd0, x[30:23]}; f = {x[22:0], 29'd0};
            all1 = &x[30:23]; zero = x[30:23] == 0; bias = 14'sd127; emin = -14'sd126;
        end
        u.e = '0; u.m = '0;
        if (all1) u.c = (f != 0) ? C_NAN : C_INF;
        else if (zero && f == 0) u.c = C_ZERO;
        else if (zero) begin                      // subnormal: normalise
            u.c = C_FIN;
            t = {1'b0, f};
            lz = lzc64({t, 11'd0});
            u.m = t << lz;
            u.e = emin - 14'(lz);
        end else begin
            u.c = C_FIN;
            u.m = {1'b1, f};
            u.e = $signed({3'd0, ex}) - bias;
        end
        return u;
    endfunction

    function automatic logic [63:0] nan_of(input logic w);
        return w ? NAN64 : NAN32;
    endfunction
    function automatic logic [63:0] inf_of(input logic w, input logic s);
        return w ? {s, 11'h7FF, 52'd0} : {32'd0, s, 8'hFF, 23'd0};
    endfunction
    function automatic logic [63:0] zero_of(input logic w, input logic s);
        return w ? {s, 63'd0} : {32'd0, s, 31'd0};
    endfunction
    function automatic logic [63:0] one_of(input logic w, input logic s);
        return w ? {s, 11'h3FF, 52'd0} : {32'd0, s, 8'h7F, 23'd0};
    endfunction
    function automatic logic sign_of(input logic [63:0] x, input logic w);
        return w ? x[63] : x[31];
    endfunction
    function automatic logic [63:0] mag_of(input logic [63:0] x, input logic w);
        return w ? {1'b0, x[62:0]} : {33'd0, x[30:0]};
    endfunction

    // ---------------------------------------------------------------- state
    typedef enum logic [3:0] {
        S_IDLE, S_UNPK, S_EXEC, S_ADD2, S_ADD3, S_MUL, S_DIV, S_SQRT, S_RND1, S_RND2, S_DONE
    } st_t;
    st_t st;

    logic        r_cv, r_w;
    logic [4:0]  r_ix;
    logic [63:0] r_a, r_b;
    unp_t        ua, ub;

    // working value for rounding: (-1)^rs * 0.rm * 2^(re + 1) with rm's leading 1 at 63
    logic               rs, rw, rst;
    logic signed [13:0] re;
    logic [63:0]        rm;

    // add
    logic               ad_sub;
    logic [65:0]        ad_x, ad_s;
    logic [52:0]        ad_ym;
    logic [13:0]        ad_d;
    // mul: 53 x 53 on DSPs, registered in and out (as the integer multiplier)
    logic [52:0]        fm_a, fm_b;
    logic [105:0]       fm_p0, fm_p1, fm_p2;
    logic [2:0]         cnt;
    // div / sqrt
    logic [6:0]         it;
    logic [54:0]        dv_r;
    logic [52:0]        dv_y;
    logic [63:0]        qt;
    logic [127:0]       sq_d;
    logic [65:0]        sq_r;
    // round, stage 1 -> 2
    logic [52:0]        k_kept;
    logic               k_g, k_st, k_s, k_w;
    logic signed [13:0] k_e;

    always_ff @(posedge clk) begin
        fm_p0 <= fm_a * fm_b;
        fm_p1 <= fm_p0;
        fm_p2 <= fm_p1;
    end

    // ---------------------------------------------------------------- FLT/FCV helpers
    // a < b and a == b for non-NaN operands (-0 == +0)
    function automatic logic f_lt(input logic [63:0] x, input logic [63:0] z, input logic w);
        logic sx, sz;
        logic [63:0] mx, mz;
        sx = sign_of(x, w); sz = sign_of(z, w); mx = mag_of(x, w); mz = mag_of(z, w);
        if (mx == 0 && mz == 0) return 0;
        if (sx != sz) return sx;
        return sx ? (mx > mz) : (mx < mz);
    endfunction
    function automatic logic f_eq(input logic [63:0] x, input logic [63:0] z, input logic w);
        logic [63:0] mx, mz;
        mx = mag_of(x, w); mz = mag_of(z, w);
        return (mx == 0 && mz == 0) || (w ? x == z : x[31:0] == z[31:0]);
    endfunction

    // ceil (0) floor (1) trunc (2) nearest (3) of a finite non-zero value
    function automatic logic [63:0] f_round(input logic [63:0] x, input unp_t u, input logic w,
                                            input logic [1:0] mode);
        logic [5:0]  fb;            // fraction bits below the binary point
        logic [63:0] mask, frac, half, base, r;
        logic        inc, s;
        logic [5:0]  p1;
        s = u.s;
        p1 = w ? 6'd52 : 6'd23;
        if (u.e >= $signed({8'd0, p1})) return w ? x : {32'd0, x[31:0]};       // already integral
        if (u.e < 0) begin                                          // |x| < 1
            case (mode)
                2'd0: return s ? zero_of(w, 1) : one_of(w, 0);
                2'd1: return s ? one_of(w, 1) : zero_of(w, 0);
                2'd2: return zero_of(w, s);
                default: return (u.e == -1 && u.m[51:0] != 0) ? one_of(w, s) : zero_of(w, s);
            endcase
        end
        fb   = p1 - 6'(u.e);
        mask = (64'd1 << fb) - 1;
        frac = x & mask;
        half = 64'd1 << (fb - 1);
        base = (w ? x : {32'd0, x[31:0]}) & ~mask;
        case (mode)
            2'd0: inc = !s && frac != 0;
            2'd1: inc = s && frac != 0;
            2'd2: inc = 0;
            default: inc = frac > half || (frac == half && base[fb]);
        endcase
        r = base + (inc ? (64'd1 << fb) : 64'd0);
        return r;
    endfunction

    // float to integer: index 0..7 (trapping) or 18..25 (saturating)
    function automatic logic [65:0] f_toint(input unp_t u, input logic [4:0] ix);
        // returns {trap[1:0], value[63:0]}
        logic [2:0]  k;
        logic        sat, w64, sgn;
        logic [64:0] mag;
        logic [64:0] lim;           // largest magnitude allowed for this sign
        logic [63:0] v, mx, mn;
        k = (ix >= 5'd18) ? 3'(ix - 5'd18) : ix[2:0];
        sat = ix >= 5'd18;
        w64 = k[2];
        sgn = !k[0];
        mx = w64 ? (sgn ? 64'h7FFF_FFFF_FFFF_FFFF : 64'hFFFF_FFFF_FFFF_FFFF)
                 : (sgn ? 64'h7FFF_FFFF : 64'hFFFF_FFFF);
        mn = sgn ? (w64 ? 64'h8000_0000_0000_0000 : 64'h8000_0000) : 64'd0;
        if (u.c == C_NAN) return sat ? 66'd0 : {2'd1, 64'd0};
        if (u.c == C_INF) return sat ? {2'd0, u.s ? mn : mx} : {2'd2, 64'd0};
        if (u.c == C_ZERO || u.e < 0) return 66'd0;
        if (u.e > 14'sd64) return sat ? {2'd0, u.s ? mn : mx} : {2'd2, 64'd0};
        if (u.e <= 14'sd52) mag = 65'({12'd0, u.m} >> (6'd52 - 6'(u.e)));
        else                mag = 65'({12'd0, u.m}) << (7'(u.e) - 7'd52);
        if (!sgn) lim = u.s ? 65'd0 : {1'b0, mx};
        else      lim = u.s ? {1'b0, mx} + 65'd1 : {1'b0, mx};
        if (mag > lim) return sat ? {2'd0, u.s ? mn : mx} : {2'd2, 64'd0};
        v = u.s ? 64'(~mag + 65'd1) : mag[63:0];
        return {2'd0, w64 ? v : {32'd0, v[31:0]}};
    endfunction

    /* verilator lint_on UNUSEDSIGNAL */
    // ---------------------------------------------------------------- the machine
    always_ff @(posedge clk) begin
        done <= 0;
        if (!rst_n) begin
            st <= S_IDLE;
            trap <= '0;
        end else case (st)
            S_IDLE: if (start) begin
                r_cv <= cv; r_ix <= op[4:0]; r_a <= a; r_b <= b; trap <= '0;
                // the operands' format: FLT op bit 5; FCV by index
                if (!cv) r_w <= op[5];
                else case (op[4:0])
                    5'd2, 5'd3, 5'd6, 5'd7, 5'd12, 5'd20, 5'd21, 5'd24, 5'd25: r_w <= 1;
                    default: r_w <= 0;
                endcase
                st <= S_UNPK;
            end
            S_UNPK: begin
                ua <= unpack(r_a, r_w);
                ub <= unpack(r_b, r_w);
                st <= S_EXEC;
            end
            S_EXEC: begin
                st <= S_DONE;
                if (!r_cv) begin
                    logic w, sb, sa_;
                    w = r_w;
                    sa_ = ua.s;
                    sb = ub.s ^ (r_ix == 5'd8);       // sub: b with its sign flipped
                    case (r_ix)
                        5'd0: y <= w ? {1'b0, r_a[62:0]} : {33'd0, r_a[30:0]};
                        5'd1: y <= w ? {~r_a[63], r_a[62:0]} : {32'd0, ~r_a[31], r_a[30:0]};
                        5'd13: y <= w ? {r_b[63], r_a[62:0]} : {32'd0, r_b[31], r_a[30:0]};
                        5'd2, 5'd3, 5'd4, 5'd5:
                            if (ua.c == C_NAN) y <= nan_of(w);
                            else if (ua.c != C_FIN) y <= w ? r_a : {32'd0, r_a[31:0]};
                            else y <= f_round(r_a, ua, w, (r_ix == 5'd2) ? 2'd0 :
                                              (r_ix == 5'd3) ? 2'd1 : (r_ix == 5'd4) ? 2'd2 : 2'd3);
                        5'd11, 5'd12: begin           // min, max
                            logic lt;
                            lt = f_lt(r_a, r_b, w);
                            if (ua.c == C_NAN || ub.c == C_NAN) y <= nan_of(w);
                            else if (ua.c == C_ZERO && ub.c == C_ZERO)
                                y <= zero_of(w, (r_ix == 5'd11) ? (ua.s | ub.s) : (ua.s & ub.s));
                            else if ((r_ix == 5'd11) == lt) y <= w ? r_a : {32'd0, r_a[31:0]};
                            else y <= w ? r_b : {32'd0, r_b[31:0]};
                        end
                        5'd14, 5'd15, 5'd16, 5'd17, 5'd18, 5'd19: begin
                            logic n, eq, lt, gt, r;
                            n  = ua.c == C_NAN || ub.c == C_NAN;
                            eq = f_eq(r_a, r_b, w);
                            lt = f_lt(r_a, r_b, w);
                            gt = f_lt(r_b, r_a, w);
                            case (r_ix)
                                5'd14: r = !n && eq;
                                5'd15: r = n || !eq;
                                5'd16: r = !n && lt;
                                5'd17: r = !n && gt;
                                5'd18: r = !n && (lt || eq);
                                default: r = !n && (gt || eq);
                            endcase
                            y <= {63'd0, r};
                        end
                        5'd7, 5'd8: begin             // add, sub
                            if (ua.c == C_NAN || ub.c == C_NAN) y <= nan_of(w);
                            else if (ua.c == C_INF && ub.c == C_INF)
                                y <= (sa_ != sb) ? nan_of(w) : inf_of(w, sa_);
                            else if (ua.c == C_INF) y <= inf_of(w, sa_);
                            else if (ub.c == C_INF) y <= inf_of(w, sb);
                            else if (ua.c == C_ZERO && ub.c == C_ZERO) y <= zero_of(w, sa_ & sb);
                            else if (ua.c == C_ZERO)
                                y <= w ? {sb, r_b[62:0]} : {32'd0, sb, r_b[30:0]};
                            else if (ub.c == C_ZERO) y <= w ? r_a : {32'd0, r_a[31:0]};
                            else begin
                                logic big;
                                big = (ua.e > ub.e) || (ua.e == ub.e && ua.m >= ub.m);
                                rs     <= big ? sa_ : sb;
                                re     <= big ? ua.e : ub.e;
                                ad_x   <= {1'b0, big ? ua.m : ub.m, 12'd0};
                                ad_ym  <= big ? ub.m : ua.m;
                                ad_d   <= 14'(big ? ua.e - ub.e : ub.e - ua.e);
                                ad_sub <= sa_ != sb;
                                rw     <= w;
                                st     <= S_ADD2;
                            end
                        end
                        5'd9: begin                   // mul
                            if (ua.c == C_NAN || ub.c == C_NAN) y <= nan_of(w);
                            else if ((ua.c == C_INF && ub.c == C_ZERO) ||
                                     (ua.c == C_ZERO && ub.c == C_INF)) y <= nan_of(w);
                            else if (ua.c == C_INF || ub.c == C_INF) y <= inf_of(w, ua.s ^ ub.s);
                            else if (ua.c == C_ZERO || ub.c == C_ZERO) y <= zero_of(w, ua.s ^ ub.s);
                            else begin
                                fm_a <= ua.m; fm_b <= ub.m;
                                rs <= ua.s ^ ub.s; re <= ua.e + ub.e; rw <= w;
                                cnt <= 3'd3;
                                st <= S_MUL;
                            end
                        end
                        5'd10: begin                  // div
                            if (ua.c == C_NAN || ub.c == C_NAN) y <= nan_of(w);
                            else if ((ua.c == C_INF && ub.c == C_INF) ||
                                     (ua.c == C_ZERO && ub.c == C_ZERO)) y <= nan_of(w);
                            else if (ua.c == C_INF || ub.c == C_ZERO) y <= inf_of(w, ua.s ^ ub.s);
                            else if (ua.c == C_ZERO || ub.c == C_INF) y <= zero_of(w, ua.s ^ ub.s);
                            else begin
                                logic lo;
                                lo = ua.m < ub.m;
                                dv_r <= lo ? {1'b0, ua.m, 1'b0} : {2'b0, ua.m};
                                dv_y <= ub.m;
                                qt <= '0;
                                rs <= ua.s ^ ub.s;
                                re <= ua.e - ub.e - (lo ? 14'sd1 : 14'sd0);
                                rw <= w;
                                it <= 7'd64;
                                st <= S_DIV;
                            end
                        end
                        5'd6: begin                   // sqrt
                            if (ua.c == C_NAN || (ua.s && ua.c != C_ZERO)) y <= nan_of(w);
                            else if (ua.c != C_FIN) y <= w ? r_a : {32'd0, r_a[31:0]};
                            else begin
                                logic odd;
                                odd = ua.e[0];
                                // root = isqrt(m << 74): sqrt(m / 2^52) with 63 fraction bits
                                sq_d <= odd ? {ua.m, 75'd0} : {1'b0, ua.m, 74'd0};
                                sq_r <= '0;
                                qt <= '0;
                                rs <= 0;
                                re <= (ua.e - (odd ? 14'sd1 : 14'sd0)) >>> 1;
                                rw <= w;
                                it <= 7'd64;
                                st <= S_SQRT;
                            end
                        end
                        default: y <= '0;
                    endcase
                end else begin
                    // FCV
                    if (r_ix <= 5'd7 || r_ix >= 5'd18) begin
                        logic [65:0] t;
                        t = f_toint(ua, r_ix);
                        y <= t[63:0];
                        trap <= t[65:64];
                    end else if (r_ix == 5'd12 || r_ix == 5'd17) begin   // demote, promote
                        logic w2;
                        w2 = r_ix == 5'd17;
                        if (ua.c == C_NAN) y <= nan_of(w2);
                        else if (ua.c == C_INF) y <= inf_of(w2, ua.s);
                        else if (ua.c == C_ZERO) y <= zero_of(w2, ua.s);
                        else begin
                            rs <= ua.s; re <= ua.e; rm <= {ua.m, 11'd0}; rst <= 0; rw <= w2;
                            st <= S_RND1;
                        end
                    end else begin                    // integer to float
                        logic        to64, i64, sgn, neg;
                        logic [63:0] v, mg;
                        logic [6:0]  lz;
                        to64 = r_ix >= 5'd13;
                        i64  = to64 ? (r_ix >= 5'd15) : (r_ix >= 5'd10);
                        sgn  = to64 ? (r_ix == 5'd13 || r_ix == 5'd15) : (r_ix == 5'd8 || r_ix == 5'd10);
                        v    = i64 ? r_a : {32'd0, r_a[31:0]};
                        neg  = sgn && (i64 ? v[63] : v[31]);
                        mg   = neg ? (i64 ? ~v + 1 : {32'd0, ~v[31:0] + 32'd1}) : v;
                        if (mg == 0) y <= '0;
                        else begin
                            lz = lzc64(mg);
                            rs <= neg; re <= 14'(7'd63 - lz); rm <= mg << lz; rst <= 0;
                            rw <= to64;
                            st <= S_RND1;
                        end
                    end
                end
            end
            S_ADD2: begin
                logic [65:0] yy, lost;
                logic        jam;
                yy = {1'b0, ad_ym, 12'd0};
                if (ad_d >= 14'd66) begin
                    lost = yy; yy = '0;
                end else begin
                    lost = yy & ((66'd1 << ad_d) - 66'd1);
                    yy = yy >> ad_d;
                end
                jam = lost != 0;
                ad_s <= ad_sub ? ad_x - (yy | 66'(jam)) : ad_x + (yy | 66'(jam));
                st <= S_ADD3;
            end
            S_ADD3: begin
                if (ad_s == 0) begin
                    y <= zero_of(rw, 0);              // exact cancellation: +0
                    st <= S_DONE;
                end else begin
                    logic [6:0]  lz;
                    logic [65:0] n;
                    lz = (ad_s[65:2] != 0) ? lzc64(ad_s[65:2]) : 7'd64 + lzc64({ad_s[1:0], 62'd0});
                    n  = ad_s << lz;
                    rm  <= n[65:2];
                    rst <= n[1:0] != 0;
                    re  <= re + 14'sd1 - 14'(lz);
                    st  <= S_RND1;
                end
            end
            S_MUL: begin
                if (cnt != 0) cnt <= cnt - 1'b1;
                else begin
                    if (fm_p2[105]) begin
                        re <= re + 14'sd1; rm <= fm_p2[105:42]; rst <= fm_p2[41:0] != 0;
                    end else begin
                        rm <= fm_p2[104:41]; rst <= fm_p2[40:0] != 0;
                    end
                    st <= S_RND1;
                end
            end
            S_DIV: begin
                if (it != 0) begin
                    logic        bit_;
                    logic [54:0] r2;
                    bit_ = dv_r >= {2'b0, dv_y};
                    r2 = bit_ ? dv_r - {2'b0, dv_y} : dv_r;
                    dv_r <= r2 << 1;
                    qt <= {qt[62:0], bit_};
                    it <= it - 1'b1;
                end else begin
                    rm <= qt; rst <= dv_r != 0;
                    st <= S_RND1;
                end
            end
            S_SQRT: begin
                if (it != 0) begin
                    logic [65:0] r2, trial;
                    r2 = {sq_r[63:0], sq_d[127:126]};
                    trial = {qt, 2'b01};
                    if (r2 >= trial) begin
                        sq_r <= r2 - trial; qt <= {qt[62:0], 1'b1};
                    end else begin
                        sq_r <= r2; qt <= {qt[62:0], 1'b0};
                    end
                    sq_d <= sq_d << 2;
                    it <= it - 1'b1;
                end else begin
                    rm <= qt; rst <= sq_r != 0;
                    st <= S_RND1;
                end
            end
            S_RND1: begin                             // denormalise, split at the precision
                logic signed [13:0] emin, ee;
                logic [63:0]        m2;
                logic               s2;
                emin = rw ? -14'sd1022 : -14'sd126;
                m2 = rm; s2 = rst; ee = re;
                if (re < emin) begin
                    logic [13:0]  sh;
                    logic [127:0] z;
                    sh = 14'(emin - re);
                    ee = emin;
                    if (sh >= 14'd66) begin
                        s2 = rst || rm != 0; m2 = '0;
                    end else begin
                        z  = {rm, 64'd0} >> sh;
                        m2 = z[127:64];
                        s2 = rst || z[63:0] != 0;
                    end
                end
                if (rw) begin
                    k_kept <= m2[63:11]; k_g <= m2[10]; k_st <= s2 || m2[9:0] != 0;
                end else begin
                    k_kept <= {29'd0, m2[63:40]}; k_g <= m2[39]; k_st <= s2 || m2[38:0] != 0;
                end
                k_e <= ee; k_s <= rs; k_w <= rw;
                st <= S_RND2;
            end
            S_RND2: begin                             // round to nearest even, pack
                logic [53:0]        kk;
                logic signed [13:0] ee;
                logic               inc;
                inc = k_g && (k_st || k_kept[0]);
                kk = {1'b0, k_kept} + 54'(inc);
                ee = k_e;
                if (k_w) begin
                    if (kk[53]) begin kk = kk >> 1; ee = ee + 14'sd1; end
                    if (kk[52] && ee > 14'sd1023) y <= inf_of(1, k_s);
                    else y <= {k_s, kk[52] ? 11'(ee + 14'sd1023) : 11'd0, kk[51:0]};
                end else begin
                    if (kk[24]) begin kk = kk >> 1; ee = ee + 14'sd1; end
                    if (kk[23] && ee > 14'sd127) y <= inf_of(0, k_s);
                    else y <= {32'd0, k_s, kk[23] ? 8'(ee + 14'sd127) : 8'd0, kk[22:0]};
                end
                st <= S_DONE;
            end
            S_DONE: begin
                done <= 1;
                st <= S_IDLE;
            end
            default: st <= S_IDLE;
        endcase
    end
endmodule
