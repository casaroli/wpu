"""Read the daemon's and the clients' marks (WPU_MARKS, sw/wpu-mgr/src/mark.rs).

    python3 marks.py DAEMON_FILE SPY_FILE [--dump]

The files are /dev/shm/wpu-marks.PID, copied off the board. With --dump every record
is printed; without, each of the spy's turns is followed through the switch (D-089,
r2.md §10): from the boundary that ended the other program's turn to the spy's first
host call, and from the spy's own boundary to its last. The spy is the program whose
client wrote SPY_FILE (Prog marks give the pid)."""
import bisect
import re
import statistics
import struct
import sys

NAMES = {1: "Flush", 2: "Owner", 3: "Boundary", 4: "GiveUp", 5: "Wake", 6: "Taken", 7: "Poke",
         8: "Unpark0", 9: "Unpark1", 10: "Go", 11: "Stop", 12: "Hc0", 13: "Hc1", 14: "Park0",
         15: "Park1", 16: "Post", 17: "Done", 18: "Prog", 19: "IrqSleep", 20: "IrqWake",
         21: "CCall", 22: "CDone", 23: "GoCtr", 24: "StopCtr", 25: "WaitRet", 26: "Paused0", 27: "Paused1", 28: "Buf",
         29: "Gate", 30: "GateWait", 31: "GatePass"}
PAD = 5_000_000


def load(path):
    """Records (ns, tid, cpu, name, a, b), by time."""
    out = []
    with open(path, "rb") as f:
        while True:
            b = f.read(32 * 65536)
            if not b:
                break
            for ns, w, a, x in struct.iter_unpack("<QQQQ", b):
                if ns == 0:
                    continue
                out.append((ns, w & 0xFFFFFFFF, w >> 32 & 0xFFFF, NAMES.get(w >> 48, str(w >> 48)), a, x))
    out.sort()
    return out


def after(recs, i, pred):
    """The first record from index i on that `pred` accepts: (index, record) or None."""
    for j in range(i, len(recs)):
        if pred(recs[j]):
            return j, recs[j]
    return None


