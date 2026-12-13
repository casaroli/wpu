"""Load the WPU bitstream with PYNQ (clocks from the .hwh) and exit; the native
manager (wpu-mgr) then takes the WPU over. Run as root in the PYNQ environment."""
import sys
from pynq import Overlay
ov = Overlay(sys.argv[1] if len(sys.argv) > 1 else "wpu.bit")
ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
print(f"loaded; WPU at {ip['phys_addr']:#x} + {ip['addr_range']:#x}")
