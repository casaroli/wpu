#!/bin/bash
# The demo (docs/demo.md): one WebAssembly program, three ways to run it on the
# Ultra96, and what each costs the ARM cores.
#
#   ./compare.sh [N [ROUNDS [COPIES]]]
#       N       count the primes below N               (default 3000000)
#       ROUNDS  sieve that many times, for longer runs  (default 10)
#       COPIES  also run that many at once              (default 4; 1: skip)
#
# For each runner: wall time, the CPU time of the process (user + sys), and the CPU
# busy on the whole board during the run (all 4 cores, from /proc/stat, so it also
# counts wpu-mgrd's share). Run it in ~/wpu/demo on the board.
set -u
N=${1:-3000000}
ROUNDS=${2:-10}
COPIES=${3:-4}
cd "$(dirname "$0")"
PROG=primecount.wasm
WASMTIME=bin/wasmtime
IWASM=bin/iwasm

# CPU jiffies: busy and total, over all cores
cpu() { awk '/^cpu /{b=$2+$3+$4+$7+$8+$9; t=b+$5+$6; print b, t}' /proc/stat; }
busy() { awk -v b=$(($3 - $1)) -v t=$(($4 - $2)) 'BEGIN{printf "%.0f", t ? 100 * b / t : 0}'; }
ms() { echo $(( ($(date +%s%N) - $1) / 1000000 )); }

# run LABEL CMD...: one run, one line of the table
run() {
    local label=$1; shift
    local b0 t0 b1 t1 tm u sy
    read -r b0 t0 < <(cpu)
    local s=$(date +%s%N)
    local TIMEFORMAT='%U %S'
    tm=$( { time "$@" > /tmp/demo.out 2>/dev/null; } 2>&1 )
    local e=$(ms "$s")
    read -r b1 t1 < <(cpu)
    read -r u sy <<< "$tm"
    local proc=$(awk -v u="$u" -v s="$sy" 'BEGIN{printf "%d", (u + s) * 1000}')
    printf "%-22s %8d ms %10d ms %9s %%   %s\n" "$label" "$e" "$proc" "$(busy $b0 $t0 $b1 $t1)" \
        "$(head -c 52 /tmp/demo.out)"
}

# many LABEL CMD...: COPIES at once
many() {
    local label=$1; shift
    local b0 t0 b1 t1
    read -r b0 t0 < <(cpu)
    local s=$(date +%s%N)
    local pids=()
    for _ in $(seq "$COPIES"); do "$@" > /dev/null 2>&1 & pids+=($!); done
    wait "${pids[@]}"
    local e=$(ms "$s")
    read -r b1 t1 < <(cpu)
    printf "%-22s %8d ms %13s %9s %%\n" "$label" "$e" "" "$(busy $b0 $t0 $b1 $t1)"
}

echo "primecount $N, $ROUNDS rounds, on the Ultra96"
echo "(4 x Cortex-A53 @ 1.2 GHz; the WPU: one core @ 100 MHz in the FPGA)"
echo
printf "%-22s %11s %13s %11s   %s\n" "runner" "wall" "CPU (process)" "board busy" "output"
run "wasmtime (JIT)"      $WASMTIME run $PROG "$N" "$ROUNDS"
run "WAMR (interpreter)"  $IWASM $PROG "$N" "$ROUNDS"
run "WPU (./primecount)"  ./$PROG "$N" "$ROUNDS"
if [ "$COPIES" -gt 1 ]; then
    echo
    echo "$COPIES at once:"
    many "wasmtime x$COPIES"  $WASMTIME run $PROG "$N" "$ROUNDS"
    many "WAMR x$COPIES"      $IWASM $PROG "$N" "$ROUNDS"
    many "WPU x$COPIES"       ./$PROG "$N" "$ROUNDS"

    echo
    echo "side by side: one on the WPU while wasmtime runs $COPIES on the ARM cores"
    s=$(date +%s%N)
    ./$PROG "$N" "$ROUNDS" > /dev/null 2>&1 &
    w=$!
    many "  wasmtime x$COPIES"  $WASMTIME run $PROG "$N" "$ROUNDS"
    wait $w
    printf "%-22s %8d ms   (the WPU's run, start to end)\n" "  WPU x1" "$(ms "$s")"
fi
echo
echo "board busy: the share of all 4 ARM cores in use during the run (100 % = all four)."
