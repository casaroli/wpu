"""Load the WPU bitstream with PYNQ (clocks from the .hwh) and exit; the native
manager (wpu-mgr) then takes the WPU over. Run as root in the PYNQ environment.

It also switches the PS's DDR QoS throttle off (D-084): the board's boot image
applies the Ultra96-v2 preset, whose throttle holds the A53s' writes until a read
reaches the DDR controller, which stalled the board (docs/r2.md section 4)."""
import sys
from pynq import MMIO, Overlay

QOS_CTRL = 0xFD090004   # DDR_QOS_CTRL.QOS_CTRL: per-port throttle enables (UG1087)

ov = Overlay(sys.argv[1] if len(sys.argv) > 1 else "wpu.bit")
ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
print(f"loaded; WPU at {ip['phys_addr']:#x} + {ip['addr_range']:#x}")
qos = MMIO(QOS_CTRL, 4)
was = qos.read(0)
qos.write(0, 0)
now = qos.read(0)
if now != 0:
    sys.exit(f"DDR QoS throttle: QOS_CTRL reads {now:#x} after writing 0 (was {was:#x})")
print(f"DDR QoS throttle off (QOS_CTRL was {was:#x})")
