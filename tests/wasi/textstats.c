/* An ordinary C program, built unmodified with wasi-sdk for wasm32-wasip1.
 * It reads text from stdin (or uses its arguments), counts words with a hash
 * table on the heap, sorts them with qsort, and prints a report with floats. */
#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct word { char *text; int count; };

static struct word *table;
static size_t cap, used;

static unsigned long hash(const char *s) {
    unsigned long h = 5381;
    while (*s) h = h * 33 + (unsigned char)*s++;
    return h;
}

static void grow(void) {
    size_t old = cap;
    struct word *t = table;
    cap = cap ? cap * 2 : 64;
    table = calloc(cap, sizeof *table);
    used = 0;
    for (size_t i = 0; i < old; i++)
        if (t[i].text) {
            size_t j = hash(t[i].text) & (cap - 1);
            while (table[j].text) j = (j + 1) & (cap - 1);
            table[j] = t[i];
            used++;
        }
    free(t);
}

static void add(const char *w) {
    if (2 * (used + 1) > cap) grow();
    size_t j = hash(w) & (cap - 1);
    while (table[j].text && strcmp(table[j].text, w)) j = (j + 1) & (cap - 1);
    if (!table[j].text) { table[j].text = strdup(w); used++; }
    table[j].count++;
}

static int by_count(const void *a, const void *b) {
    const struct word *x = a, *y = b;
    if (x->count != y->count) return y->count - x->count;
    return strcmp(x->text, y->text);
}

int main(int argc, char **argv) {
    static char buf[1 << 16];
    size_t n = 0;
    if (argc > 1) {
        for (int i = 1; i < argc && n < sizeof buf - 2; i++)
            n += snprintf(buf + n, sizeof buf - n, "%s ", argv[i]);
    } else {
        n = fread(buf, 1, sizeof buf - 1, stdin);
    }
    buf[n] = 0;

    char w[64];
    size_t k = 0, words = 0, letters = 0;
    for (size_t i = 0; i <= n; i++) {
        int c = (unsigned char)buf[i];
        if (isalpha(c) && k < sizeof w - 1) { w[k++] = (char)tolower(c); letters++; }
        else if (k) { w[k] = 0; add(w); words++; k = 0; }
    }

    struct word *list = malloc(used * sizeof *list);
    size_t m = 0;
    for (size_t i = 0; i < cap; i++) if (table[i].text) list[m++] = table[i];
    qsort(list, m, sizeof *list, by_count);

    double mean = words ? (double)letters / words : 0, var = 0;
    for (size_t i = 0; i < m; i++) {
        double d = strlen(list[i].text) - mean;
        var += d * d * list[i].count;
    }
    printf("%zu words, %zu different, mean length %.3f, sd %.3f\n",
           words, m, mean, words ? sqrt(var / words) : 0.0);
    for (size_t i = 0; i < m && i < 8; i++)
        printf("%8d  %-16s %5.1f%%\n", list[i].count, list[i].text,
               100.0 * list[i].count / words);
    const char *who = getenv("USER");
    printf("hello, %s; clock says %s\n", who ? who : "stranger",
           time(NULL) > 1577836800 ? "after 2020" : "before 2020");
    return m == 0 ? 3 : 0;
}
