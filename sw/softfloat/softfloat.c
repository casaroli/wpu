/* Software floats for a core without the float unit (D-108).
 *
 * Every Wasm float operation on bit patterns, in integer code only: round to nearest
 * even, subnormals, the canonical NaN for every arithmetic result, as wpu_fpu and
 * sw/wpu/flt.py. No memory, no tables, no calls: each function stands alone, and the
 * converter copies the ones a program uses into its image. An export's name is the
 * operation's Wasm opcode (op_a0: f64.add; op_1xx: 0xFC xx).
 *
 * build.sh makes sw/wpu/softfloat.wasm; check.c compares with the host's own floats. */
#include <stdint.h>

typedef uint64_t u64;
typedef int64_t  i64;
typedef uint32_t u32;
typedef int32_t  i32;
#define IN static inline __attribute__((always_inline))

#ifdef __wasm__
/* the converter turns these two into traps */
__attribute__((import_module("trap"), import_name("nan"), noreturn)) void trap_nan(void);
__attribute__((import_module("trap"), import_name("overflow"), noreturn)) void trap_overflow(void);
#define EXPORT(op) __attribute__((export_name("op_" #op)))
#else
void trap_nan(void);
void trap_overflow(void);
#define EXPORT(op)
#endif

/* A format is its number of fraction bits P (52 or 23); a value sits in the low bits
 * of a u64. These all fold to constants. */
#define BITS(P)  ((P) == 52 ? 64 : 32)
#define EMAX(P)  ((P) == 52 ? 2047 : 255)
#define BIAS(P)  (EMAX(P) >> 1)
#define SIGN(P)  ((u64)1 << (BITS(P) - 1))
#define FRAC(P)  (((u64)1 << (P)) - 1)
#define INF(P)   ((u64)EMAX(P) << (P))
#define CNAN(P)  (INF(P) | (u64)1 << ((P) - 1))
#define MAG(x, P) ((x) & (SIGN(P) - 1))
#define ISNAN(x, P) (MAG(x, P) > INF(P))

/* x >> n, n >= 0, with the bits shifted out or'ed into bit 0 */
IN u64 sticky(u64 x, int n) {
    return n > 63 ? x != 0 : x >> n | (x << 1 << (63 - n) != 0);
}

/* Round and pack: the value is m * 2^(e - BIAS - 62), m's leading 1 at bit 62 (lower
 * only with e = 1, exact: a subnormal sum), its lowest bit sticky; s: the sign, in place. */
IN u64 pack(u64 s, int e, u64 m, int P) {
    const int    g = 62 - P;
    const u64 half = (u64)1 << (g - 1);
    if (e < 1) {
        m = sticky(m, 1 - e);
        e = 1;
    } else if (e >= EMAX(P))
        return s | INF(P);
    u64 r = (m + half) >> g;
    r &= ~(u64)((m & (2 * half - 1)) == half);
    /* the leading 1 counts one in the exponent, and so does a carry out */
    return s | (((u64)(e - 1) << P) + r);
}

IN u64 add(u64 a, u64 b, int P) {
    if (MAG(a, P) < MAG(b, P)) { u64 t = a; a = b; b = t; }     /* |a| >= |b|, a NaN first */
    u64 s = a & SIGN(P);
    int ea = MAG(a, P) >> P, eb = MAG(b, P) >> P;
    u64 ma = a & FRAC(P), mb = b & FRAC(P);
    int sub = ((a ^ b) & SIGN(P)) != 0;
    if (ea == EMAX(P))
        return ma || (eb == ea && sub) ? CNAN(P) : a;
    if (ea) ma |= (u64)1 << P; else ea = 1;
    if (eb) mb |= (u64)1 << P; else eb = 1;
    ma <<= 61 - P;                                              /* leading 1 at bit 61 */
    mb = sticky(mb << (61 - P), ea - eb);
    if (!sub) {
        ma += mb;
        if (ma >> 62) ea++; else ma <<= 1;
        return pack(s, ea, ma, P);
    }
    ma -= mb;
    if (!ma) return 0;
    int k = __builtin_clzll(ma) - 1;
    return pack(s, ea + 1 - k, ma << k, P);
}

/* a finite, non-zero magnitude: its significand with the leading 1 at bit P */
IN u64 norm(u64 x, int *e, int P) {
    u64 m = x & FRAC(P);
    *e = x >> P;
    if (*e) return m | (u64)1 << P;
    int k = __builtin_clzll(m) - (63 - P);
    *e = 1 - k;
    return m << k;
}

