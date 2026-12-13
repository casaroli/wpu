#!/bin/bash
# Install the board side of the USB link (wpu-usbnet) on the Ultra96, from the host:
#   boards/ultra96v2/os/install.sh [user@board]     (default: xilinx@192.168.0.188, Wi-Fi)
# It takes effect at the next boot (the gadget is bound only at boot).
set -eu
B=${1:-xilinx@192.168.0.188}
D=$(cd "$(dirname "$0")" && pwd)
scp -q "$D/wpu-usbnet" "$B:/tmp/wpu-usbnet"
ssh "$B" 'set -e
sudo install -m 0755 /tmp/wpu-usbnet /usr/local/bin/wpu-usbnet
rm -f /tmp/wpu-usbnet
sudo mkdir -p /etc/systemd/system/usbgadget.service.d
printf "[Service]\nExecStart=\nExecStart=/usr/local/bin/wpu-usbnet\n" |
    sudo tee /etc/systemd/system/usbgadget.service.d/wpu.conf >/dev/null
sudo systemctl daemon-reload
echo "installed; reboot the board to use it"'
