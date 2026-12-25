// wpu_fpu: the core's float unit (D-064). IEEE 754 binary32 and binary64, round to
// nearest even, subnormals, the Wasm rules (canonical NaN results; abs, neg and
// copysign keep the bits). Results round straight to their format, so f32 never
// rounds twice. The reference is sw/wpu/flt.py; tests/rtl/test_fpu.py compares them.
//
// One operation at a time: `start` with the operation, then `done` for one cycle
// with `y` (f32 and i32 results zero-extended) and `trap` (1: NaN to integer,
// 2: integer overflow). All operations share one shifter, one leading-zero count, one
// adder and one comparator, a step a cycle:
//   compare magnitudes -> unpack -> dispatch ->
//     add:       align the smaller, add
//     mul:       4 cycles of DSPs (a subnormal operand is normalised first)
//     div, sqrt: one bit a cycle, by subtraction
//     to an integral float or an integer: shift the fraction out, round or negate
//     from an integer: take the magnitude
//   -> count zeros -> shift (normalise, or denormalise) -> round and pack
//
// The working value is m * 2^(e - 62), with `st` for non-zero bits lost below m.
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
    typedef enum logic [3:0] {
        S_IDLE, S_UNPK, S_EXEC, S_ALIGN, S_ADD, S_MUL, S_ITER, S_QEND, S_LZ, S_SHIFT, S_RND, S_INT
    } st_t;
    st_t state;

    // ---------------------------------------------------------------- the operation
    logic       r_cv, r_w;          // r_w: the operands are 64 bits wide
    logic [4:0] ix;
    logic       src_w;              // of the operation at the inputs
    always_comb
        if (!cv) src_w = op[5];
        else case (op[4:0])
            5'd2, 5'd3, 5'd6, 5'd7, 5'd10, 5'd11, 5'd12, 5'd15, 5'd16, 5'd20, 5'd21, 5'd24, 5'd25: src_w = 1;
            default: src_w = 0;
        endcase

    logic is_add, is_mul, is_div, is_sqrt, is_rnd, is_toint, is_fromint, is_resize, unary, wd;
    assign is_add     = !r_cv && (ix == 5'd7 || ix == 5'd8);
    assign is_mul     = !r_cv && ix == 5'd9;
    assign is_div     = !r_cv && ix == 5'd10;
    assign is_sqrt    = !r_cv && ix == 5'd6;
    assign is_rnd     = !r_cv && ix[4:2] <= 3'd1 && ix[2:0] >= 3'd2 && ix[2:0] <= 3'd5;
    assign is_toint   = r_cv && (ix <= 5'd7 || ix >= 5'd18);
    assign is_resize  = r_cv && (ix == 5'd12 || ix == 5'd17);
    assign is_fromint = r_cv && !is_toint && !is_resize;
    assign unary      = r_cv || is_sqrt || is_rnd;
    assign wd         = r_cv ? ix >= 5'd13 : r_w;             // the result's format, if a float
    // to an integer: its width, signedness, saturation
    logic [2:0] ti;
    logic       ti_sat, ti_64, ti_sg, fi_sg;
    assign ti_sat = ix >= 5'd18;
    assign ti     = ti_sat ? 3'(ix - 5'd18) : ix[2:0];
    assign ti_64  = ti[2];
    assign ti_sg  = !ti[0];
    assign fi_sg  = ix == 5'd8 || ix == 5'd10 || ix == 5'd13 || ix == 5'd15;

    // ---------------------------------------------------------------- operands
    logic [63:0] ra, rb;            // zero-extended
    logic        lt_mag, eq_mag;    // |a| < |b|, |a| == |b|, as integers
    logic        sa, sb;
    assign sa = r_w ? ra[63] : ra[31];
    assign sb = r_w ? rb[63] : rb[31];

    logic [10:0] xa, xb;            // exponent fields
    logic        fza, fzb;          // fraction is zero
    assign xa  = r_w ? ra[62:52] : {3'd0, ra[30:23]};
    assign xb  = r_w ? rb[62:52] : {3'd0, rb[30:23]};
    assign fza = ra[22:0] == 0 && (!r_w || ra[51:23] == 0);
    assign fzb = rb[22:0] == 0 && (!r_w || rb[51:23] == 0);
    logic ona, onb;                 // exponent field all ones
    assign ona = &xa[7:0] && (!r_w || &xa[10:8]);
    assign onb = &xb[7:0] && (!r_w || &xb[10:8]);

    logic a_nan, a_inf, a_zero, b_nan, b_inf, b_zero;

    // m takes the smaller operand of an addition, the divisor, the subnormal factor
    logic        pick_a;            // m <- a, n <- b (else the other way round)
    logic [63:0] pm, pn;
    logic [10:0] xm, xn;
    assign pick_a = unary || (is_add && lt_mag) || (is_mul && xa == 0);
    assign pm = pick_a ? ra : rb;
    assign pn = pick_a ? rb : ra;
    assign xm = pick_a ? xa : xb;
    assign xn = pick_a ? xb : xa;

    function automatic logic signed [13:0] unbias(input logic [10:0] x, input logic w);
        return $signed({3'd0, x[10:1], x[0] | (x == 0)}) - (w ? 14'sd1023 : 14'sd127);
    endfunction

    // ---------------------------------------------------------------- working registers
    logic [63:0]        m, n;
    logic signed [13:0] em, en, e;
    logic               st, s, msub;
    logic [53:0]        q;
    logic               led;        // q has its leading 1
    logic [5:0]         cnt;

    // the shifter: {m, 64 zeros} >> sh, sh = 0..128: left by 64 - sh or right by sh - 64
    logic [7:0]   sh;
    logic [63:0]  sh_y;
    logic         sh_st;
    always_comb begin
        logic [126:0] z6;
        logic [94:0]  z5;
        logic [78:0]  z4;
        logic [70:0]  z3;
        logic [66:0]  z2;
        logic [64:0]  z1;
        z6 = sh[6] ? {63'd0, m} : {m[62:0], 64'd0};
        z5 = sh[5] ? z6[126:32] : z6[94:0];
        z4 = sh[4] ? z5[94:16] : z5[78:0];
        z3 = sh[3] ? z4[78:8] : z4[70:0];
        z2 = sh[2] ? z3[70:4] : z3[66:0];
        z1 = sh[1] ? z2[66:2] : z2[64:0];
        sh_y  = sh[7] ? 64'd0 : sh[0] ? z1[64:1] : z1[63:0];
        sh_st = sh[7] ? m != 0 : (sh[5] && z6[31:0] != 0) || (sh[4] && z5[15:0] != 0) ||
                (sh[3] && z4[7:0] != 0) || (sh[2] && z3[3:0] != 0) || (sh[1] && z2[1:0] != 0) ||
                (sh[0] && z1[0]);
    end

    // leading zeros of m (64: none set)
    logic [5:0] lz;
    logic       mz;
    always_comb begin
        logic [63:0] t;
        t = m;
        lz[5] = t[63:32] == 0; if (lz[5]) t = t << 32;
        lz[4] = t[63:48] == 0; if (lz[4]) t = t << 16;
        lz[3] = t[63:56] == 0; if (lz[3]) t = t << 8;
        lz[2] = t[63:60] == 0; if (lz[2]) t = t << 4;
        lz[1] = t[63:62] == 0; if (lz[1]) t = t << 2;
        lz[0] = !t[63];
        mz = !t[63] && !t[62];
    end

    // the adder: n + m, n - m (less the lost bits), n - {q, 01} for a square root
    logic        ad_sub, ad_cin, ad_inc;
    logic [63:0] ad_b;
    logic [64:0] ad_y;
    always_comb begin
        case (ix[1:0])                                        // to an integral value
            2'd2:    ad_inc = !s && (m[0] || st);             // ceil
            2'd3:    ad_inc = s && (m[0] || st);              // floor
            2'd0:    ad_inc = 0;                              // trunc
            default: ad_inc = m[0] && (st || m[1]);           // nearest
        endcase
        ad_inc = ad_inc && is_rnd;
        ad_b   = is_sqrt ? {8'd0, q, 2'b01} : {m[63:1], is_rnd ? ad_inc : m[0]};
        ad_sub = is_div || is_sqrt || (is_add ? sa ^ sb ^ (ix == 5'd8) : (is_toint || is_fromint) && s);
        ad_cin = ad_sub ? !(is_add && st) : ad_inc;
        ad_y   = {1'b0, n} + {1'b0, ad_sub ? ~ad_b : ad_b} + 65'(ad_cin);
    end
    logic [63:0] rem;               // div, sqrt: what is left
    assign rem = ad_y[64] ? ad_y[63:0] : n;

    // mul: 53 x 53 on DSPs, registered in and out
    logic [52:0]  fm_a, fm_b;
    logic [105:0] fm_p0, fm_p1, fm_p2;
    always_ff @(posedge clk) begin
        fm_a  <= m[62:10];
        fm_b  <= n[62:10];
        fm_p0 <= fm_a * fm_b;
        fm_p1 <= fm_p0;
        fm_p2 <= fm_p1;
    end

    // ---------------------------------------------------------------- dispatch
    typedef enum logic [2:0] { R_A, R_B, R_ZERO, R_INF, R_NAN, R_BOOL, R_RUN } res_t;
    res_t        rk;
    logic        rs;
    logic        f_bool;
    always_comb begin
        logic sbx, bz, lt, eq, nan2;
        sbx  = sb ^ (ix == 5'd8);                             // sub: b with its sign flipped
        bz   = a_zero && b_zero;
        nan2 = a_nan || b_nan;
        eq   = bz || (eq_mag && sa == sb);
        lt   = !bz && ((sa != sb) ? sa : sa ? !lt_mag && !eq_mag : lt_mag);
        rk = R_RUN; rs = sa; f_bool = 0;
        if (r_cv) begin
            if (is_resize) begin
                if (a_nan) rk = R_NAN;
                else if (a_inf) rk = R_INF;
                else if (a_zero) rk = R_ZERO;
            end
        end else case (ix)
            5'd0: begin rk = R_A; rs = 0; end
            5'd1: begin rk = R_A; rs = !sa; end
            5'd13: begin rk = R_A; rs = sb; end
            5'd2, 5'd3, 5'd4, 5'd5:
                if (a_nan) rk = R_NAN;
                else if (a_inf || a_zero || em > 14'sd61) rk = R_A;
            5'd6:
                if (a_nan || (sa && !a_zero)) rk = R_NAN;
                else if (a_inf || a_zero) rk = R_A;
            5'd7, 5'd8: begin
                rs = sa;
                if (nan2 || (a_inf && b_inf && sa != sbx)) rk = R_NAN;
                else if (a_inf) rk = R_A;
                else if (b_inf) begin rk = R_B; rs = sbx; end
                else if (bz) begin rk = R_ZERO; rs = sa && sbx; end
                else if (a_zero) begin rk = R_B; rs = sbx; end
                else if (b_zero) rk = R_A;
                else rs = lt_mag ? sbx : sa;
            end
            5'd9: begin
                rs = sa ^ sb;
                if (nan2 || (a_inf && b_zero) || (a_zero && b_inf)) rk = R_NAN;
                else if (a_inf || b_inf) rk = R_INF;
                else if (a_zero || b_zero) rk = R_ZERO;
            end
            5'd10: begin
                rs = sa ^ sb;
                if (nan2 || (a_inf && b_inf) || bz) rk = R_NAN;
                else if (a_inf || b_zero) rk = R_INF;
                else if (a_zero || b_inf) rk = R_ZERO;
            end
            5'd11, 5'd12:                                     // min, max
                if (nan2) rk = R_NAN;
                else if (bz) begin rk = R_ZERO; rs = ix[0] ? sa || sb : sa && sb; end
                else if (ix[0] == lt) rk = R_A;
                else begin rk = R_B; rs = sb; end
            default: begin
                rk = R_BOOL;
                case (ix)
                    5'd14:   f_bool = !nan2 && eq;
                    5'd15:   f_bool = nan2 || !eq;
                    5'd16:   f_bool = !nan2 && lt;
                    5'd17:   f_bool = !nan2 && !lt && !eq;
                    5'd18:   f_bool = !nan2 && (lt || eq);
                    default: f_bool = !nan2 && !lt;
                endcase
            end
        endcase
    end

    // exponents: n's with m's added (mul) or taken away
    logic signed [13:0] ex;
    assign ex = (is_mul || is_resize) ? en + em : en - em;

    // round and pack: the exponent field and the fraction, plus one in the last place;
    // a carry out of the fraction is the next exponent, up to infinity
    logic signed [13:0] room, left; // field - 1 if m is shifted to have bit 63 set; after counting
    logic               r_mz, r_pre;
    logic [5:0]         r_lz;
    logic [10:0]        fld;
    logic               ovf;
    logic [62:0]        pk;
    always_comb begin
        logic [51:0] f;
        logic        g, sk;
        f  = wd ? m[62:11] : {29'd0, m[62:40]};
        g  = wd ? m[10] : m[39];
        sk = st || (wd ? m[9:0] != 0 : m[38:0] != 0);
        if (ovf) f = '0;
        pk = (wd ? {fld, f} : {32'd0, fld[7:0], f[22:0]}) + 63'(g && (sk || f[0]) && !ovf);
    end

    // integer result out of range
    logic big, i_ovf;
    always_comb begin
        logic lo;
        lo = ti_64 ? m[62:0] != 0 : m[30:0] != 0;
        i_ovf = big || (!ti_64 && m[63:32] != 0) ||
                (ti_sg ? (ti_64 ? m[63] : m[31]) && !(s && !lo) : s && (lo || (ti_64 ? m[63] : m[31])));
    end

    // ---------------------------------------------------------------- the machine
    always_ff @(posedge clk) begin
        done <= 0;
        room <= e + (wd ? 14'sd1023 : 14'sd127) +
                ((is_div || is_sqrt) ? (wd ? 14'sd9 : 14'sd38) + 14'(is_sqrt) : 14'sd0);
        case (state)
            S_IDLE: if (start) begin
                r_cv <= cv; ix <= op[4:0]; r_w <= src_w; trap <= '0;
                ra <= {src_w ? a[63:32] : 32'd0, a[31:0]};
                rb <= {src_w ? b[63:32] : 32'd0, b[31:0]};
                lt_mag <= {src_w ? a[62:31] : 32'd0, a[30:0]} < {src_w ? b[62:31] : 32'd0, b[30:0]};
                eq_mag <= {src_w ? a[62:31] : 32'd0, a[30:0]} == {src_w ? b[62:31] : 32'd0, b[30:0]};
                state <= S_UNPK;
            end
            S_UNPK: begin
                a_nan <= ona && !fza; a_inf <= ona && fza; a_zero <= xa == 0 && fza;
                b_nan <= onb && !fzb; b_inf <= onb && fzb; b_zero <= xb == 0 && fzb;
                if (is_fromint) m <= {r_w ? ra[63:32] : {32{fi_sg && ra[31]}}, ra[31:0]};
                else            m <= {1'b0, xm != 0, r_w ? pm[51:0] : {pm[22:0], 29'd0}, 10'd0};
                n    <= unary ? 64'd0 : {1'b0, xn != 0, r_w ? pn[51:0] : {pn[22:0], 29'd0}, 10'd0};
                em   <= unbias(xm, r_w);
                en   <= !unary ? unbias(xn, r_w) : is_rnd ? 14'sd61 : is_resize ? 14'sd0 : 14'sd62;
                msub <= xm == 0;
                st <= 0; q <= '0; led <= 0; r_pre <= 0;
                state <= S_EXEC;
            end
            S_EXEC: begin
                s   <= is_fromint ? fi_sg && sa : rs;
                big <= a_inf || em > 14'sd63;
                e   <= is_sqrt ? em >>> 1 : (is_mul || is_div || is_resize) ? ex : en;
                sh  <= ex >= 14'sd64 ? 8'd128 : ex[7:0] + 8'd64;
                cnt <= is_mul ? 6'd3 : r_w ? 6'd53 : 6'd24;
                case (rk)
                    R_BOOL: y <= {63'd0, f_bool};
                    default: begin
                        logic [62:0] v;
                        case (rk)
                            R_A:     v = r_w ? ra[62:0] : {32'd0, ra[30:0]};
                            R_B:     v = r_w ? rb[62:0] : {32'd0, rb[30:0]};
                            R_INF:   v = wd ? {11'h7FF, 52'd0} : {32'd0, 8'hFF, 23'd0};
                            R_NAN:   v = wd ? {12'hFFF, 51'd0} : {32'd0, 9'h1FF, 22'd0};
                            default: v = '0;
                        endcase
                        y <= {wd && rs && rk != R_NAN, v[62:32], v[31] || (!wd && rs && rk != R_NAN), v[30:0]};
                    end
                endcase
                if (rk != R_RUN) begin
                    done <= 1; state <= S_IDLE;
                end else if (is_toint && a_nan) begin
                    y <= '0; trap <= {1'b0, !ti_sat}; done <= 1; state <= S_IDLE;
                end else if (msub && (is_mul || is_div || is_sqrt)) begin
                    r_pre <= 1; state <= S_LZ;                // normalise it first
                end else if (is_mul) state <= S_MUL;
                else if (is_div || is_sqrt) begin
                    if (is_sqrt && em[0]) m <= m << 1;
                    state <= S_ITER;
                end else if (is_add || is_rnd || is_toint) state <= S_ALIGN;
                else state <= S_ADD;
            end
            S_ALIGN: begin
                m <= sh_y; st <= sh_st;
                state <= S_ADD;
            end
            S_ADD: begin
                m <= ad_y[63:0];
                big <= i_ovf;
                state <= is_toint ? S_INT : S_LZ;
            end
            S_INT: begin
                if (!big) y <= {ti_64 ? m[63:32] : 32'd0, m[31:0]};
                else if (!ti_sat) begin y <= '0; trap <= 2'd2; end
                else begin                                    // largest, or smallest if negative
                    y <= {{32{ti_64 && !s}}, {32{!s}}};
                    if (ti_sg) begin
                        if (ti_64) y[63] <= s; else y[31] <= s;
                    end
                end
                done <= 1; state <= S_IDLE;
            end
            S_MUL: begin
                cnt <= cnt - 1'b1;
                if (cnt == 0) begin
                    m <= fm_p2[105:42]; st <= fm_p2[41:0] != 0;
                    state <= S_LZ;
                end
            end
            S_ITER: begin                                     // counted from q's leading 1
                q   <= {q[52:0], ad_y[64]};
                led <= led || ad_y[64];
                n   <= is_sqrt ? {rem[61:0], m[63:62]} : {rem[62:0], 1'b0};
                if (is_sqrt) m <= m << 2;
                if (led || ad_y[64]) begin
                    cnt <= cnt - 1'b1;
                    if (cnt == 0) state <= S_QEND;
                end else e <= e - 14'sd1;
            end
            S_QEND: begin
                m <= {10'd0, q}; st <= n != 0;
                state <= S_LZ;
            end
            S_LZ: begin
                r_lz <= lz; r_mz <= mz;
                left <= room - 14'(lz);
                if (r_pre) sh <= 8'd65 - 8'(lz);
                else if (room >= $signed(14'(lz))) sh <= 8'd64 - 8'(lz);
                else sh <= room <= -14'sd64 ? 8'd128 : 8'd64 - room[7:0];
                state <= S_SHIFT;
            end
            S_SHIFT: begin
                m <= sh_y; st <= st || sh_st;
                fld <= (left < 0 || r_mz) ? 11'd0 : left >= (wd ? 14'sd2046 : 14'sd254) ? 11'h7FF : 11'(left + 14'sd1);
                ovf <= !r_mz && left >= (wd ? 14'sd2046 : 14'sd254);
                if (r_pre) begin em <= em - 14'(r_lz) + 14'sd1; msub <= 0; r_pre <= 0; st <= 0; state <= S_EXEC; end
                else state <= S_RND;
            end
            S_RND: begin
                y <= {1'b0, pk};
                y[wd ? 63 : 31] <= s && !(is_add && r_mz);    // exact cancellation: +0
                done <= 1; state <= S_IDLE;
            end
            default: state <= S_IDLE;
        endcase
        if (!rst_n) begin
            state <= S_IDLE; done <= 0; trap <= '0;
        end
    end
endmodule
