#!/usr/bin/env python3
"""Run shell commands on the Ultra96 over the UART console and print the output.

Usage:
    tools/board/uart.py "uname -a" "ip -br addr"
    tools/board/uart.py --port /dev/ttyUSB1 --timeout 5 "dmesg | tail"

Each command is sent followed by a unique end marker, and the output is read
until the marker shows up (or the timeout expires). This assumes a logged-in
shell on the console, which is the PYNQ default.
"""
import argparse
import re
import sys
import time
import uuid

import serial

DEFAULT_PORT = "/dev/serial/by-id/usb-Xilinx_JTAG+Serial_1234-oj1-if01-port0"
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def run(ser, cmd, timeout):
    marker = f"__END_{uuid.uuid4().hex[:8]}__"
    ser.reset_input_buffer()
    # The marker is split in the echoed command, so only the real output matches.
    ser.write(f"{cmd}; echo {marker[:6]}''{marker[6:]}\r".encode())
    buf = b""
    deadline = time.time() + timeout
    while time.time() < deadline:
        buf += ser.read(ser.in_waiting or 1)
        if marker.encode() in buf:
            break
    text = ANSI.sub("", buf.decode(errors="replace")).replace("\r", "")
    found = marker in text
    text = text.split(marker, 1)[0]                   # drop everything after the marker
    out = text.split("\n", 1)[1] if "\n" in text else ""  # drop the echoed command line
    return out.strip(), found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default=DEFAULT_PORT)
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--timeout", type=float, default=10.0)
    ap.add_argument("commands", nargs="+")
    a = ap.parse_args()
    with serial.Serial(a.port, a.baud, timeout=0.1) as ser:
        ser.write(b"\r")
        time.sleep(0.3)
        ok_all = True
        for c in a.commands:
            out, ok = run(ser, c, a.timeout)
            ok_all &= ok
            print(f"$ {c}\n{out}" + ("" if ok else "\n[timeout]"))
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
