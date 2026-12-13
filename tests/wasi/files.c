// WASI file system test (R1, D-066): an ordinary C program (wasi-sdk libc) that works
// in its preopened directory "/data": files, directories, seek, stat, rename, links,
// listing; and tries to leave it (all of which must fail). Prints only what is the
// same everywhere (no inodes, no times), so its output under the WPU's native manager
// must equal wasmtime's.
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int cmp(const void *a, const void *b) { return strcmp(*(char *const *)a, *(char *const *)b); }

static void list(const char *path) {
    DIR *d = opendir(path);
    if (!d) { printf("opendir %s: %s\n", path, strerror(errno)); return; }
    char *names[64]; int n = 0;
    struct dirent *e;
    while ((e = readdir(d)) && n < 64)
        if (strcmp(e->d_name, ".") && strcmp(e->d_name, ".."))
            names[n++] = strdup(e->d_name);
    closedir(d);
    qsort(names, n, sizeof *names, cmp);
    printf("%s:", path);
    for (int i = 0; i < n; i++) {
        char p[256]; struct stat st;
        snprintf(p, sizeof p, "%s/%s", path, names[i]);
        if (lstat(p, &st) == 0)
            printf(" %s(%s%lld)", names[i], S_ISDIR(st.st_mode) ? "dir" : S_ISLNK(st.st_mode) ? "link->" : "",
                   S_ISDIR(st.st_mode) || S_ISLNK(st.st_mode) ? 0LL : (long long)st.st_size);
        free(names[i]);
    }
    printf("\n");
}

static void attempt(const char *what, int r) { printf("%-28s %s\n", what, r < 0 ? strerror(errno) : "ok"); }

int main(int argc, char **argv) {
    const char *root = argc > 1 ? argv[1] : "/data";
    char p[256], q[256];

    snprintf(p, sizeof p, "%s/work", root);
    attempt("mkdir work", mkdir(p, 0755));
    attempt("mkdir work again", mkdir(p, 0755));

    snprintf(p, sizeof p, "%s/work/a.txt", root);
    FILE *f = fopen(p, "w");
    if (!f) { printf("fopen: %s\n", strerror(errno)); return 1; }
    for (int i = 0; i < 100; i++) fprintf(f, "line %03d of the WPU file test\n", i);
    fclose(f);

    f = fopen(p, "r+");
    fseek(f, 0, SEEK_END);
    printf("size by seek: %ld\n", ftell(f));
    fseek(f, 30 * 5, SEEK_SET);
    char line[64];
    fgets(line, sizeof line, f);
    printf("line at 150: %s", line);
    fseek(f, 0, SEEK_SET);
    fputs("LINE", f);
    fclose(f);

    f = fopen(p, "a");
    fputs("appended\n", f);
    fclose(f);

    int fd = open(p, O_RDONLY);
    char buf[16] = {0};
    printf("pread: %zd ", pread(fd, buf, 8, 0));
    printf("[%s]\n", buf);
    struct stat st;
    fstat(fd, &st);
    printf("fstat size %lld, regular %d\n", (long long)st.st_size, S_ISREG(st.st_mode));
    close(fd);

    snprintf(q, sizeof q, "%s/work/b.txt", root);
    attempt("rename a -> b", rename(p, q));
    attempt("stat a (gone)", stat(p, &st));
    snprintf(p, sizeof p, "%s/work/sub", root);
    attempt("mkdir sub", mkdir(p, 0755));
    snprintf(p, sizeof p, "%s/work/sub/c.txt", root);
    attempt("link b -> sub/c", link(q, p));
    snprintf(p, sizeof p, "%s/work/l", root);
    attempt("symlink l -> b.txt", symlink("b.txt", p));
    char target[64] = {0};
    printf("readlink l: %zd [%s]\n", readlink(p, target, sizeof target - 1), target);
    f = fopen(p, "r");
    printf("read through link: %s", f && fgets(line, sizeof line, f) ? line : "(failed)\n");
    if (f) fclose(f);
    snprintf(p, sizeof p, "%s/work", root);
    list(p);
    snprintf(p, sizeof p, "%s/work/sub", root);
    list(p);
    attempt("truncate b to 10", truncate(q, 10));
    stat(q, &st);
    printf("b size %lld\n", (long long)st.st_size);

    // trying to leave the preopened directory
    snprintf(p, sizeof p, "%s/../etc/passwd", root);
    attempt("open ../etc/passwd", open(p, O_RDONLY));
    attempt("open /etc/passwd", open("/etc/passwd", O_RDONLY));
    snprintf(p, sizeof p, "%s/work/up", root);
    attempt("symlink up -> ../..", symlink("../..", p));
    snprintf(p, sizeof p, "%s/work/up/etc/passwd", root);
    attempt("open up/etc/passwd", open(p, O_RDONLY));
    snprintf(p, sizeof p, "%s/work/up", root);
    attempt("unlink up", unlink(p));

    // clean up
    snprintf(p, sizeof p, "%s/work/sub/c.txt", root);
    attempt("unlink sub/c", unlink(p));
    snprintf(p, sizeof p, "%s/work/sub", root);
    attempt("rmdir sub", rmdir(p));
    snprintf(p, sizeof p, "%s/work", root);
    attempt("rmdir work (not empty)", rmdir(p));
    snprintf(p, sizeof p, "%s/work/l", root);
    attempt("unlink l", unlink(p));
    attempt("unlink b", unlink(q));
    snprintf(p, sizeof p, "%s/work", root);
    attempt("rmdir work", rmdir(p));
    list(root);
    return 0;
}
