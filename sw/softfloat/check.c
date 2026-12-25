/* softfloat.c against this machine's floats (IEEE 754, round to nearest even):
 *   cc -O2 -msse4.1 -ffp-contract=off -o check check.c -lm && ./check [millions] [seed]
 * Every operation on random patterns: any bits, edge values and their neighbours, near
 * exponents, short and sparse significands (ties and next to them, exact quotients, roots).
 * With -DRTL it checks the core's float unit instead (tests/rtl/test_fpu.py): rtl_op runs
 * one operation, by its Wasm opcode, and gives the trap. */
#include <math.h>
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static jmp_buf jb;
void trap_nan(void) { longjmp(jb, 1); }
void trap_overflow(void) { longjmp(jb, 2); }
#include "softfloat.c"
#ifdef RTL
u64 rtl_op(u32 opcode, u64 a, u64 b, u32 *trap);
static u64 rtl(u32 opcode, u64 a, u64 b) {
    u32 t; u64 y = rtl_op(opcode, a, b, &t);
    if (t == 1) trap_nan(); else if (t) trap_overflow();
    return y;
}
#define OP2(op, a, b) rtl(0x##op, a, b)
#define OP1(op, a) rtl(0x##op, a, rnd())
#else
#define OP2(op, a, b) op_##op(a, b)
#define OP1(op, a) op_##op(a)
#endif

static u64 st;
static u64 rnd(void) { st += 0x9E3779B97F4A7C15ull; u64 z = st; z = (z ^ z >> 30) * 0xBF58476D1CE4E5B9ull;
                       z = (z ^ z >> 27) * 0x94D049BB133111EBull; return z ^ z >> 31; }
