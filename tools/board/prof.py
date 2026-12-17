"""prof.py SYMS A B: two PC samples (`samp`) as shares by function, side by side.

SYMS is `nm --demangle` of the binary (wpu-mgr is static and not stripped, so a PC is
its address). PCs past the binary's last symbol (the vDSO's clock_gettime) count under
that symbol (`_fini`); kernel PCs count as [kernel]. Lists the largest shares, then
the largest differences.
"""
import bisect, collections, sys
syms = []
for l in open(sys.argv[1]):
    p = l.split(maxsplit=2)
    if len(p) == 3 and p[1] in "tTwW":
        syms.append((int(p[0], 16), p[2].strip()))
syms.sort()
addrs = [s[0] for s in syms]
def name(ip):
    if ip >= 0xffff000000000000:
        return "[kernel]"
    i = bisect.bisect_right(addrs, ip) - 1
    return syms[i][1] if i >= 0 else "?"
def prof(f):
    c = collections.Counter(name(int(l, 16)) for l in open(f) if l.strip())
    return c, sum(c.values())
(ca, na), (cb, nb) = prof(sys.argv[2]), prof(sys.argv[3])
print(f"samples: A {na}, B {nb}")
rows = []
for k in set(ca) | set(cb):
    a, b = ca[k] / na * 100, cb[k] / nb * 100
    rows.append((a - b, a, b, k))
rows.sort(key=lambda r: -max(r[1], r[2]))
print(f"{'A %':>7} {'B %':>7} {'A-B':>7}  function (top by share)")
for d, a, b, k in rows[:45]:
    print(f"{a:7.2f} {b:7.2f} {d:+7.2f}  {k[:110]}")
rows.sort(key=lambda r: -abs(r[0]))
print(f"\n{'A %':>7} {'B %':>7} {'A-B':>7}  function (top by difference)")
for d, a, b, k in rows[:15]:
    print(f"{a:7.2f} {b:7.2f} {d:+7.2f}  {k[:110]}")
