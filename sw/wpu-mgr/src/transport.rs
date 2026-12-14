//! How the manager reaches the WPU: 32-bit accesses at host-port addresses (the
//! AXI-Lite shell on the board), plus direct access to the DDR window that holds
//! linear memory (R1). The same manager code runs over the board and over the
//! cocotb simulation (`Sim`, tests/rtl/test_mgr.py).

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::regs::{CTX_REGS, REG, S_RUNNING, r};

pub trait Transport: Send + Sync {
    fn read(&self, addr: u32) -> u32;
    fn write(&self, addr: u32, v: u32);
    fn read_block(&self, addr: u32, out: &mut [u32]) {
        for (i, w) in out.iter_mut().enumerate() {
            *w = self.read(addr + 4 * i as u32);
        }
    }
    fn write_block(&self, addr: u32, words: &[u32]) {
        for (i, w) in words.iter().enumerate() {
            self.write(addr + 4 * i as u32, *w);
        }
    }
    /// (physical base, bytes) of the DDR the WPU may use for linear memory.
    fn ddr_window(&self) -> (u64, u64);
    /// Copy bytes of the DDR window (offset in the window) without going through the
    /// WPU. The caller keeps the cache coherent (`wpu::Device::mem_*`).
    fn ddr_read(&self, off: u64, buf: &mut [u8]);
    fn ddr_write(&self, off: u64, data: &[u8]);
    /// Order earlier DDR writes before later register writes.
    fn barrier(&self) {}
    /// Wait until context `ctx` is not RUNNING; false on timeout.
    fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        let a = REG | CTX_REGS | ctx << 8 | r::STATE;
        let end = Instant::now() + timeout;
        let mut spins = 0u32;
        while self.read(a) == S_RUNNING {
            spins += 1;
            if spins > 2000 {
                if Instant::now() > end {
                    return false;
                }
                std::thread::yield_now();
            }
        }
        true
    }
}

// ------------------------------------------------------------------------ board
#[cfg(target_os = "linux")]
pub mod board {
    use super::*;
    use std::ffi::CString;
    use std::ptr;

    /// The WPU on the Ultra96: the AXI-Lite window through /dev/mem, and linear
    /// memory in a CMA buffer allocated from zocl (the DRM driver PYNQ allocates its
    /// buffers from), mapped non-cacheable like PYNQ's default buffers.
    pub struct Board {
        regs: *mut u32,
        regs_len: usize,
        ddr: *mut u8,
        ddr_len: usize,
        ddr_phys: u64,
        drm_fd: i32,
        bo: u32,
    }

    // Raw pointers into device and DMA memory: every access is a volatile load or
    // store or a copy into a region only one thread uses (one context's memory).
    unsafe impl Send for Board {}
    unsafe impl Sync for Board {}

    #[repr(C)]
    struct CreateBo {
        size: u64,
        handle: u32,
        flags: u32,
    }
    #[repr(C)]
    struct MapBo {
        handle: u32,
        pad: u32,
        offset: u64,
    }
    #[repr(C)]
    struct InfoBo {
        handle: u32,
        flags: u32,
        size: u64,
        paddr: u64,
    }
    #[repr(C)]
    struct GemClose {
        handle: u32,
        pad: u32,
    }

    // linux/drm.h: DRM_IOWR(DRM_COMMAND_BASE + nr, type); XRT 2022.1 zynq_ioctl.h
    const fn iowr(nr: u64, size: usize) -> u64 {
        (3 << 30) | ((size as u64) << 16) | ((b'd' as u64) << 8) | nr
    }
    const fn iow(nr: u64, size: usize) -> u64 {
        (1 << 30) | ((size as u64) << 16) | ((b'd' as u64) << 8) | nr
    }
    const DRM_COMMAND_BASE: u64 = 0x40;
    const ZOCL_CREATE_BO: u64 = iowr(DRM_COMMAND_BASE, size_of::<CreateBo>());
    const ZOCL_MAP_BO: u64 = iowr(DRM_COMMAND_BASE + 3, size_of::<MapBo>());
    const ZOCL_INFO_BO: u64 = iowr(DRM_COMMAND_BASE + 5, size_of::<InfoBo>());
    const GEM_CLOSE: u64 = iow(0x09, size_of::<GemClose>());
    const ZOCL_BO_FLAGS_CMA: u32 = 1 << 28;

    /// Smallest window to fall back to; CMA left for others (PYNQ, the display).
    const MIN_WINDOW: usize = 16 << 20;
    const CMA_SPARE: usize = 8 << 20;

    /// Free CMA in bytes (/proc/meminfo), or 0 if unknown.
    fn cma_free() -> usize {
        std::fs::read_to_string("/proc/meminfo").ok()
            .and_then(|m| m.lines().find(|l| l.starts_with("CmaFree:"))
                .and_then(|l| l.split_whitespace().nth(1)?.parse::<usize>().ok()))
            .map_or(0, |kb| kb << 10)
    }

