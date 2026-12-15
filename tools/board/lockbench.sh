#!/bin/bash
# R2 phase 4 (docs/r2.md §8): lockbench.wasm on WAMR's interpreter (wasi-threads
# build) and on the WPU, for 1 to 8 threads. Run on the board in ~/wpu/demo after
# `make board-demo` (it installs lockbench.wasm and bin/iwasm-threads).
#
#   bash lockbench.sh [ROUNDS]     each case ROUNDS times (default 3), the best kept
#
# Columns: the program's own time of the threaded part (from the first
# pthread_create to the last join), the process's CPU time, and for the WPU what
# the daemon logged for the run: host calls, waits kept in software, threads woken
# by the host. pingpong also gives the time a hop and its own wait/notify counts.
set -u
R=${1:-3}
cd "$(dirname "$0")"
IWASM=bin/iwasm-threads
TIMEFORMAT='%U %S'

# one RUNNER MODE T N: the best of R runs -> "secs cpu stderr-line"
one() {
    local runner=$1 best= bcpu= bline= i t line cpu
    shift
    for ((i = 0; i < R; i++)); do
        if [ "$runner" = wamr ]; then
            t=$( { time $IWASM --max-threads=64 lockbench.wasm "$@" > /tmp/lb.out 2> /tmp/lb.err; } 2>&1 )
        else
            t=$( { time ./lockbench.wasm "$@" > /tmp/lb.out 2> /tmp/lb.err; } 2>&1 )
        fi
        grep -q correct /tmp/lb.out || { echo "WRONG: $runner $*: $(cat /tmp/lb.out /tmp/lb.err)" >&2; return 1; }
        line=$(grep '^lockbench:' /tmp/lb.err)
        local s=${line#lockbench: }; s=${s%% s*}
        cpu=$(awk -v t="$t" 'BEGIN{split(t, a, " "); printf "%.3f", a[1] + a[2]}')
        if [ -z "$best" ] || awk -v a="$s" -v b="$best" 'BEGIN{exit !(a < b)}'; then
            best=$s bcpu=$cpu bline=$line
        fi
    done
    echo "$best $bcpu $bline"
}

# the daemon's line for the last run: host calls, waits kept, woken by the host
daemon_last() {
    sudo journalctl -u wpu-mgrd --since '-30 s' --no-pager -o cat | grep ' ended: ' | tail -1 |
        sed -E 's/.* ([0-9]+) host calls, ([0-9]+) swaps; ([0-9]+) threads spawned, ([0-9]+) waits kept, ([0-9]+) woken by the host, ([0-9]+) timed out.*/\1 hc, \4 kept, \5 host-woken, \6 t\/o, \2 swaps/'
}

./lockbench.wasm light 1 1 > /dev/null 2>&1     # converted and cached before timing
printf "%-9s %2s %7s | %9s %9s | %9s %9s | %s\n" mode T N "WAMR s" "WAMR cpu" "WPU s" "WPU cpu" \
    "WPU: daemon (host calls, software waits)"
for mode in heavy light pingpong; do
    case $mode in pingpong) N=20000; TS="2 4 8" ;; *) N=200000; TS="1 2 4 8" ;; esac
    for T in $TS; do
        read -r ws wc wl < <(one wamr $mode "$T" "$N") || exit 1
        read -r ps pc pl < <(one wpu $mode "$T" "$N") || exit 1
        d=$(daemon_last)
        printf "%-9s %2s %7s | %9s %9s | %9s %9s | %s\n" $mode "$T" "$N" "$ws" "$wc" "$ps" "$pc" "$d"
        if [ $mode = pingpong ]; then
            echo "            WAMR: ${wl#lockbench: }"
            echo "            WPU:  ${pl#lockbench: }"
        fi
    done
done
