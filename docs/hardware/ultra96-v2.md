# Ultra96-v2 bring-up notes

First connected 2026-12-11.

## Board
- Avnet Ultra96-v2, Zynq UltraScale+ **xczu3eg-sbva484-1-i**: 4× Cortex-A53,
  2× Cortex-R5F, Mali-400 GPU and PL fabric. 2 GB LPDDR4.
- PL resources: 70,560 LUTs, 141,120 FFs, 216 BRAM36, 360 DSP, no URAM.
- Vivado board part: `avnet-tria:ultra96v2:part0:1.3` (installed with Vivado 2025.1).

## Host toolchain
- Vivado / Vitis 2025.1 at `~/Xilinx/2025.1`. Run
  `source ~/Xilinx/2025.1/Vivado/settings64.sh`.
- FTDI/Digilent udev rules are installed (`/etc/udev/rules.d/52-xilinx-*.rules`).
- The user is in `dialout`, and pyserial 3.5 is available.

## Connections

| Link | Host device | Notes |
|---|---|---|
| JTAG | FT2232H interface 0 (`/dev/ttyUSB0` until hw_server claims it) | Avnet USB-to-JTAG/UART Pod V1, serial `1234-oj1` |
| UART console | `/dev/ttyUSB1`, 115200 8N1 | `/dev/serial/by-id/usb-Xilinx_JTAG+Serial_1234-oj1-if01-port0` |
| USB gadget Ethernet | `enx56af18b3aa3c`, host gets 192.168.3.10x by DHCP from the board | Board `usb0` = **192.168.3.1**; `ssh xilinx@192.168.3.1` (key auth works). Gadget shows as `03fd:010c Xilinx PYNQ-USB`. Micro-USB 3.0 cable plugged **straight into the laptop**; the JTAG pod is on the Genesys hub. |
| Wi-Fi | `wlan0` on the board (WILC3000, **2.4 GHz only**) | Configured 2026-12-12: joins the local 2.4 GHz network at boot (`/etc/network/interfaces.d/wlan0`, `auto wlan0`; hashed key in `/etc/wpa_supplicant.conf`, mode 600, not in this repo). DHCP; it got **192.168.0.188**. Use `make ... BOARD=xilinx@192.168.0.188` when the USB gadget link is down |

### Operational rules (learned the hard way)
- **Never unbind/rebind `/sys/kernel/config/usb_gadget/g/UDC` to "fix" the link.**
  On this kernel (5.15.19-xilinx-v2022.1) it can wedge the dwc3 controller: the
  gadget stays "bound" but never pulls up D+, so no host sees it. **Power-cycle the
  board instead.**
- **The board has no RTC.** After each boot, set the clock with
  `ssh xilinx@192.168.3.1 "sudo date -u -s '$(date -u '+%F %T')'"`.
- **ModemManager on the laptop probes `/dev/ttyUSB1` with "AT" commands**, which
  types into the board's console. **Fixed (2026-12-11)** with the udev rule
  `tools/host/77-mm-ignore-ultra96-pod.rules`, installed in `/etc/udev/rules.d/`.
  It sets `ID_MM_DEVICE_IGNORE=1` for 0403:6010. To reinstall:
  `sudo cp tools/host/77-mm-ignore-ultra96-pod.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger && sudo systemctl restart ModemManager`
