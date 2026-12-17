#!/bin/sh
# rings.sh ROUNDS [RINGS] [DELAY]: RINGS lockbench ping-pong programs of 4 threads at
# once (started DELAY s apart; default 0), ROUNDS times; one line per round with each
# program's own time in s. Run from a directory holding lockbench.wasm.
R=${1:-20}; K=${2:-4}; D=${3:-0}
out=/tmp/rings.$$
mkdir -p $out
for r in $(seq 1 "$R"); do
  t0=$(date +%s%N)
  for k in $(seq 1 "$K"); do
    ./lockbench.wasm pingpong 4 20000 < /dev/null > $out/ring$k.out 2> $out/ring$k.err &
    [ "$D" != 0 ] && sleep "$D"
  done
  wait
  t1=$(date +%s%N)
  line="round $r: wall $(( (t1 - t0) / 1000000 )) ms;"
  for k in $(seq 1 "$K"); do
    s=$(sed -n 's/^lockbench: \([0-9.]*\) s.*/\1/p' $out/ring$k.err)
    grep -q correct $out/ring$k.out || s="BAD($(tail -c 120 $out/ring$k.err | tr '\n' ' '))"
    line="$line $s"
  done
  echo "$line"
done
rm -r $out