static u64 near_;                                   /* the other operand, to be close to */
static u64 pick(int P) {
    u64 r = rnd(), x = rnd(), mask = BITS(P) == 64 ? ~(u64)0 : 0xFFFFFFFFu;
    static const int e52[] = {0, 1, 2, 1022, 1023, 1024, 1053, 1054, 1055, 1085, 1086, 1087, 896, 897, 1150, 1151, 2045, 2046, 2047};
    static const int e23[] = {0, 1, 2, 126, 127, 128, 157, 158, 159, 189, 190, 191, 253, 254, 255};
    switch (r & 7) {
    case 0: return x & mask;
    case 1: x &= mask; return (x & (SIGN(P) | FRAC(P))) | (u64)(P == 52 ? e52[(r >> 8) % 19] : e23[(r >> 8) % 15]) << P;
    case 2: { u64 b = (u64)(P == 52 ? e52[(r >> 8) % 19] : e23[(r >> 8) % 15]) << P; /* an edge, and by it */
              return ((b + (r >> 16) % 5 - 2) ^ (x & SIGN(P))) & mask; }
    case 3: return ((x & (SIGN(P) | FRAC(P))) | (u64)(BIAS(P) - 8 + (r >> 8) % 80) << P) & mask;
    case 4: if (r >> 40 & 1) {                              /* few bits set: products next to a tie */
                  u64 f = 0; for (int i = 0; i < 1 + (r >> 41) % 3; i++) f |= 1ull << (rnd() % P);
                  return ((x & SIGN(P)) | (u64)(BIAS(P) - 8 + (r >> 16) % 80) << P | f) & mask; }
            { u64 k = (r >> 8) % (P + 1);                   /* few significant bits */
              return ((x & SIGN(P)) | (u64)(BIAS(P) - 8 + (r >> 16) % 80) << P | (x & FRAC(P) & ~(FRAC(P) >> k))) & mask; }
    case 5: return (near_ ^ (x & SIGN(P))) + (r >> 8) % 7 - 3 & mask;
    case 6: { u64 e = (r >> 8) % 60; u64 n = near_ + (((r >> 16) % 121 - e) << P); return (n ^ (x & FRAC(P) >> (r >> 40) % P)) & mask; }
    default: return ((x & (SIGN(P) | FRAC(P))) | (u64)(1 + (r >> 8) % (EMAX(P) - 1)) << P) & mask;
    }
}
static double D(u64 x) { double d; memcpy(&d, &x, 8); return d; }
static float  S(u64 x) { float f; u32 y = x; memcpy(&f, &y, 4); return f; }
static u64 UD(double d) { u64 x; if (d != d) return CNAN(52); memcpy(&x, &d, 8); return x; }
static u64 US(float f) { u32 x; if (f != f) return CNAN(23); memcpy(&x, &f, 4); return x; }
static u64 bad, n;
static void is(const char *op, u64 a, u64 b, u64 got, u64 want) {
    n++;
    if (got != want && bad++ < 20)
        printf("op_%s(%#llx, %#llx) = %#llx, not %#llx\n", op, (long long)a, (long long)b, (long long)got, (long long)want);
}
#define A2(op, U, V, P, e) is(#op, a, b, OP2(op, a, b), U(e));
#define A1(op, U, e) is(#op, a, 0, OP1(op, a), U(e));
/* a conversion: the trap's code in the high bits */
#define C1(op, v, lo, hi, T, nan, low, high) { \
    u64 got; int j = setjmp(jb); if (!j) got = OP1(op, a); else got = (u64)j << 32 | 0xDEAD; \
    long double t = truncl((long double)v); \
    u64 want = v != v ? nan : t < (long double)lo ? low : t > (long double)hi ? high : (sizeof(T) == 4 ? (u64)(u32)(T)t : (u64)(T)t); \
    if (sizeof(T) == 4 && want >> 32 == 0xFFFFFFFF) want = (u32)want; \
    is(#op, a, 0, got, want); }
#define TN (1ull << 32 | 0xDEAD)
#define TO (2ull << 32 | 0xDEAD)
static double wmin(double x, double y) { return x != x || y != y ? NAN : x == y ? (signbit(x) ? x : y) : x < y ? x : y; }
static double wmax(double x, double y) { return x != x || y != y ? NAN : x == y ? (signbit(x) ? y : x) : x > y ? x : y; }
#define ID(x) (u64)(x)
#define FMT(P, F, U, mk, sq, ce, fl, tr, ne, l_eq, l_ne, l_lt, l_gt, l_le, l_ge, cei, flo, tru, nea, sqr, ad, su, mu, di, mi, ma) \
    { u64 a = pick(P); near_ = a; u64 b = pick(P); near_ = b; volatile F x = mk(a), y = mk(b); \
      A2(l_eq, ID, 0, P, x == y) A2(l_ne, ID, 0, P, x != y) A2(l_lt, ID, 0, P, x < y) A2(l_gt, ID, 0, P, x > y) \
      A2(l_le, ID, 0, P, x <= y) A2(l_ge, ID, 0, P, x >= y) \
      A1(cei, U, ce(x)) A1(flo, U, fl(x)) A1(tru, U, tr(x)) A1(nea, U, ne(x)) A1(sqr, U, sq(x)) \
      A2(ad, U, 0, P, x + y) A2(su, U, 0, P, x - y) A2(mu, U, 0, P, x * y) A2(di, U, 0, P, x / y) \
      A2(mi, U, 0, P, wmin(x, y)) A2(ma, U, 0, P, wmax(x, y)) }
int main(int c, char **v) {
    u64 m = (c > 1 ? atof(v[1]) : 10) * 1e6; st = c > 2 ? atoll(v[2]) : 1;
    for (u64 i = 0; i < m; i++) {
        FMT(52, double, UD, D, sqrt, ceil, floor, trunc, nearbyint, 61, 62, 63, 64, 65, 66, 9b, 9c, 9d, 9e, 9f, a0, a1, a2, a3, a4, a5)
        FMT(23, float, US, S, sqrtf, ceilf, floorf, truncf, nearbyintf, 5b, 5c, 5d, 5e, 5f, 60, 8d, 8e, 8f, 90, 91, 92, 93, 94, 95, 96, 97)
        { u64 a = pick(52); near_ = a; double x = D(a), b = 0; (void)b;
          A1(b6, US, (float)x)
          C1(aa, x, INT32_MIN, INT32_MAX, i32, TN, TO, TO)
          C1(ab, x, 0, UINT32_MAX, u32, TN, TO, TO)
          C1(b0, x, INT64_MIN, INT64_MAX, i64, TN, TO, TO)
          C1(b1, x, 0, UINT64_MAX, u64, TN, TO, TO)
          C1(102, x, INT32_MIN, INT32_MAX, i32, 0, (u64)(i32)INT32_MIN, (u64)(i32)INT32_MAX)
          C1(103, x, 0, UINT32_MAX, u32, 0, (u64)(u32)0, (u64)(u32)UINT32_MAX)
          C1(106, x, INT64_MIN, INT64_MAX, i64, 0, (u64)(i64)INT64_MIN, (u64)(i64)INT64_MAX)
          C1(107, x, 0, UINT64_MAX, u64, 0, (u64)(u64)0, (u64)(u64)UINT64_MAX)
        }
        { u64 a = pick(23); near_ = a; float x = S(a);
          A1(bb, UD, (double)x)
          C1(a8, x, INT32_MIN, INT32_MAX, i32, TN, TO, TO)
          C1(a9, x, 0, UINT32_MAX, u32, TN, TO, TO)
          C1(ae, x, INT64_MIN, INT64_MAX, i64, TN, TO, TO)
          C1(af, x, 0, UINT64_MAX, u64, TN, TO, TO)
          C1(100, x, INT32_MIN, INT32_MAX, i32, 0, (u64)(i32)INT32_MIN, (u64)(i32)INT32_MAX)
          C1(101, x, 0, UINT32_MAX, u32, 0, (u64)(u32)0, (u64)(u32)UINT32_MAX)
          C1(104, x, INT64_MIN, INT64_MAX, i64, 0, (u64)(i64)INT64_MIN, (u64)(i64)INT64_MAX)
          C1(105, x, 0, UINT64_MAX, u64, 0, (u64)(u64)0, (u64)(u64)UINT64_MAX)
        }
        { u64 a = rnd() >> (rnd() & 63); if (rnd() & 1) a = -a; if (rnd() & 1) a &= ~(u64)0 << (rnd() & 63);
          A1(b4, US, (float)(i64)a) A1(b5, US, (float)a) A1(b9, UD, (double)(i64)a) A1(ba, UD, (double)a)
          a = (u32)a;
          A1(b2, US, (float)(i32)a) A1(b3, US, (float)(u32)a) A1(b7, UD, (double)(i32)a) A1(b8, UD, (double)(u32)a) }
    }
    printf("%llu checks, %llu wrong\n", (long long)n, (long long)bad);
    return bad != 0;
}
