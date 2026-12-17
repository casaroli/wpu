#!/bin/bash
# r2.md §10: QUANTUM 256 against 1,024 (and 4,096) on the board, with D-081's rule 1
# in hardware (VERSION 10). Run in a directory that holds the programs (executable:
# binfmt_misc runs them through wpu-run) and pm (tools/board/stall/pm.c), with
# wpu-mgrd running. QUANTUM is written straight to the register, as the daemon sets
# it only when it starts; the script puts the daemon's value back at the end.
#
#   bash quantum_study.sh [ROUNDS] [QUANTUM ...]      default: 3 rounds, 256 1024 4096
#   ONLY=REGEX bash quantum_study.sh ...               only the programs it matches,
#                                                      and no latency part
#
# Per program and quantum: the best wall time of ROUNDS runs and the core's switches
# in that run. Then the host-call latency: writes.wasm (2,000 fd_write calls) alone
# and beside seven spin.wasm (busy contexts), per call: less nop.wasm (an empty
# _start), so that wpu-run's start and the load do not count.
set -u
ONLY=${ONLY:-}
R=${1:-3}
shift || true
QS=${*:-256 1024 4096}
cd "$(dirname "$0")"
WPU=$((0xA0000000))
reg() { local v; v=$(sudo ./pm $((WPU + $1)) ${2:-} | awk '{print $2}'); echo $((v)); }
Q0=$(reg 0x030)
trap 'reg 0x030 $Q0 > /dev/null; kill ${SPIN[@]:-} 2> /dev/null' EXIT

# Rust's threads take 2 MiB stacks from memory.grow: more than the default share of
# memory (232 pages on the board), so those ask for 32 MiB, as tools/demo/threads.sh
RUST="wpu-run --pages 512"
PROGS=(
    "./lockbench.wasm heavy 8 200000"
    "./lockbench.wasm light 8 200000"
    "./lockbench.wasm pingpong 2 100000"
    "./pthreads.wasm 8 200000"
    "$RUST ./threads.wasm 8 100000"
    "$RUST ./rayonbench.wasm sum 8 200000"
    "$RUST ./rayonbench.wasm sort 8 100000"
    "$RUST ./rayonbench.wasm rw 8 200000"
    "$RUST ./rayonbench.wasm spin 8 200000"
    "$RUST ./rayonbench.wasm cas 8 500000"
)

now() { date +%s.%N; }
sub() { awk -v a="$1" -v b="$2" 'BEGIN{printf "%.3f", a - b}'; }

# one PROG ARGS... -> "best_s switches"
one() {
    local best= bsw= i t0 t1 s0 s1 dt
    for ((i = 0; i < R; i++)); do
        s0=$(reg 0x044); t0=$(now)
        "$@" > /tmp/qs.out 2> /tmp/qs.err
        t1=$(now); s1=$(reg 0x044)
        grep -q correct /tmp/qs.out || { echo "WRONG: $*: $(cat /tmp/qs.out /tmp/qs.err)" >&2; return 1; }
        dt=$(sub "$t1" "$t0")
        if [ -z "$best" ] || awk -v a="$dt" -v b="$best" 'BEGIN{exit !(a < b)}'; then
            best=$dt bsw=$(( (s1 - s0) & 0xFFFFFFFF ))
        fi
    done
    echo "$best $bsw"
}

printf '%-52s' program
for q in $QS; do printf ' %16s' "Q=$q s/switches"; done
echo
for p in "${PROGS[@]}"; do
    [ -n "$ONLY" ] && [[ ! $p =~ $ONLY ]] && continue
    printf '%-52s' "$p"
    for q in $QS; do
        reg 0x030 "$q" > /dev/null
        r=$(one $p) || r="FAIL -"
        printf ' %16s' "${r% *}/${r#* }"
    done
    echo
done

[ -n "$ONLY" ] && exit 0
echo
# best wall time of R runs (s)
best_of() {
    local best= i t0 t1 dt
    for ((i = 0; i < R; i++)); do
        t0=$(now); ./"$@" > /dev/null; t1=$(now)
        dt=$(sub "$t1" "$t0")
        if [ -z "$best" ] || awk -v a="$dt" -v b="$best" 'BEGIN{exit !(a < b)}'; then best=$dt; fi
    done
    echo "$best"
}
# writes.wasm less nop.wasm (wpu-run's start, the load and the end), per call (us)
per_call() {
    local w n
    n=$(best_of nop.wasm); w=$(best_of writes.wasm)
    awk -v w="$w" -v n="$n" 'BEGIN{printf "%.1f", (w - n) / 2000 * 1e6}'
}

echo "host-call latency: writes.wasm (2,000 fd_write calls) less nop.wasm, us per call"
printf '%-10s %10s %14s\n' quantum alone "7 busy beside"
SPIN=()
for q in $QS; do
    reg 0x030 "$q" > /dev/null
    alone=$(per_call)
    for ((k = 0; k < 7; k++)); do ./spin.wasm & SPIN+=($!); done
    sleep 2
    beside=$(per_call)
    kill "${SPIN[@]}" 2> /dev/null; wait "${SPIN[@]}" 2> /dev/null; SPIN=()
    printf '%-10s %10s %14s\n' "$q" "$alone" "$beside"
    sleep 1
done