IN u64 mul(u64 a, u64 b, int P) {
    u64 s = (a ^ b) & SIGN(P);
    int ea, eb;
    a = MAG(a, P); b = MAG(b, P);
    if (a >= INF(P) || b >= INF(P))
        return a > INF(P) || b > INF(P) || !a || !b ? CNAN(P) : s | INF(P);
    if (!a || !b) return s;
    u64 ma = norm(a, &ea, P), mb = norm(b, &eb, P), m;
    int e = ea + eb - BIAS(P) + 1;
    if (P == 52) {                                  /* the high 64 of 128 bits, sticky */
        ma <<= 10; mb <<= 11;
        u64 al = (u32)ma, ah = ma >> 32, bl = (u32)mb, bh = mb >> 32;
        u64 ll = al * bl, lh = al * bh, t = ah * bl + (ll >> 32) + (u32)lh;
        m = ah * bh + (lh >> 32) + (t >> 32);
        m |= ((u32)t | (u32)ll) != 0;
    } else
        m = ma * mb << 15;                          /* 48 bits: exact, to bit 62 or 61 */
    if (!(m >> 62)) { m <<= 1; e--; }
    return pack(s, e, m, P);
}

IN u64 divide(u64 a, u64 b, int P) {
    u64 s = (a ^ b) & SIGN(P);
    int ea, eb;
    a = MAG(a, P); b = MAG(b, P);
    if (a >= INF(P) || b >= INF(P))
        return a > INF(P) || b > INF(P) || a == b ? CNAN(P) : a == INF(P) ? s | a : s;
    if (!b) return a ? s | INF(P) : CNAN(P);
    if (!a) return s;
    u64 ma = norm(a, &ea, P), mb = norm(b, &eb, P), m;
    int e = ea - eb + BIAS(P);
    if (ma < mb) { ma <<= 1; e--; }                 /* the quotient in [1, 2) */
    if (P == 52) {
        /* two digits of 31 bits by the divisor's high 32 bits, each at most 2 too
         * large: ma < 2 mb, so ma << 10 < mb << 11 and the first is below 2^31 + 3 */
        u64 d = mb << 11, dh = d >> 32, dl = (u32)d, r = ma << 9;  /* r < d / 2 */
        u64 q1 = r / dh, t = q1 * dl;
        r = (r - q1 * dh) << 32;
        while (r < t) { q1--; r += d; if (r < d) break; }
        r -= t;
        u64 q0 = r / dh, u = q0 * dl;
        r -= q0 * dh;
        /* (r:0) - u, r possibly above 32 bits only when no correction is due */
        while (r >> 32 == 0 && (r << 32) < u) { q0--; r += dh; u -= dl; }
        m = (q1 << 32) + q0;                        /* leading 1 at bit 62 */
        m |= (r << 32) != u;
    } else {
        u64 n = ma << 39;
        u64 q = n / mb;                             /* leading 1 at bit 39 */
        m = q << 23 | (q * mb != n);
    }
    return pack(s, e, m, P);
}

IN u64 root(u64 a, int P) {
    int e;
    if (ISNAN(a, P)) return CNAN(P);
    if (!MAG(a, P)) return a;
    if (a & SIGN(P)) return CNAN(P);
    if (a == INF(P)) return a;
    u64 m = norm(a, &e, P) << (62 - P);             /* leading 1 at bit 62 */
    e -= BIAS(P);
    if (e & 1) m <<= 1;                             /* e even: m in [2^62, 2^64) */
    e = (e >> 1) + BIAS(P);
    /* r = the root of m, 32 bits: a line (at most 4% off), then Newton's steps, each
     * from above */
    u64 r = (m >> 33) + (m >> 35) + (m >> 37) + 0x5AA00000u;
    r = (r + m / r) >> 1;
    r = (r + m / r) >> 1;
    r = (r + m / r) >> 1;
    if (r >> 32) r = 0xFFFFFFFFu;
    while (r * r > m) r--;
    u64 rem = m - r * r;
    if (P == 23)
        return pack(0, e, r << 31 | (rem != 0), P);
    /* 22 more bits: c = the root of m * 2^44, 54 bits, at most 1 too large */
    u64 c = (r << 22) + (rem << 21) / r;
    rem = (m << 44) - c * c;                        /* it fits: modulo 2^64 */
    if ((i64)rem < 0) { c--; rem += 2 * c + 1; }
    return pack(0, e, c << 9 | (rem != 0), P);
}

