#!/usr/bin/env bash
# List the JTAG chain and debug targets of the connected board using xsdb.
set -eo pipefail
XILINX_ROOT="${XILINX_ROOT:-$HOME/Xilinx/2025.1}"
# shellcheck disable=SC1091
source "$XILINX_ROOT/Vivado/settings64.sh"
tcl=$(mktemp --suffix=.tcl)
trap 'rm -f "$tcl"' EXIT
cat > "$tcl" <<'TCL'
connect
puts "== targets ==";      puts [targets]
puts "== jtag targets =="; puts [jtag targets]
disconnect
TCL
xsdb "$tcl" 2>&1 | grep -v -E '^(\*|INFO:|$|attempting)'
