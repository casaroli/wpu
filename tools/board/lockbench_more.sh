#!/bin/bash
# R2 phase 4 (docs/r2.md §8), after lockbench.sh: (1) the scheduling quantum against
# lock-heavy threads, (2) waits that go to software when programs contend for the
# WPU's 8 contexts. Run on the board in ~/wpu/demo, with wpu-mgrd running.
#
#   bash lockbench_more.sh
#
# (1) writes the WPU's QUANTUM register (instructions per slice, D-046) through
# /dev/mem while the daemon runs (it sets 256 only when it starts) and puts 256
# back at the end.
set -u
cd "$(dirname "$0")"
TIMEFORMAT='%R'

quantum() {   # quantum [N]: read, or write then read, QUANTUM (0xA0000030)
    sudo python3 - "$@" <<'EOF'
import mmap, os, struct, sys
fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
m = mmap.mmap(fd, 4096, offset=0xA0000000)
if len(sys.argv) > 1:
    m[0x30:0x34] = struct.pack("<I", int(sys.argv[1]))
print(struct.unpack("<I", m[0x30:0x34])[0])
EOF
}

best() {      # best MODE T N: the best of 3 of the program's own time
    local b= s i
    for i in 1 2 3; do
        s=$(./lockbench.wasm "$@" 2>&1 >/dev/null | sed -n 's/^lockbench: \([0-9.]*\) s.*/\1/p')
        [ -z "$b" ] || awk -v a="$s" -v b="$b" 'BEGIN{exit !(a < b)}' && b=$s
    done
    echo "$b"
}

mark() {      # a journal cursor after the daemon's earlier lines have arrived
    sleep 2
    sudo journalctl -u wpu-mgrd -n 0 --show-cursor --no-pager | sed -n 's/^-- cursor: //p'
}
ended() {     # the daemon's ended lines after cursor $1
    sudo journalctl -u wpu-mgrd --after-cursor "$1" --no-pager -o cat | grep ' ended: '
}

./lockbench.wasm light 1 1 > /dev/null 2>&1
echo "== (1) QUANTUM against lock-heavy threads (the program's time, best of 3)"
printf "%8s | %8s %8s %8s | %8s | %10s\n" QUANTUM heavy1 heavy4 heavy8 light8 pingpong2
for q in 64 256 1024 4096 16384 65536; do
    quantum "$q" > /dev/null
    printf "%8s | %8s %8s %8s | %8s | %10s\n" "$(quantum)" "$(best heavy 1 200000)" \
        "$(best heavy 4 200000)" "$(best heavy 8 200000)" "$(best light 8 200000)" \
        "$(best pingpong 2 20000)"
done
quantum 256 > /dev/null
echo "QUANTUM back to $(quantum)"

echo
echo "== (2) 4 programs at once, pingpong 4 x 20000 each: 20 threads on 8 contexts"
since=$(mark)
for k in 1 2 3 4; do ./lockbench.wasm pingpong 4 20000 > /tmp/lbm$k.out 2> /tmp/lbm$k.err & done
wait
for k in 1 2 3 4; do echo "program $k: $(cat /tmp/lbm$k.out) | $(sed 's/^lockbench: //' /tmp/lbm$k.err)"; done
ended "$since" | sed -E 's/.*ended: [^;]*; /daemon: /'

echo
echo "== (3) the same with heavy 8 x 200000 (2 programs, 18 threads)"
since=$(mark)
for k in 1 2; do ./lockbench.wasm heavy 8 200000 > /tmp/lbm$k.out 2> /tmp/lbm$k.err & done
wait
for k in 1 2; do echo "program $k: $(cat /tmp/lbm$k.out) | $(sed 's/^lockbench: //' /tmp/lbm$k.err)"; done
ended "$since" | sed -E 's/.*ended: [^;]*; /daemon: /'
