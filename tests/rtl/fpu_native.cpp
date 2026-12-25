// The float unit's RTL behind sw/softfloat/check.c, which compares it with this machine's
// floats (tests/rtl/test_fpu.py, test_fpu_native).
#include "Vwpu_fpu.h"
#include "verilated.h"
#include <cstdio>
#include <cstdlib>

static Vwpu_fpu *d;
static void tick() { d->clk = 1; d->eval(); d->clk = 0; d->eval(); }

extern "C" unsigned long long rtl_op(unsigned op, unsigned long long a, unsigned long long b, unsigned *trap) {
    if (!d) {
        d = new Vwpu_fpu;
        d->clk = 0; d->rst_n = 0; d->start = 0; tick(); tick(); d->rst_n = 1;
    }
    // class and index (wpu.isa) from the Wasm opcode; 0x100..0x107 are 0xFC 0..7
    unsigned cv = op >= 0xa8;
    d->cv = cv;
    d->op = op >= 0x100 ? op - 0x100 + 18 : op >= 0xae ? op - 0xae + 4 : cv ? op - 0xa8
          : op >= 0x99 ? 32 + op - 0x99 : op >= 0x8b ? op - 0x8b
          : op >= 0x61 ? 32 + 14 + op - 0x61 : 14 + op - 0x5b;
    d->a = a; d->b = b; d->start = 1; tick(); d->start = 0;
    d->a = ~a; d->b = ~b;                       // the unit keeps its operands
    for (int i = 0; !d->done; i++) {
        if (i > 300) { std::printf("op %#x (%#llx, %#llx): no answer\n", op, a, b); std::exit(1); }
        tick();
    }
    *trap = d->trap;
    return d->y;
}
