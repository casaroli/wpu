#!/bin/bash
# r2.md §6, timing side channels: cacheprobe.wasm on the board (wpu-mgrd running).
# Run in a directory that holds cacheprobe.wasm, executable.
#
#   bash cacheprobe.sh
#
# 1. timer: a counting thread as the timer over loads that hit or miss;
# 2. clock: WASI's clock over 1,024 hits or misses;
# 3. spy: prime, sleep 1 ms, probe; alone, then beside a victim that loads 0, 256,
#    512 or 1,024 lines over and over.
set -u
cd "$(dirname "$0")"
V=
trap '[ -n "$V" ] && kill $V 2> /dev/null' EXIT
./cacheprobe.wasm timer 20000
./cacheprobe.wasm clock 200
echo "--- spy alone"
./cacheprobe.wasm spy 300 1000
for s in 0 256 512 1024; do
    echo "--- spy beside victim $s"
    ./cacheprobe.wasm victim $s 60 > /dev/null & V=$!
    sleep 2
    ./cacheprobe.wasm spy 300 1000
    kill $V 2> /dev/null; wait $V 2> /dev/null; V=
done
