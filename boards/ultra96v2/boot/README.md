# /boot/uEnv.txt

PYNQ's `boot.scr` imports `/uEnv.txt` from the SD card's boot partition before it
boots `image.ub`, and U-Boot writes `bootargs` into the device tree's command line.
This one keeps PYNQ 3.0.1's arguments and adds `cma=256M@0x6d800000` (the kernel's
default CMA is 128 MiB). The size gives the WPU a 256 MiB window; the address (where
the kernel put 256 MiB on its own) is pinned so wpu-mgrd can read it from
`/proc/cmdline`: its window is then all of CMA, with a buffer per program (D-070).

Install: `sudo cp uEnv.txt /boot/ && sync`, then reboot; check `grep Cma /proc/meminfo`.
If the board does not boot, delete `uEnv.txt` from the card's FAT partition on a PC.
