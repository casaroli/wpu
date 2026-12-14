# /boot/uEnv.txt

PYNQ's `boot.scr` imports `/uEnv.txt` from the SD card's boot partition before it
boots `image.ub`, and U-Boot writes `bootargs` into the device tree's command line.
This one keeps PYNQ 3.0.1's arguments and adds `cma=256M` (the kernel's default CMA is
128 MiB), so wpu-mgr gets a 128 MiB DDR window (D-069).

Install: `sudo cp uEnv.txt /boot/ && sync`, then reboot; check `grep Cma /proc/meminfo`.
If the board does not boot, delete `uEnv.txt` from the card's FAT partition on a PC.
