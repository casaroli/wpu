#!/bin/bash
# On the board, in ~/wpu/demo, with stallmeter running into /tmp/stallmeter.log: run one side of the lock benchmark alone for SECS
# seconds and count the stalls the meter logged meanwhile.  stall_cases.sh CASE SECS
cd ~/wpu/demo || exit 1
case=$1; secs=${2:-300}
t0=$(date +%s); end=$((t0 + secs)); n=0
while [ "$(date +%s)" -lt $end ]; do
    for m in "heavy 8 200000" "light 8 200000" "pingpong 4 20000"; do
        case $case in
            wamr) bin/iwasm-threads --max-threads=64 lockbench.wasm $m > /tmp/sc.out 2>&1 ;;
            wpu)  ./lockbench.wasm $m > /tmp/sc.out 2>&1 ;;
            idle) sleep 2 ;;
        esac
        [ $case = idle ] || grep -q correct /tmp/sc.out || echo "WRONG $case $m"
        n=$((n + 1))
    done
done
t1=$(date +%s)
awk -v a=$t0 -v b=$t1 '/woke/ { split($1, s, "."); if (s[1] >= a && s[1] <= b && $2 == "cpu" && $3 == 0) { k++; ms += $5; if ($5 > mx) mx = $5 } }
    END { printf "%s: %d runs in %d s, %d stalls (cpu 0 late > 20 ms), longest %d ms, %d ms in all\n", c, r, b - a, k, mx, ms }' \
    c=$case r=$n /tmp/stallmeter.log