    fn err(what: &str) -> String {
        format!("{what}: {}", std::io::Error::last_os_error())
    }

    impl Board {
        /// `phys`/`len`: the WPU's AXI-Lite window (0xA000_0000, 256 MiB on the
        /// Ultra96 build); `max_bytes`: the most to allocate for the DDR window. The
        /// buffer is the largest power of two up to the core's window (MEM_WIN) and
        /// `max_bytes` that the free CMA holds; the code area is at its top (D-069).
        pub fn open(phys: u64, len: usize, max_bytes: usize) -> Result<Board, String> {
            unsafe {
                let p = CString::new("/dev/mem").unwrap();
                let fd = libc::open(p.as_ptr(), libc::O_RDWR | libc::O_SYNC);
                if fd < 0 {
                    return Err(err("open /dev/mem (run as root)"));
                }
                let regs = libc::mmap(ptr::null_mut(), len, libc::PROT_READ | libc::PROT_WRITE,
                                      libc::MAP_SHARED, fd, phys as libc::off_t);
                libc::close(fd);
                if regs == libc::MAP_FAILED {
                    return Err(err("mmap the WPU registers"));
                }
                let mut b = Board { regs: regs as *mut u32, regs_len: len, ddr: ptr::null_mut(),
                                    ddr_len: 0, ddr_phys: 0, drm_fd: -1, bo: 0 };
                let win = std::ptr::read_volatile(b.regs.add((crate::regs::g::MEM_WIN / 4) as usize)) as usize;
                let mut n = max_bytes.min(win.max(1 << 20));
                let free = cma_free();
                while n > MIN_WINDOW && n + CMA_SPARE > free {
                    n /= 2;
                }
                b.alloc_ddr(n)?;
                Ok(b)
            }
        }

        unsafe fn alloc_ddr(&mut self, n: usize) -> Result<(), String> {
            unsafe {
                let p = CString::new("/dev/dri/renderD128").unwrap();
                self.drm_fd = libc::open(p.as_ptr(), libc::O_RDWR);
                if self.drm_fd < 0 {
                    return Err(err("open /dev/dri/renderD128 (zocl)"));
                }
                // a large contiguous allocation can fail while the kernel is still
                // migrating pages out of the CMA area (just after another buffer was
                // freed): try a few times
                let mut c = CreateBo { size: n as u64, handle: 0, flags: ZOCL_BO_FLAGS_CMA };
                let mut tries = 0;
                while libc::ioctl(self.drm_fd, ZOCL_CREATE_BO as _, &mut c) != 0 {
                    tries += 1;
                    if tries == 10 {
                        return Err(err("zocl: allocate the memory buffer"));
                    }
                    std::thread::sleep(std::time::Duration::from_millis(200));
                }
                self.bo = c.handle;
                let mut i = InfoBo { handle: c.handle, flags: 0, size: 0, paddr: 0 };
                if libc::ioctl(self.drm_fd, ZOCL_INFO_BO as _, &mut i) != 0 {
                    return Err(err("zocl: buffer address"));
                }
                let mut m = MapBo { handle: c.handle, pad: 0, offset: 0 };
                if libc::ioctl(self.drm_fd, ZOCL_MAP_BO as _, &mut m) != 0 {
                    return Err(err("zocl: map the buffer"));
                }
                let v = libc::mmap(ptr::null_mut(), n, libc::PROT_READ | libc::PROT_WRITE,
                                   libc::MAP_SHARED, self.drm_fd, m.offset as libc::off_t);
                if v == libc::MAP_FAILED {
                    return Err(err("mmap the memory buffer"));
                }
                self.ddr = v as *mut u8;
                self.ddr_len = n;
                self.ddr_phys = i.paddr;
                Ok(())
            }
        }
    }

    impl Drop for Board {
        fn drop(&mut self) {
            unsafe {
                if !self.ddr.is_null() {
                    libc::munmap(self.ddr as *mut _, self.ddr_len);
                }
                if self.drm_fd >= 0 {
                    let mut g = GemClose { handle: self.bo, pad: 0 };
                    libc::ioctl(self.drm_fd, GEM_CLOSE as _, &mut g);
                    libc::close(self.drm_fd);
                }
                libc::munmap(self.regs as *mut _, self.regs_len);
            }
        }
    }