/* ---- rounding to an integer: 0 trunc, 1 floor, 2 ceil, 3 nearest */
IN u64 toint(u64 a, int how, int P) {
    int e = (int)(MAG(a, P) >> P) - BIAS(P);
    u64 s = a & SIGN(P), one = (u64)BIAS(P) << P;
    if (e >= P) return ISNAN(a, P) ? CNAN(P) : a;
    if (e < 0) {
        if (!MAG(a, P)) return a;
        if (how == 1) return s ? s | one : 0;
        if (how == 2) return s ? s : one;
        if (how == 3) return e == -1 && (a & FRAC(P)) ? s | one : s;
        return s;
    }
    u64 f = FRAC(P) >> e;                           /* the fraction's bits */
    if (how == 1 && s) a += f;
    if (how == 2 && !s) a += f;
    if (how == 3) {
        u64 h = (f + 1) >> 1;
        u64 tie = (a & f) == h;
        a += h;
        if (tie) a &= ~(f + 1);
    }
    return a & ~f;
}

/* ---- comparisons: magnitude and sign to an integer that orders as the value does */
IN i64 key(u64 a, int P) {
    i64 x = P == 52 ? (i64)a : (i64)(i32)a;
    return x < 0 ? -(i64)MAG(a, P) : x;             /* (-0 and 0 are equal) */
}
IN int nan2(u64 a, u64 b, int P) { return ISNAN(a, P) | ISNAN(b, P); }
IN u64 minmax(u64 a, u64 b, int max, int P) {
    if (nan2(a, b, P)) return CNAN(P);
    i64 x = key(a, P), y = key(b, P);
    if (x == y) return max ? a & b : a | b;         /* the same, or the two zeros */
    return (x < y) != max ? a : b;
}

/* ---- conversions */
IN u64 fromint(u64 s, u64 x, int P) {               /* s: the sign in place, x: the magnitude */
    if (!x) return 0;
    int k = __builtin_clzll(x);
    u64 m = k ? x << (k - 1) : x >> 1 | (x & 1);
    return pack(s, BIAS(P) + 63 - k, m, P);
}
/* to an integer of `bits` bits: the magnitude, truncated; sat: saturating */
IN u64 fromfloat(u64 a, int sgn, int bits, int sat, int P) {
    int e = (int)(MAG(a, P) >> P) - BIAS(P), neg = (a & SIGN(P)) != 0;
    if (e < 0) return 0;
    u64 m = (a & FRAC(P)) | (u64)1 << P, top = sgn ? (u64)1 << (bits - 1) : 0;
    if (e < bits - sgn && !(neg && !sgn)) {
        m = e >= P ? m << (e - P) : m >> (P - e);
        return neg ? -m : m;
    }
    if (ISNAN(a, P)) { if (sat) return 0; trap_nan(); }
    if (neg && sgn) {                               /* the lowest: in range up to -2^n - 1 */
        if (sat) return -top;
        if (e == bits - 1 && (P >= bits - 1 ? (m & FRAC(P)) >> (P - bits + 1) : m & FRAC(P)) == 0)
            return -top;
    }
    if (sat) return neg ? 0 : sgn ? top - 1 : bits == 64 ? ~(u64)0 : 0xFFFFFFFFu;
    trap_overflow();
}

#define F1(op, T, R, e) EXPORT(op) R op_##op(T a) { return (R)(e); }
#define F2(op, T, R, e) EXPORT(op) R op_##op(T a, T b) { return (R)(e); }
#define CMPS(eq, ne, lt, gt, le, ge, T, P) \
    F2(eq, T, u32, !nan2(a, b, P) & (key(a, P) == key(b, P))) \
    F2(ne, T, u32, nan2(a, b, P) | (key(a, P) != key(b, P))) \
    F2(lt, T, u32, !nan2(a, b, P) & (key(a, P) < key(b, P))) \
    F2(gt, T, u32, !nan2(a, b, P) & (key(a, P) > key(b, P))) \
    F2(le, T, u32, !nan2(a, b, P) & (key(a, P) <= key(b, P))) \
    F2(ge, T, u32, !nan2(a, b, P) & (key(a, P) >= key(b, P)))
