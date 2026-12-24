#!/bin/sh
# Install wpu-mgrd, wpu-run, the converter and binfmt_misc on the board (as root),
# from a staging directory laid out by `make board-mgrd`:
#   wpu-mgr wpu.bit wpu.hwh load_bit.py binfmt_misc.ko sw/wpu/*.py sw/wpu/*.wasm tools/wpu_convert.py
#   and this directory's units and scripts.
set -e
cd "$(dirname "$0")"
L=/usr/local/lib/wpu
# the user wpu-mgrd runs as once it has opened the WPU (it starts as root)
id -u wpu >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin wpu
mkdir -p $L/sw/wpu $L/tools
install -m 755 wpu-mgr /usr/local/bin/wpu-mgr
ln -sf wpu-mgr /usr/local/bin/wpu-run
install -m 644 wpu.bit wpu.hwh load_bit.py binfmt_misc.ko $L/
install -m 755 load-bit.sh binfmt.sh $L/
install -m 644 sw/wpu/*.py sw/wpu/*.wasm $L/sw/wpu/
install -m 644 tools/wpu_convert.py $L/tools/
install -m 644 wpu-mgrd.service wpu-binfmt.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable wpu-binfmt.service wpu-mgrd.service
systemctl restart wpu-binfmt.service
systemctl restart wpu-mgrd.service
