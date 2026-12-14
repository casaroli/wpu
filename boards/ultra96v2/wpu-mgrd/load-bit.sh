#!/bin/bash
# Load the WPU bitstream through PYNQ (it sets the PL clocks from the .hwh).
set -e
source /etc/profile.d/pynq_venv.sh
source /etc/profile.d/xrt_setup.sh
cd /usr/local/lib/wpu
python3 load_bit.py wpu.bit