- **If the board hangs** (for example after reading an unmapped PL address such as
  0xA0000000 with no bitstream loaded), recover over JTAG with xsdb:
  `connect; targets -set -filter {name =~ "PSU"}; rst -por`
  Before resetting, gather the evidence the reset wipes: the console (`/dev/ttyUSB1`),
  and in xsdb, for each `Cortex-A53 #n`, `stop` and `rrd pc`. A healthy core halts at
  once; "Cannot halt processor core, timeout" on all four means each waits for a
  memory access that never completes (a stalled bus or DDR path, not a kernel crash),
  and `rrd pc` then still gives a sampled PC (look it up in `/proc/kallsyms` after the
  reboot; the kernel is not randomized). The journal is persistent (`journalctl -b -1`),
  but its last ~30 s before a hang may be missing. Every hang so far (15 and 16 Dec
  2026, `r2.md` §4) was a DDR stall in the PS: writes from the CCI stuck at DDR
  controller ports 1 and 2, ended by any read that reaches the controller. Their cause
  is the PS's DDR QoS controller: its write throttle, which the Ultra96-v2 preset (and
  PYNQ's boot image) switches on, holds the CCI's writes once the write queue is
  nearly full and lets go only on a read. The boot leaves QOS_CTRL (0xFD090004) at
  0x003fffff; `load_bit.py`, which wpu-mgrd runs at every start, writes 0 (D-084), so
  check it if the daemon did not start. If the board stops anyway, look
  through the debug port first and wait before touching memory:
  `tools/board/stall_probe.py` does that, reads the DDR controller's port state and
  the WPU's, then touches one thing at a time (`--stages`), pinging after each, and
  reads the kernel log out of DDR. Soaks run under `tools/board/soak_watch.sh`, which
  starts the probe as soon as the board stops answering; `tools/board/stall/` has the
  stall meter and the load cases. A probe stage that writes DDR gets stuck itself and
  leaves the DAP's AXI port in error ("AXI AP transaction error" in `targets`); the PSU
  target is then gone, and the reset goes through the DAP:
  `targets -set -filter {name =~ "DAP*"}; rst -por`. devmem2's `w` is a 64-bit access
  on this aarch64 build and faults at any address that is 4 mod 8; use
  `tools/board/stall/pm.c` for PS registers. More evidence before the reset, all reads:
  - `rrd pc` on a core that will not halt gives a sampled PC. Take it before halting
    any other core: halting one makes the others wait for it (the second hang's later
    samples were `smp_call_function_single`, waiting for the halted #0).
  - Memory and the PL through the JTAG AXI port, which bypasses the cores:
    `targets -set -filter {name =~ "PSU"}; mrd -force -arm-ap 0 <addr>`. Plain
    `mrd -force` tries to flush the caches through a halted core and fails. The WPU's
    registers sit at 0xA000_0000 (`core.md`): STATE of context c at
    0xA000_1008 + 0x100·c.
  - The PS's error registers: PMU_GLOBAL.ERROR_STATUS_1/2 (0xFFD80530, 0xFFD80540),
    the CCI-400's imprecise error (0xFD6E0010), HP0's AFI status (0xFD380E00).
  - Long runs: stream the console (`/dev/ttyUSB1`, after `dmesg -n 8` on the
    board), `dmesg -w` and `tools/board/sensors.sh` to the host over ssh.
  - The kernel log lives in DDR even when nothing reaches the console:
    `stall_probe.py` reads it at this kernel's fixed addresses (5.15.19-xilinx-v2022.1:
    `printk_info[2048]` at 0x015E7E40, descriptors at 0x01613E40, the 64 KiB text ring
    at 0x016D32E0) and decodes it. `--parse DIR` decodes a saved dump.
  - A53 debug registers through the APB-AP (`mrd -force -arm-ap 1`), core n at
    0x80410000 + 0x100000·n: EDPRSR (+0x314), EDSCR (+0x088; bit 25 is PipeAdv, set
    again after clearing it through EDRCR +0x090 if the core runs), EDPCSR (+0x0A0 low,
    +0x0AC high, a 64-bit sampled PC). `rrd pc` gives only the low 32 bits. The daemon
    is static and not position-independent (code at 0x234000), so a user PC can be
    looked up in its binary with `llvm-objdump -d`.
