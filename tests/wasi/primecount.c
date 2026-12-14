/* primecount: count the primes below N with a sieve of Eratosthenes (the demo,
 * docs/demo.md).
 *
 * Plain integer code: byte loads and stores, additions, compares; N bytes of linear
 * memory; no I/O until the end. The same .wasm runs unmodified under Wasmtime, WAMR
 * and on the WPU. (No division: the WPU's divider takes 68 cycles, see docs/demo.md.)
 *
 *   primecount [N [ROUNDS]]     default N = 3000000, ROUNDS = 1 (the sieve again,
 *                               ROUNDS times: a longer run in the same memory)
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(int argc, char **argv) {
    unsigned n = argc > 1 ? (unsigned)strtoul(argv[1], 0, 10) : 3000000;
    unsigned rounds = argc > 2 ? (unsigned)strtoul(argv[2], 0, 10) : 1;
    if (n < 3) {
        printf("0 primes below %u\n", n);
        return 0;
    }
    unsigned char *composite = calloc(n, 1);
    if (!composite) {
        fprintf(stderr, "primecount: no memory for %u bytes\n", n);
        return 1;
    }
    unsigned count = 0, last = 0;
    for (unsigned r = 0; r < rounds; r++) {
        memset(composite, 0, n);
        for (unsigned i = 2; i * i < n; i++)
            if (!composite[i])
                for (unsigned j = i * i; j < n; j += i)
                    composite[j] = 1;
        count = 0;
        for (unsigned k = 2; k < n; k++)
            if (!composite[k]) {
                count++;
                last = k;
            }
    }
    printf("%u primes below %u; the largest is %u\n", count, n, last);
    free(composite);
    return 0;
}