def summary(name, v):
    if not v:
        print(f"  {name:<34} -")
        return
    v = sorted(v)
    n = len(v)
    print(f"  {name:<34} n {n:3d}  median {statistics.median(v) / 1e3:8.1f} us"
          f"  p10 {v[n // 10] / 1e3:8.1f}  p90 {v[n * 9 // 10] / 1e3:8.1f}")


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    d, c = load(sys.argv[1]), load(sys.argv[2])
    if "--dump" in sys.argv:
        for r in sorted(d + [(*r[:3], "c" + r[3], *r[4:]) for r in c]):
            print(r[0], r[1], r[2], r[3], r[4], r[5])
        return
    pid = int(re.search(r"(\d+)$", sys.argv[2]).group(1))
    progs = {r[4]: r[5] for r in d if r[3] == "Prog"}
    spy = next((p for p, q in progs.items() if q == pid), None)
    if spy is None:
        sys.exit(f"no program of pid {pid} in {sys.argv[1]}: {progs}")
    calls = [r for r in c if r[3] in ("CCall", "CDone")]
    # the spy's turns as it sees them: host calls with gaps over 3 ms between them
    turns = []
    first = 0
    for k in range(1, len(calls)):
        if calls[k][0] - calls[k - 1][0] > 3_000_000:
            turns.append((calls[first][0], calls[k - 1][0]))
            first = k
    turns = turns[1:]   # the first is cut by the spy's start
    print(f"spy p{spy} (pid {pid}): {len(turns)} turns, {len(d)} daemon marks, {len(c)} client marks")
    lengths = [e - s for s, e in turns]
    summary("turn length (first call to last)", lengths)

    owners = [i for i, r in enumerate(d) if r[3] == "Owner" and r[4] == spy]
    st = {k: [] for k in ("start_at to Flush", "Flush to Owner", "Owner to Taken", "Taken to Unpark1",
                          "Unpark1 to Go", "Go to Stop", "Stop to Post", "Post to client CCall",
                          "start_at to client CCall", "dispatch by the spy's thread",
                          "Go to Stop: spy's cycles in the core (x10 ns)", "Go to Stop: instructions (x1000)",
                          "Go to Stop: I-cache lines read (x1000)", "Go to Stop: core switches (x1000)")}
    for i in owners:
        t_own = d[i][0]
        # the other program's boundary before it: start_at = boundary + PAD
        b = None
        for j in range(i - 1, -1, -1):
            if d[j][3] == "Boundary" and d[j][4] != spy:
                b = d[j]
                break
            if d[j][3] == "Owner" and d[j][4] == spy:
                break
        fl = after(d, max(i - 50, 0), lambda r: r[3] == "Flush" and r[4] == spy and r[0] <= t_own)
        tk = after(d, i, lambda r: r[3] == "Taken" and r[4] == spy)
        if not tk:
            continue
        ctx, tid = tk[1][5], tk[1][1]
        u1 = after(d, tk[0], lambda r: r[3] == "Unpark1" and r[4] == ctx and r[1] == tid)
        if not u1:
            continue
        go = after(d, u1[0], lambda r: r[3] == "Go" and r[4] == ctx and r[1] == tid)
        if not go:
            continue
        sp = after(d, go[0], lambda r: r[3] == "Stop" and r[4] == ctx and r[1] == tid)
        if not sp:
            continue
        po = after(d, sp[0], lambda r: r[3] == "Post" and r[1] == tid)
        if not po:
            continue
        cc = next((r for r in c if r[3] == "CCall" and r[0] >= po[1][0]), None)
        if b is not None:
            start_at = b[0] - b[5] + PAD
            st["start_at to client CCall"].append(cc[0] - start_at if cc else None)
            if fl:
                st["start_at to Flush"].append(fl[1][0] - start_at)
        if fl:
            st["Flush to Owner"].append(t_own - fl[1][0])
        st["Owner to Taken"].append(tk[1][0] - t_own)
        st["Taken to Unpark1"].append(u1[1][0] - tk[1][0])
        st["Unpark1 to Go"].append(go[1][0] - u1[1][0])
        st["Go to Stop"].append(sp[1][0] - go[1][0])
        st["Stop to Post"].append(po[1][0] - sp[1][0])
        if cc:
            st["Post to client CCall"].append(cc[0] - po[1][0])
        st["dispatch by the spy's thread"].append(1000 * (d[i][1] == tid))
        gc = after(d, go[0], lambda r: r[3] == "GoCtr" and r[1] == tid)
        sc = after(d, sp[0], lambda r: r[3] == "StopCtr" and r[1] == tid)
        if gc and sc and sc[0] < po[0] + 5:
            lo = lambda x: x & 0xFFFFFFFF
            hi = lambda x: x >> 32
            st["Go to Stop: spy's cycles in the core (x10 ns)"].append(10 * ((lo(sc[1][4]) - lo(gc[1][4])) % 2**32))
            st["Go to Stop: instructions (x1000)"].append(1000 * ((hi(sc[1][4]) - hi(gc[1][4])) % 2**32))
            st["Go to Stop: I-cache lines read (x1000)"].append(1000 * ((lo(sc[1][5]) - lo(gc[1][5])) % 2**32))
            st["Go to Stop: core switches (x1000)"].append(1000 * ((hi(sc[1][5]) - hi(gc[1][5])) % 2**32))
    print("the start of the spy's turns:")
    for k, v in st.items():
        summary(k, [x for x in v if x is not None])

    en = {k: [] for k in ("boundary seen late", "Boundary to Poke", "Boundary to last client CDone",
                          "Boundary to Park0", "Boundary to Park1")}
    bounds = [i for i, r in enumerate(d) if r[3] == "Boundary" and r[4] == spy]
    done = [r[0] for r in c if r[3] == "CDone"]
    for i in bounds:
        t_b = d[i][0]
        en["boundary seen late"].append(d[i][5])
        pk = after(d, i, lambda r: r[3] == "Poke")
        if pk:
            en["Boundary to Poke"].append(pk[1][0] - t_b)
        p0 = after(d, i, lambda r: r[3] == "Park0")
        if p0:
            en["Boundary to Park0"].append(p0[1][0] - t_b)
        p1 = after(d, i, lambda r: r[3] == "Park1")
        if p1:
            en["Boundary to Park1"].append(p1[1][0] - t_b)
        k = bisect.bisect_right(done, t_b + 3_000_000) - 1
        last = (done[k],) if k >= 0 else None
        if last and last[0] >= t_b - 1_000_000:
            en["Boundary to last client CDone"].append(last[0] - t_b)
    print("the end of the spy's turns:")
    for k, v in en.items():
        summary(k, v)

    # the spy's host calls inside its turns (not the first of a turn): each step
    tid = next((r[1] for r in d if r[3] == "Taken" and r[4] == spy), None)
    mine = [r for r in d if r[1] == tid]
    seg = {k: [] for k in ("Stop to StopCtr", "StopCtr to Hc0", "Hc0 to Post", "Post to client CCall",
                           "client CCall to CDone", "client CDone to Done", "Done to Hc1", "Hc1 to Go",
                           "Go to GoCtr", "GoCtr to Stop", "a whole call (Stop to Stop)")}
    ccall = [r[0] for r in c if r[3] == "CCall"]
    cdone = [r[0] for r in c if r[3] == "CDone"]
    stops = [k for k, r in enumerate(mine) if r[3] == "Stop"]
    cpus, ccpus = {}, {}
    for a, b in zip(stops, stops[1:]):
        t0, t1 = mine[a][0], mine[b][0]
        if t1 - t0 > 1_000_000:
            continue   # across a gap
        f = lambda name: next((r for r in mine[a:b] if r[3] == name), None)
        po, dn, go, sc, h0, h1, gc = (f(x) for x in ("Post", "Done", "Go", "StopCtr", "Hc0", "Hc1", "GoCtr"))
        if not (po and dn and go and sc and h0 and h1 and gc):
            continue
        i = bisect.bisect_left(ccall, po[0])
        j = bisect.bisect_left(cdone, po[0])
        if i >= len(ccall) or j >= len(cdone):
            continue
        seg["Stop to StopCtr"].append(sc[0] - t0)
        seg["StopCtr to Hc0"].append(h0[0] - sc[0])
        seg["Hc0 to Post"].append(po[0] - h0[0])
        seg["Post to client CCall"].append(ccall[i] - po[0])
        seg["client CCall to CDone"].append(cdone[j] - ccall[i])
        seg["client CDone to Done"].append(dn[0] - cdone[j])
        seg["Done to Hc1"].append(h1[0] - dn[0])
        seg["Hc1 to Go"].append(go[0] - h1[0])
        seg["Go to GoCtr"].append(gc[0] - go[0])
        seg["GoCtr to Stop"].append(t1 - gc[0])
        seg["a whole call (Stop to Stop)"].append(t1 - t0)
        cpus[mine[a][2]] = cpus.get(mine[a][2], 0) + 1
    for r in c:
        if r[3] == "CCall":
            ccpus[r[2]] = ccpus.get(r[2], 0) + 1
    print(f"the spy's host calls in its turns (its daemon thread on CPUs {dict(sorted(cpus.items()))},"
          f" its client on {dict(sorted(ccpus.items()))}):")
    for k, v in seg.items():
        summary(k, v)


if __name__ == "__main__":
    main()
