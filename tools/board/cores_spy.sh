#!/bin/bash
# What a program on one core sees of a program on the other (r4.md §8, D-113). On the board,
# with the two-core build:
#
#   cores_spy.sh WPU_MGR [MODE...]         (modes: slots users, by default)
#
# in a directory with cacheprobe.wasm, built for the smaller cache:
#   clang --target=wasm32-wasip1-threads -pthread -O2 -DSETS=512 -Wl,--max-memory=67108864 ...
#
# For each mode it runs wpu-mgrd with that daemon binary. A victim, as the user nobody, copies memory
# in the even seconds and sleeps in the odd ones; the spy, as this user, times loads that
# miss its cache for 40 s. A difference between odd and even seconds that is several times its error
# is a leak. The last lines say which core each ran on. The service is as before afterwards.
set -eu
mgr=$(realpath "$1"); shift
[ $# -gt 0 ] || set -- slots users
drop=/run/systemd/system/wpu-mgrd.service.d/zz-cores-spy.conf
cache=$(mktemp -d); chmod 755 "$cache"; mkdir "$cache/nobody"; sudo chown nobody "$cache/nobody"
restore() { sudo rm -f "$drop"; sudo systemctl daemon-reload; sudo systemctl restart wpu-mgrd; }
trap restore EXIT
victim() { sudo -u nobody env HOME="$cache/nobody" XDG_CACHE_HOME="$cache/nobody" ./cacheprobe.wasm "$@"; }
for mode in "$@"; do
    echo "== --isolate $mode"
    sudo mkdir -p "${drop%/*}"
    printf '[Service]\nExecStart=\nExecStart=%s daemon --isolate %s\n' "$mgr" "$mode" | sudo tee "$drop" >/dev/null
    sudo systemctl daemon-reload; sudo systemctl restart wpu-mgrd
    victim clock 5 >/dev/null; ./cacheprobe.wasm clock 5 >/dev/null      # (converted before the clock runs)
    since=$(date '+%F %T')
    victim phases 43 >/dev/null & sleep 0.5; ./cacheprobe.wasm trace 40; wait
    sudo journalctl -u wpu-mgrd --no-pager -o cat --since "$since" | grep -oE 'uid [0-9]+ p[0-9]+ core [0-9]+: started'
done