    impl Transport for Board {
        fn read(&self, addr: u32) -> u32 {
            assert!((addr as usize) < self.regs_len);
            unsafe { ptr::read_volatile(self.regs.add(addr as usize >> 2)) }
        }
        fn write(&self, addr: u32, v: u32) {
            assert!((addr as usize) < self.regs_len);
            unsafe { ptr::write_volatile(self.regs.add(addr as usize >> 2), v) }
        }
        fn ddr_window(&self) -> (u64, u64) {
            (self.ddr_phys, self.ddr_len as u64)
        }
        fn ddr_read(&self, off: u64, buf: &mut [u8]) {
            assert!(off as usize + buf.len() <= self.ddr_len);
            unsafe { ptr::copy_nonoverlapping(self.ddr.add(off as usize), buf.as_mut_ptr(), buf.len()) }
        }
        fn ddr_write(&self, off: u64, data: &[u8]) {
            assert!(off as usize + data.len() <= self.ddr_len);
            unsafe { ptr::copy_nonoverlapping(data.as_ptr(), self.ddr.add(off as usize), data.len()) }
        }
        fn barrier(&self) {
            // complete the buffer writes (non-cacheable normal memory) before the
            // register write that lets the WPU read them
            #[cfg(target_arch = "aarch64")]
            unsafe {
                std::arch::asm!("dsb sy")
            };
            #[cfg(not(target_arch = "aarch64"))]
            std::sync::atomic::fence(std::sync::atomic::Ordering::SeqCst);
        }
    }
}

// ------------------------------------------------------------------- simulation
/// The cocotb simulation of the shell (tests/rtl/test_mgr.py serves this protocol):
/// one request at a time, little-endian.
///   'R' addr            -> u32          'W' addr value          -> 'k'
///   'D' off:u64 n       -> n bytes      'E' off:u64 n bytes     -> 'k'
///   'S' ctx timeout_ms  -> u8 stopped   'I'                     -> base:u64 size:u64
///   'B' addr n          -> n u32        'K' addr n u32...       -> 'k'
pub struct Sim {
    s: Mutex<TcpStream>,
    window: (u64, u64),
}

impl Sim {
    pub fn connect(addr: &str) -> Result<Sim, String> {
        let s = TcpStream::connect(addr).map_err(|e| format!("connect {addr}: {e}"))?;
        s.set_nodelay(true).ok();
        let mut sim = Sim { s: Mutex::new(s), window: (0, 0) };
        let mut b = [0u8; 16];
        sim.req(b"I", &[], &mut b);
        sim.window = (u64::from_le_bytes(b[..8].try_into().unwrap()),
                      u64::from_le_bytes(b[8..].try_into().unwrap()));
        Ok(sim)
    }

    fn req(&self, op: &[u8], args: &[u8], reply: &mut [u8]) {
        let mut s = self.s.lock().unwrap();
        let mut m = Vec::with_capacity(1 + args.len());
        m.extend_from_slice(op);
        m.extend_from_slice(args);
        s.write_all(&m).expect("simulation connection lost");
        s.read_exact(reply).expect("simulation connection lost");
    }
}

fn le32(v: u32) -> [u8; 4] {
    v.to_le_bytes()
}

impl Transport for Sim {
    fn read(&self, addr: u32) -> u32 {
        let mut b = [0u8; 4];
        self.req(b"R", &le32(addr), &mut b);
        u32::from_le_bytes(b)
    }
    fn write(&self, addr: u32, v: u32) {
        let mut a = le32(addr).to_vec();
        a.extend_from_slice(&le32(v));
        self.req(b"W", &a, &mut [0u8; 1]);
    }
    fn read_block(&self, addr: u32, out: &mut [u32]) {
        let mut a = le32(addr).to_vec();
        a.extend_from_slice(&le32(out.len() as u32));
        let mut b = vec![0u8; 4 * out.len()];
        self.req(b"B", &a, &mut b);
        for (i, w) in out.iter_mut().enumerate() {
            *w = u32::from_le_bytes(b[4 * i..4 * i + 4].try_into().unwrap());
        }
    }
    fn write_block(&self, addr: u32, words: &[u32]) {
        let mut a = le32(addr).to_vec();
        a.extend_from_slice(&le32(words.len() as u32));
        for w in words {
            a.extend_from_slice(&le32(*w));
        }
        self.req(b"K", &a, &mut [0u8; 1]);
    }
    fn ddr_window(&self) -> (u64, u64) {
        self.window
    }
    fn ddr_read(&self, off: u64, buf: &mut [u8]) {
        let mut a = off.to_le_bytes().to_vec();
        a.extend_from_slice(&le32(buf.len() as u32));
        self.req(b"D", &a, buf);
    }
    fn ddr_write(&self, off: u64, data: &[u8]) {
        let mut a = off.to_le_bytes().to_vec();
        a.extend_from_slice(&le32(data.len() as u32));
        a.extend_from_slice(data);
        self.req(b"E", &a, &mut [0u8; 1]);
    }
    fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        let mut a = le32(ctx).to_vec();
        a.extend_from_slice(&le32(timeout.as_millis().min(u32::MAX as u128) as u32));
        let mut b = [0u8; 1];
        self.req(b"S", &a, &mut b);
        b[0] != 0
    }
}
