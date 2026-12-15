#!/bin/bash
# The board's sensors once a second, for long runs and hang hunts: time (board clock,
# UTC), the AMS temperatures (PS, PL, remote; C), the two irps5401 PMICs (mV, mA,
# m°C), MemAvailable and CmaFree (MiB), the load. Stream it to the host so it
# survives a hang:  ssh xilinx@192.168.3.1 "bash -s" < tools/board/sensors.sh > sensors.log
A=$(dirname $(grep -l ams /sys/bus/iio/devices/iio:device*/name | head -1))
t() { awk -v r=$(cat $A/in_temp$1_*_raw) 'BEGIN{printf "%.1f", (r - 36058) * 7.771514892 / 1000}'; }
H=$(for h in /sys/class/hwmon/hwmon*; do [ "$(cat $h/name)" = irps5401 ] && echo $h; done)
hdr=""
for h in $H; do for f in $h/in*_input $h/curr*_input $h/temp*_input; do
    [ -e "$f" ] || continue; l=${f%_input}_label; hdr="$hdr $(basename $h):$( [ -e $l ] && cat $l || basename ${f%_input})"; done; done
echo "# time ps pl remote |$hdr | MemAvail CmaFree load"
while true; do
    v=""
    for h in $H; do for f in $h/in*_input $h/curr*_input $h/temp*_input; do [ -e "$f" ] && v="$v $(cat $f)"; done; done
    m=$(awk '/CmaFree|MemAvailable/{printf " %d", $2/1024}' /proc/meminfo)
    echo "$(date +%T) $(t 0) $(t 2) $(t 1) |$v |$m $(cut -d' ' -f1 /proc/loadavg)"
    sleep 1
done
