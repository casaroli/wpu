#!/bin/bash
# Host side of a board soak (docs/hardware/ultra96-v2.md, "If the board hangs").
#
#   tools/board/soak_watch.sh DIR [HOURS]      (default 8 hours; fractions allowed)
#
# Streams the console (/dev/ttyUSB1), `dmesg -w` and tools/board/sensors.sh into DIR,
# runs tools/board/soak.sh on the board, and pings the board every 5 s. When three pings
# in a row fail it runs tools/board/stall_probe.py once, into DIR/probe, before anything
# resets the board, and stops. DIR/events.log has one line per event.
# PROBE_ARGS (environment) is passed on to the probe, e.g. PROBE_ARGS="--stages DDR=0x100000".
set -u
DIR=$1; HOURS=${2:-8}; BOARD=${BOARD:-xilinx@192.168.3.1}; IP=${BOARD#*@}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$DIR"; cd "$DIR"
ev() { echo "$(date +%T) $*" | tee -a events.log; }
scp -q "$ROOT/tools/board/soak.sh" "$BOARD:wpu/demo/soak.sh" || { ev "cannot copy soak.sh"; exit 1; }
ssh "$BOARD" 'sudo dmesg -n 8' || true
stty -F /dev/ttyUSB1 115200 raw -echo 2>/dev/null
cat /dev/ttyUSB1 > console.log 2>&1 & P1=$!
# dmesg -w writes only when the kernel logs, so it would outlive its ssh session: its
# pid (sudo's, which passes a signal on) is kept on the board to stop it at the end
DPID=/tmp/wpu-soak-dmesg.pid
ssh -o ServerAliveInterval=5 -o ServerAliveCountMax=4 "$BOARD" "echo \$\$ > $DPID; exec sudo dmesg -w" > dmesg.log 2>&1 & P2=$!
ssh -o ServerAliveInterval=5 -o ServerAliveCountMax=4 "$BOARD" 'bash -s' < "$ROOT/tools/board/sensors.sh" > sensors.log 2>&1 & P3=$!
timeout "$(awk -v h="$HOURS" 'BEGIN { printf "%d", h * 3600 }')" ssh -o ServerAliveInterval=5 -o ServerAliveCountMax=4 "$BOARD" 'bash wpu/demo/soak.sh' > soak.log 2>&1 & P4=$!
ev "soak started for $HOURS h (loggers $P1 $P2 $P3, soak $P4)"
miss=0
while kill -0 $P4 2>/dev/null; do
    if ping -c 1 -W 2 "$IP" > /dev/null 2>&1; then miss=0; else miss=$((miss + 1)); fi
    if [ $miss -ge 3 ]; then
        ev "BOARD LOST: three pings failed; running the stall probe"
        "$ROOT/.venv/bin/python" "$ROOT/tools/board/stall_probe.py" --board "$IP" --out probe $PROBE_ARGS >> events.log 2>&1
        ev "PROBE DONE"
        break
    fi
    sleep 5
done
kill -0 $P4 2>/dev/null || ev "soak ended: $(tail -1 soak.log)"
kill $P1 $P2 $P3 $P4 2>/dev/null
ssh -o ConnectTimeout=5 "$BOARD" "p=\$(cat $DPID 2>/dev/null) && sudo kill \$p 2>/dev/null; rm -f $DPID" || true
ev "EXIT"