- **The USB 2.0 link to the onboard hub drops once a boot** ("usb usb1-port1: disabled
  by hub (EMI?), re-enabling..."), between 14 s and 7 h after boot, and stays down until
  the next boot; the SuperSpeed side stays up. It matters because the USB host's poll
  of that hub (every 256 ms) is what ended the PS's DDR stalls while the QoS throttle
  was on (`r2.md` §4): after the drop a stall froze the board until another master
  read DDR (a JTAG `mrd -force -arm-ap 0` of any DDR address, or of the WPU's memory
  window at 0xA8000000 + n). With the throttle on, do not unbind the USB host
  controller (`ff9e0000.usb1`): that removes the poll too, and every soak then froze
  within minutes. With it off (QOS_CTRL 0), a 30-minute soak ran clean without it.
- **`/dev/mem` reaches RAM on this kernel** (`CONFIG_STRICT_DEVMEM` is off), so a
  register tool with a wrong address writes into whatever page the kernel has there.
  On 17 Dec 2026 `pm r 0x004` (pm takes `ADDR [VALUE]`) wrote 4 to physical address 0,
  which held the root filesystem's cached group descriptors: group 0's block bitmap
  pointer went from 1027 to 4. ext4 had not used it yet (the descriptor's checksum
  still matched 1027), so writing 1027 back and flushing the journal repaired it; the
  next mount checked every descriptor clean. `pm` now takes only whole numbers and
  refuses any address in a "System RAM" range of `/proc/iomem`.
- **Never freeze the root filesystem with one sudo and thaw it with another.** Every
  `sudo` writes to `/` before running its command, so on a frozen root the thawing
  `sudo fsfreeze -u /` hangs in D state, and so do journald and every later sudo.
  Freeze and thaw in one root shell (`sudo sh -c 'fsfreeze -f / && fsfreeze -u /'`).
  If it happens anyway: SysRq allows only sync, remount and reboot (`kernel.sysrq` =
  176), and a frozen ext4 is clean on disk, so reboot from the UART: a break on
  `/dev/ttyUSB1`, then `b` (pyserial `send_break()`, then `write(b"b")`).

### USB gadget troubleshooting (2026-12-11), resolved
- Host: the Genesys hub (USB 2 side `1-1`, USB 3 side `4-1`) shows only the JTAG
  pod on `1-1` port 2. Every other port is `not attached`.
- Board: `/sys/class/udc/fe200000.usb/state` = `not attached`, meaning no VBUS from
  a host. The gadget `g` is bound to the UDC with functions `rndis.usb0`,
  `acm.usb0` and `mass_storage.ms0`.
- The host has `rndis_host` and `cdc_ether`, so drivers are not the problem.
- After both ends were replugged, the host logged **no USB event at all**, and the
  board's UDC still said `not attached`. So VBUS never reaches the board's
  micro-USB 3.0 device port: suspect the cable (charge-only or worn) or the hub
  port.
- Side effect seen on the board during the replug: its *host-side* onboard hub
  (USB5744; USB2 half `0424:2744` plus hub controller `0424:2740`) was "disabled
  by hub (EMI?)" and disconnected. Its USB3 half (`0424:5744`) is still there.
  This only affects the board's USB-A ports; a reboot restores it.
- Deeper check (same day): the board's dwc3 debugfs shows `mode: device`,
  `link_state: Disconnected`. Unbinding and rebinding the gadget
  (`echo '' > g/UDC; echo fe200000.usb > g/UDC`) works but changes nothing. It
  logs a harmless `dwc3_stop_active_transfer` WARN (a -ETIMEDOUT on teardown, with
  no link up).
- The host's kernel journal, going back to 2025-08 (36 boots), has **never**
  logged the gadget (vendor 0x03fd), so this Linux install has never enumerated it.
- My conclusion at the time ("physical link problem") was **wrong**. The
  controller was wedged; the rebind above at ~971 s probably caused or prolonged
  it, and it behaved the same with the hub and with a direct connection.
  **A power-cycle of the board fixed it.** Afterwards the host enumerated `PYNQ-USB`
  and got 192.168.3.104, and SSH works. Once it enumerates,
  expect an RNDIS network device plus a `/dev/ttyACM*` and a mass-storage device
  on the host.

JTAG scan (`tools/board/jtag_scan.sh`):
```
1  Avnet USB-to-JTAG/UART Pod V1 1234-oj1A
   2  xczu3 (idcode 14710093 irlen 12 fpga)
   3  arm_dap (idcode 5ba00477 irlen 4)
```
and the targets PS TAP / PMU / PL.

## What PYNQ is
PYNQ is an open-source AMD/Xilinx project with three parts:
- an **Ubuntu-based Linux image** for Zynq boards; ours is based on Ubuntu 22.04;
- a **Python library** to drive the PL:
  - `Overlay("x.bit")` loads a new hardware design at run time in about a second,
    without rebooting;
  - `MMIO` reads and writes registers;
  - `allocate()` gives physically contiguous, DMA-able buffers from CMA, with a
    known physical address;
  - interrupts are delivered to Python (asyncio);
- **Jupyter** in the browser: <http://192.168.3.1:9090> (default password `xilinx`).

For us it means: build a bitstream on the laptop, copy it to the board, and drive
it from Python within seconds, with no custom Linux (PetaLinux) build per
hardware change. It is a **development tool, not a product platform**. Its kernel
is from 2022, and Python is slow for performance-critical work, hence a Rust
manager later (D-010). The Kria KV260 also runs PYNQ (Kria-PYNQ), so the workflow
carries over.

## Software on the SD card
- **PYNQ 3.0.1** ("PynqLinux 3.0 Belfast"), kernel `5.15.19-xilinx-v2022.1`, aarch64.
- Auto-logged-in shell on the UART as `xilinx` (default password `xilinx`).
- Root on `/dev/mmcblk0p2`, 59 GB (48 GB free). About 1.7 GB RAM available.
- **CMA pool: 128 MB** (`CmaTotal: 131072 kB`), the source of `pynq.allocate()` buffers.
- Jupyter listens on port **9090**, and a web server on port 80.
- USB gadget configfs `g` on UDC `fe200000.usb`.

## Ways to load our hardware
1. **PYNQ Overlay (preferred for iteration).** Build the Vivado block design (Zynq
   MPSoC + our IP), then copy `design.bit` and `design.hwh` (same basename) to the
   board and run:
   ```python
   from pynq import Overlay
   ol = Overlay("/home/xilinx/wpu/wpu.bit")
   ol.wpu_0.write(0x0, 1)   # AXI-Lite registers
   ```
   No PetaLinux rebuild is needed. Use `pynq.allocate` for DMA-able buffers shared
   with the PL.
2. **JTAG** from Vivado Hardware Manager or xsdb (`fpga -file x.bit`). This works
   even with Linux running, but PYNQ won't know the PL changed. Good for ILA
   debugging.
3. Later: a bare-metal or R5 trusted manager via Vitis if we want a smaller trusted
   computing base than Linux.

## Tools in this repo
- `tools/board/uart.py`: send shell commands over the UART and print the output.
- `tools/board/jtag_scan.sh`: list the JTAG chain and targets with xsdb.

## M0 "hello PL" result (2026-12-11)
- `make hello` builds `build/ultra96v2/hello/hello.{bit,hwh}` in about 10 minutes
  (4 jobs): 907 LUTs, 1110 FFs (mostly the PS SmartConnect), WNS +6.27 ns at 100 MHz.
- `make hello-board` copies it to `~/wpu/hello` on the board and runs
  `tools/board/hello_pl.py`: ID/VERSION/BUILD correct, 10,000 SCRATCH round trips and
  10,000 A+B sums correct, PL clock measured at 100.00 MHz with the cycle counter. PASS.
- **PYNQ 3.0.1 (built for 2022.1) loads Vivado 2025.1 `.bit`/`.hwh` without problems.**
- **PYNQ needs the XRT environment** as well as its venv, or `Overlay()` fails with
  "No Devices Found": run as root with
  `source /etc/profile.d/pynq_venv.sh && source /etc/profile.d/xrt_setup.sh`.
  (A login shell gets both; `sudo bash -c` does not.)
- Our block is at **0xA000_0000** (M_AXI_HPM0_FPD), 4 KiB. Overlay download takes 1.6 s.
- An MMIO read from Python costs about **7 µs**, almost all of it Python. The host
  driver must therefore move bulk data through shared DDR buffers, not register pokes.
