// Recursive and iterative Fibonacci: calls, recursion, 64-bit arithmetic.
#include <stdint.h>

__attribute__((export_name("fib_rec"))) uint32_t fib_rec(uint32_t n) {
    return n < 2 ? n : fib_rec(n - 1) + fib_rec(n - 2);
}

__attribute__((export_name("fib_iter"))) uint64_t fib_iter(uint32_t n) {
    uint64_t a = 0, b = 1;
    for (uint32_t i = 0; i < n; i++) { uint64_t t = a + b; a = b; b = t; }
    return a;
}