CMPS(5b, 5c, 5d, 5e, 5f, 60, u32, 23)
CMPS(61, 62, 63, 64, 65, 66, u64, 52)

#define ARITH(ceil, floor, trunc, near, sqrt, fadd, fsub, fmul, fdiv, fmin, fmax, sign, T, P) \
    F1(ceil, T, T, toint(a, 2, P)) F1(floor, T, T, toint(a, 1, P)) \
    F1(trunc, T, T, toint(a, 0, P)) F1(near, T, T, toint(a, 3, P)) \
    F1(sqrt, T, T, root(a, P)) \
    F2(fadd, T, T, add(a, b, P)) F2(fsub, T, T, add(a, b ^ SIGN(P), P)) \
    F2(fmul, T, T, mul(a, b, P)) F2(fdiv, T, T, divide(a, b, P)) \
    F2(fmin, T, T, minmax(a, b, 0, P)) F2(fmax, T, T, minmax(a, b, 1, P)) \
    F2(sign, T, T, MAG(a, P) | (b & SIGN(P)))
ARITH(8d, 8e, 8f, 90, 91, 92, 93, 94, 95, 96, 97, 98, u32, 23)
ARITH(9b, 9c, 9d, 9e, 9f, a0, a1, a2, a3, a4, a5, a6, u64, 52)

/* float to integer, trapping and saturating */
F1(a8, u32, u32, fromfloat(a, 1, 32, 0, 23)) F1(100, u32, u32, fromfloat(a, 1, 32, 1, 23))
F1(a9, u32, u32, fromfloat(a, 0, 32, 0, 23)) F1(101, u32, u32, fromfloat(a, 0, 32, 1, 23))
F1(aa, u64, u32, fromfloat(a, 1, 32, 0, 52)) F1(102, u64, u32, fromfloat(a, 1, 32, 1, 52))
F1(ab, u64, u32, fromfloat(a, 0, 32, 0, 52)) F1(103, u64, u32, fromfloat(a, 0, 32, 1, 52))
F1(ae, u32, u64, fromfloat(a, 1, 64, 0, 23)) F1(104, u32, u64, fromfloat(a, 1, 64, 1, 23))
F1(af, u32, u64, fromfloat(a, 0, 64, 0, 23)) F1(105, u32, u64, fromfloat(a, 0, 64, 1, 23))
F1(b0, u64, u64, fromfloat(a, 1, 64, 0, 52)) F1(106, u64, u64, fromfloat(a, 1, 64, 1, 52))
F1(b1, u64, u64, fromfloat(a, 0, 64, 0, 52)) F1(107, u64, u64, fromfloat(a, 0, 64, 1, 52))

/* integer to float */
#define NEG32 ((i32)a < 0)
#define NEG64 ((i64)a < 0)
F1(b2, u32, u32, fromint(NEG32 ? SIGN(23) : 0, NEG32 ? (u32)-a : a, 23))
F1(b3, u32, u32, fromint(0, a, 23))
F1(b4, u64, u32, fromint(NEG64 ? SIGN(23) : 0, NEG64 ? -a : a, 23))
F1(b5, u64, u32, fromint(0, a, 23))
F1(b7, u32, u64, fromint(NEG32 ? SIGN(52) : 0, NEG32 ? (u32)-a : a, 52))
F1(b8, u32, u64, fromint(0, a, 52))
F1(b9, u64, u64, fromint(NEG64 ? SIGN(52) : 0, NEG64 ? -a : a, 52))
F1(ba, u64, u64, fromint(0, a, 52))

/* f32.demote_f64, f64.promote_f32 */
IN u64 demote(u64 a) {
    u64 s = a >> 63 << 31, m = MAG(a, 52);
    int e;
    if (m >= INF(52)) return m > INF(52) ? CNAN(23) : s | INF(23);
    if (!m) return s;
    m = norm(m, &e, 52) << 10;
    return pack(s, e - 1023 + 127, m, 23);
}
IN u64 promote(u64 a) {
    u64 s = (a & SIGN(23)) << 32, m = MAG(a, 23);
    int e;
    if (m >= INF(23)) return m > INF(23) ? CNAN(52) : s | INF(52);
    if (!m) return s;
    m = norm(m, &e, 23);
    return s | (((u64)(e - 127 + 1022) << 52) + (m << 29));
}
F1(b6, u64, u32, demote(a))
F1(bb, u32, u64, promote(a))
