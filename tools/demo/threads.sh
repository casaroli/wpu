#!/bin/bash
# The threads demo (docs/demo.md §5, R2): two threaded programs on WAMR's interpreter
# (built with wasi-threads) and on the WPU (each thread in a hardware context of its
# own), and what each costs the ARM cores. Wasmtime is not here: it dropped
# wasi-threads (v51: "the `-Sthreads` flag is no longer supported").
#
#   ./threads.sh [T [N]]
#       T  pthreads workers (default 4); the Rust program gets 2T threads
#       N  items (default 200000); the Rust program gets N/2
#
# pthreads (C, wasi-libc): one mutex taken per item, so the threads contend all the
# time. Rust (std::thread): an atomic counter, a channel, a Mutex<HashMap>, a
# barrier; each thread's stack (2 MiB by default) comes from the program's memory,
# so it asks the WPU for 32 MiB (--pages 512). Run it in ~/wpu/demo on the board.
set -u
T=${1:-4}
N=${2:-200000}
cd "$(dirname "$0")"
IWASM=bin/iwasm-threads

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
    printf "%-24s %8d ms %10d ms %9s %%   %s\n" "$label" "$e" "$proc" "$(busy $b0 $t0 $b1 $t1)" \
        "$(head -c 60 /tmp/demo.out)"
}

R=$((2 * T))
echo "threads on the Ultra96: pthreads $T x $N items, Rust $R x $((N / 2)) items"
echo "(4 x Cortex-A53 @ 1.2 GHz; the WPU: one core @ 100 MHz in the FPGA, 8 contexts)"
echo
printf "%-24s %11s %13s %11s   %s\n" "runner" "wall" "CPU (process)" "board busy" "output"
# each program once first: wpu-run converts a .wasm on its first run and caches it
./pthreads.wasm 1 1 > /dev/null 2>&1
/usr/local/bin/wpu-run --pages 512 ./threads.wasm 1 1 > /dev/null 2>&1
run "WAMR  pthreads (C)"  $IWASM pthreads.wasm "$T" "$N"
run "WPU   pthreads (C)"  ./pthreads.wasm "$T" "$N"
run "WAMR  Rust threads"  $IWASM --max-threads=64 threads.wasm "$R" $((N / 2))
run "WPU   Rust threads"  /usr/local/bin/wpu-run --pages 512 ./threads.wasm "$R" $((N / 2))
echo
echo "board busy: the share of all 4 ARM cores in use during the run (100 % = all four)."
