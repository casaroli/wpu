"""Host-call cost on the board (R1): an integer loop (core only), 4,000 float
operations through the manager, 2,000 fd_write calls. Run in wpu/r1 on the board."""
import sys, time
sys.path.insert(0, ".")
from pynq import Overlay
from wpu.device import Wpu, pynq_transport
from wpu.wasi import Wasi, load_device, start_device
ov = Overlay("wpu.bit")
ip = ov.ip_dict[next(k for k in ov.ip_dict if "wpu" in k)]
wpu = Wpu(pynq_transport(ip["phys_addr"], ip["addr_range"]))
for name, ops in (("isum", 0), ("fsum", 4000), ("writes", 2000)):
    w = Wasi(args=[name], stdout=lambda b: None)
    p = load_device(wpu, open(f"wasi/bench/{name}.wasm", "rb").read(), w, max_pages=1)
    c0 = p.dev.cycles
    t0 = time.perf_counter()
    code = start_device(p, w)
    dt = time.perf_counter() - t0
    cyc = p.dev.cycles - c0
    core_s = cyc / 100e6
    host_s = dt - core_s
    per = f", {host_s / ops * 1e6:.1f} us per host call" if ops else ""
    print(f"{name:7} wall {dt*1e3:8.1f} ms, core {core_s*1e3:7.2f} ms ({p.dev.retired} insns){per}")
    p.close()
