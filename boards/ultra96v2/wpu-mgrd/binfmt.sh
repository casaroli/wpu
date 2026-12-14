#!/bin/sh
# Register (start) or remove (stop) the binfmt_misc entries for Wasm and WPU images.
set -e
B=/run/binfmt_misc
case "$1" in
start)
    grep -qw binfmt_misc /proc/modules || insmod /usr/local/lib/wpu/binfmt_misc.ko
    mkdir -p $B
    mountpoint -q $B || mount -t binfmt_misc binfmt_misc $B
    [ -e $B/wpu-wasm ] || printf '%s\n' ':wpu-wasm:M::\x00asm::/usr/local/bin/wpu-run:' > $B/register
    [ -e $B/wpu-image ] || printf '%s\n' ':wpu-image:M::WPUI::/usr/local/bin/wpu-run:' > $B/register
    ;;
stop)
    for e in wpu-wasm wpu-image; do [ -e $B/$e ] && echo -1 > $B/$e; done
    ;;
esac
