#!/bin/bash
# The host side of the Ultra96 USB link (Linux with NetworkManager), once:
#   boards/ultra96v2/os/host-usbnet.sh
# A profile that matches only the board's link (by the MAC address wpu-usbnet gives
# the host's side): 192.168.3.2/24, never the default route, no DNS, connected
# automatically whenever the board appears. Every other network keeps its settings.
set -eu
NAME=ultra96-usb
HOST_MAC=02:57:50:55:00:02
sudo nmcli connection delete "$NAME" >/dev/null 2>&1 || true
sudo nmcli connection add type ethernet con-name "$NAME" \
    ethernet.mac-address "$HOST_MAC" \
    connection.autoconnect yes connection.autoconnect-priority 50 \
    ipv4.method manual ipv4.addresses 192.168.3.2/24 ipv4.never-default yes \
    ipv4.ignore-auto-dns yes ipv4.may-fail no \
    ipv6.method link-local
echo "profile $NAME added"
