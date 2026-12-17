#!/bin/bash
# D-089, isolation between programs: the cache spy beside victims, and what isolation
# costs, on a daemon run by hand with each --isolate mode (r2.md §10).
#
#   bash isolation.sh WPU_MGR [MODE...]     (default modes: off turns slots)
#
# Run on the board in a directory with cacheprobe.wasm (tests/wasi/cacheprobe.c) and
# hello.wasm; WPU_MGR is the wpu-mgr binary to run as the daemon. The service is
# stopped meanwhile and started again after. Per mode:
#   - the spy (prime, sleep 1 ms, probe; 300 rounds) alone and beside a victim that
#     loads no line, one that loads all 1,024, and one busy 5 ms then asleep 45 ms:
#     the spy's rounds a second, its clock batches of hits and misses (means), and
#     its rounds by lines evicted. Isolated, the cache use no longer shows; in turns
#     the duty victim's sleep does (it gives the core up), in slots not;
#   - hello's latency alone and beside a busy program; the passes over 1,024 lines a
#     busy program makes in 10 s alone and beside another.
set -u
BIN=$1; shift
MODES=${*:-off turns slots}
cd "$(dirname "$0")"
D=; V=
cleanup() {
    [ -n "$V" ] && kill $V 2> /dev/null
    [ -n "$D" ] && { sudo kill $D; while sudo kill -0 $D 2> /dev/null; do sleep 0.2; done; }
    sudo systemctl start wpu-mgrd
}
trap cleanup EXIT
spy() {
    local name=$1; shift
    if [ $# -gt 0 ]; then ./cacheprobe.wasm "$@" > /dev/null & V=$!; sleep 2; fi
    ./cacheprobe.wasm spy 300 1000 > /tmp/spy.out
    [ -n "$V" ] && { kill $V; wait $V 2> /dev/null; V=; }
    printf "%-6s spy %-18s %-16s hits %8.0f ns  misses %9.0f ns  %s\n" "$MODE" "$name" \
        "$(grep -o "[0-9.]* rounds/s" /tmp/spy.out)" "$(awk '/^  hit/{print $4}' /tmp/spy.out)" \
        "$(awk '/^  miss/{print $4}' /tmp/spy.out)" "$(grep "rounds by lines" /tmp/spy.out | sed 's/.*lines: //')"
}
lat() {
    local s=""
    for i in $(seq 1 $1); do
        t0=$(date +%s%N); echo x | ./hello.wasm a > /dev/null 2>&1; t1=$(date +%s%N)
        s="$s $(( (t1 - t0) / 1000000 ))"
        sleep 0.137
    done
    echo $s | tr ' ' '\n' | sort -n | awk '{a[NR]=$1} END{printf "min %d median %d max %d ms", a[1], a[int((NR+1)/2)], a[NR]}'
}
for MODE in $MODES; do
    sudo systemctl stop wpu-mgrd
    sudo sh -c "nohup $BIN daemon --isolate $MODE > /dev/shm/iso-daemon.log 2>&1 & echo \$! > /dev/shm/iso-daemon.pid"
    until grep -q socket /dev/shm/iso-daemon.log 2> /dev/null; do sleep 0.2; done
    D=$(cat /dev/shm/iso-daemon.pid)
    spy alone
    spy "victim 0 lines" victim 0 40
    spy "victim 1024 lines" victim 1024 40
    spy "duty 5/45 ms" duty 5 45 40
    echo "$MODE   hello alone: $(lat 10)"
    ./cacheprobe.wasm victim 0 30 > /dev/null & V=$!; sleep 1
    echo "$MODE   hello beside a busy program: $(lat 20)"
    kill $V; wait $V 2> /dev/null; V=
    a=$(./cacheprobe.wasm victim 1024 10 | grep -o "[0-9]* passes")
    ./cacheprobe.wasm victim 1024 10 > /tmp/v1.out & V1=$!
    ./cacheprobe.wasm victim 1024 10 > /tmp/v2.out & V2=$!
    wait $V1 $V2
    echo "$MODE   a busy program alone: $a in 10 s; two at once: $(grep -o "[0-9]* passes" /tmp/v1.out), $(grep -o "[0-9]* passes" /tmp/v2.out)"
    sudo kill $D; while sudo kill -0 $D 2> /dev/null; do sleep 0.2; done; D=
    sudo systemctl start wpu-mgrd
done
