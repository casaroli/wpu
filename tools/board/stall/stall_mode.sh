#!/bin/bash
# on the board, in ~/wpu/demo: run one lockbench mode on the WPU for SECS seconds and
# count the stalls the meter (stallmeter, logging to /tmp/stallmeter.log) saw meanwhile.
#   stall_mode.sh SECS light 8 200000
cd ~/wpu/demo || exit 1
secs=$1; shift
t0=$(date +%s); end=$((t0 + secs)); n=0
while [ "$(date +%s)" -lt $end ]; do
    ./lockbench.wasm "$@" > /tmp/sm.out 2>&1
    grep -q correct /tmp/sm.out || echo "WRONG $*"
    n=$((n + 1))
done
t1=$(date +%s)
awk -v a=$t0 -v b=$t1 '/woke/ { split($1, s, "."); if (s[1] >= a && s[1] <= b && $2 == "cpu" && $3 == 0) { k++; ms += $5; if ($5 > mx) mx = $5 } }
    END { printf "%s: %d runs in %d s, %d stalls (cpu 0 late > 20 ms), longest %d ms, %d ms in all\n", c, r, b - a, k, mx, ms }' \
    c="$*" r=$n /tmp/stallmeter.log
