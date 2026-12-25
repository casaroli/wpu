//! How the manager reaches the WPU: 32-bit accesses at host-port addresses (the
//! AXI-Lite shell on the board), plus direct access to the DDR window that holds
//! linear memory (R1). The same manager code runs over the board and over the
//! cocotb simulation (`Sim`, tests/rtl/test_mgr.py).

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::regs::{CTX_REGS, REG, S_CALLING, S_RUNNING, S_WAITING, r};

/// Is a context live, as the core's o_run says: RUNNING, or WAITING for a notify the
/// core delivers (a wait without a timeout, R2). One that is not waits for the host.
pub fn live<T: Transport + ?Sized>(t: &T, ctx: u32) -> bool {
    let base = REG | CTX_REGS | ctx << 8;
    match t.read(base | r::STATE) {
        S_RUNNING | S_CALLING => true,
        S_WAITING => t.read(base | r::WAIT_INFO) & 1 == 0,
        _ => false,
    }
}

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
    /// One word write with byte enables `be` (linear memory only, D-079: the other
    /// bytes of the word are left as they are, which another thread may store).
    fn write_be(&self, addr: u32, v: u32, be: u32);
    /// Bytes into the host port's linear-memory region: whole words as words, the rest
    /// with byte enables, so no other byte of a word is written (D-079).
    fn write_bytes(&self, addr: u32, data: &[u8]) {
        let part = |a: u32, d: &[u8]| {
            // at most one word's bytes, from a
            let mut w = [0u8; 4];
            w[(a & 3) as usize..(a & 3) as usize + d.len()].copy_from_slice(d);
            self.write_be(a & !3, u32::from_le_bytes(w), ((1u32 << d.len()) - 1) << (a & 3));
        };
        let head = (((4 - (addr & 3)) & 3) as usize).min(data.len());
        if head > 0 {
            part(addr, &data[..head]);
        }
        let mid = (data.len() - head) / 4 * 4;
        if mid > 0 {
            // a host call's few words from the stack: it allocates nothing (D-089)
            let (mut st, mut heap) = ([0u32; 64], Vec::new());
            let w = if mid / 4 <= st.len() {
                &mut st[..mid / 4]
            } else {
                heap.resize(mid / 4, 0);
                &mut heap[..]
            };
            for (w, c) in w.iter_mut().zip(data[head..head + mid].chunks(4)) {
                *w = u32::from_le_bytes(c.try_into().unwrap());
            }
            self.write_block(addr + head as u32, w);
        }
        if head + mid < data.len() {
            part(addr + (head + mid) as u32, &data[head + mid..]);
        }
    }
    /// The low words of n 64-bit slots from addr (32-bit host-call arguments).
    fn read_low(&self, addr: u32, out: &mut [u32]) {
        for (i, w) in out.iter_mut().enumerate() {
            *w = self.read(addr + 8 * i as u32);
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
    /// D-070: a buffer of its own for one program's linear memory, at the returned
    /// offset in the window. None: this transport has one shared buffer, which the
    /// manager carves. `cached`: the process that maps it (`export_mem`) gets it cached
    /// (`worker::dev_read`, `dev_write`), if the kernel can; only for a program without threads.
    fn alloc_mem(&self, _bytes: u64, _cached: bool) -> Option<Result<u64, String>> {
        None
    }
    /// Give back a buffer from `alloc_mem`.
    fn free_mem(&self, _off: u64) {}
    /// A file descriptor for the buffer at `off` (a dma-buf the program's own process
    /// maps), if the transport has one.
    fn export_mem(&self, _off: u64) -> Option<std::os::fd::OwnedFd> {
        None
    }
    /// Where the code area must be (offset in the window), if the transport chose.
    fn code_area(&self) -> Option<u64> {
        None
    }
    /// The same buffers (`alloc_mem`) as `other`'s, at the same offsets: a program can move
    /// from one's core to the other's (R4 step C).
    fn shares_mem(&self, other: &dyn Transport) -> bool {
        self.pool_id().is_some() && self.pool_id() == other.pool_id()
    }
    /// Which buffers those are; None: none of their own.
    fn pool_id(&self) -> Option<usize> {
        None
    }
    /// A program with threads (R2) starts (true) or ends: the simulation keeps its
    /// stop waits short while any runs (`Sim::wait_stop`).
    fn threaded(&self, _on: bool) {}
    /// The core's slots are on (VERSION 11): a context may stay RUNNING a whole slot
    /// without running, so the simulation keeps its stop waits shorter still.
    fn slotted(&self) {}
    /// Wait until context `ctx` is not live (`live`); false on timeout.
    fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        let end = Instant::now() + timeout;
        let mut spins = 0u32;
        while live(self, ctx) {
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
    /// memory in CMA buffers allocated from zocl (the DRM driver PYNQ allocates its
    /// buffers from), mapped non-cacheable like PYNQ's default buffers.
    ///
    /// Two layouts. **Per program (D-070):** when the kernel command line pins CMA
    /// (`cma=SIZE@BASE`) and the core's window can hold all of it, the window is the
    /// whole CMA area; the code area and each program's memory are buffers of their
    /// own in it, and a program's buffer can be exported as a dma-buf. **Shared:**
    /// otherwise, one buffer is the window and the manager carves it (D-069).
    pub struct Board {
        regs: *mut u32,
        regs_len: usize,
        cma: Arc<Cma>,
        code_off: Option<u64>,
    }

    /// The memory: every core of the build has the same (per program), or each a window of
    /// its own (shared).
    pub struct Cma {
        drm_fd: i32,
        /// the kernel's heap over the CMA area, or -1
        heap_fd: i32,
        win_phys: u64,
        win_len: u64,
        per_program: bool,
        bufs: Mutex<Vec<Buf>>,
    }

    /// A zocl buffer, mapped into this process.
    struct Buf {
        off: u64, // in the window
        len: usize,
        ptr: *mut u8,
        handle: u32,
    }

    // Raw pointers into device and DMA memory: every access is a volatile load or
    // store or a copy into a region only one thread uses (one context's memory).
    unsafe impl Send for Board {}
    unsafe impl Sync for Board {}
    unsafe impl Send for Cma {}
    unsafe impl Sync for Cma {}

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
    #[repr(C)]
    struct HeapAlloc {
        len: u64,
        fd: u32,
        fd_flags: u32,
        heap_flags: u64,
    }
    #[repr(C)]
    struct PrimeHandle {
        handle: u32,
        flags: u32,
        fd: i32,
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
    const PRIME_HANDLE_TO_FD: u64 = iowr(0x2d, size_of::<PrimeHandle>());
    const PRIME_FD_TO_HANDLE: u64 = iowr(0x2e, size_of::<PrimeHandle>());
    const ZOCL_BO_FLAGS_CMA: u32 = 1 << 28;
    // linux/dma-heap.h: _IOWR('H', 0, struct dma_heap_allocation_data)
    const DMA_HEAP_ALLOC: u64 = (3 << 30) | ((size_of::<HeapAlloc>() as u64) << 16) | ((b'H' as u64) << 8);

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

    /// CMA pinned on the kernel command line: `cma=SIZE@BASE` -> (base, size).
    pub fn cma_pinned(cmdline: &str) -> Option<(u64, u64)> {
        fn num(s: &str) -> Option<u64> {
            let (d, mul) = match s.chars().last()? {
                'K' | 'k' => (&s[..s.len() - 1], 1u64 << 10),
                'M' | 'm' => (&s[..s.len() - 1], 1 << 20),
                'G' | 'g' => (&s[..s.len() - 1], 1 << 30),
                _ => (s, 1),
            };
            let v = match d.strip_prefix("0x").or_else(|| d.strip_prefix("0X")) {
                Some(h) => u64::from_str_radix(h, 16).ok()?,
                None => d.parse().ok()?,
            };
            v.checked_mul(mul)
        }
        let a = cmdline.split_whitespace().rev().find_map(|w| w.strip_prefix("cma="))?;
        let (size, rest) = a.split_once('@')?;
        let base = rest.split('-').next()?;
        Some((num(base)?, num(size)?))
    }

    impl Board {
        /// `phys`/`len`: the WPU's AXI-Lite window (0xA000_0000, 256 MiB on the
        /// Ultra96 build); `max_bytes`: the most to allocate for a shared window. Per
        /// program if CMA is pinned and fits the core's window (MEM_WIN); else one
        /// buffer, the largest power of two up to MEM_WIN and `max_bytes` that the
        /// free CMA holds, with the code area at its top (D-069). `WPU_SHARED_WINDOW`
        /// forces the shared layout. `first`: the build's first core, whose memory this
        /// one uses too if it is per program.
        pub fn open(phys: u64, len: usize, max_bytes: usize, first: Option<Arc<Cma>>) -> Result<Board, String> {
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
                let regs = regs as *mut u32;
                let reg = |a: u32| ptr::read_volatile(regs.add((a / 4) as usize)) as u64;
                let code = 1usize << reg(crate::regs::g::CODE_MAX).max(1).ilog2();
                if let Some(cma) = first.filter(|c| c.per_program) {
                    let code_off = Some(cma.alloc_bo(code)?);
                    return Ok(Board { regs, regs_len: len, cma, code_off });
                }
                let p = CString::new("/dev/dri/renderD128").unwrap();
                let drm_fd = libc::open(p.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC);
                let p = CString::new("/dev/dma_heap/reserved").unwrap();
                let heap_fd = if std::env::var_os("WPU_UNCACHED").is_some() { -1 }
                              else { libc::open(p.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
                let mut b = Cma { drm_fd, heap_fd, win_phys: 0, win_len: 0, per_program: false,
                                  bufs: Mutex::new(Vec::new()) };
                let mut code_off = None;
                if drm_fd < 0 {
                    return Err(err("open /dev/dri/renderD128 (zocl)"));
                }
                let win = reg(crate::regs::g::MEM_WIN).max(1 << 20);
                let pinned = std::fs::read_to_string("/proc/cmdline").ok().and_then(|c| cma_pinned(&c));
                match pinned {
                    Some((base, size)) if size <= win && base & 63 == 0 && base + size <= 1 << 32
                        && std::env::var_os("WPU_SHARED_WINDOW").is_none() => {
                        b.win_phys = base;
                        b.win_len = size;
                        b.per_program = true;
                        code_off = Some(b.alloc_bo(code)?);
                    }
                    _ => {
                        let mut n = max_bytes.min(win as usize);
                        let free = cma_free();
                        while n > MIN_WINDOW && n + CMA_SPARE > free {
                            n /= 2;
                        }
                        let (phys, buf) = b.new_bo(n, false)?;
                        (b.win_phys, b.win_len) = (phys, n as u64);
                        b.bufs.get_mut().unwrap().push(buf);
                    }
                }
                Ok(Board { regs, regs_len: len, cma: Arc::new(b), code_off })
            }
        }

        /// Its memory, for the build's other cores.
        pub fn memory(&self) -> Arc<Cma> {
            self.cma.clone()
        }
    }

    impl Cma {

        /// Allocate and map a zocl CMA buffer; returns its offset in the window.
        fn alloc_bo(&self, n: usize) -> Result<u64, String> {
            let (_, buf) = unsafe { self.new_bo(n, false)? };
            let off = buf.off;
            self.bufs.lock().unwrap().push(buf);
            Ok(off)
        }

        /// A buffer of the kernel's CMA heap, as a zocl handle; 0 if it could not be had.
        /// Its dma-buf maps cached; zocl's mapping of it is uncached, as of its own
        /// buffers. The heap zeroes it, and the import cleans it out of the A53's caches.
        unsafe fn heap_bo(&self, n: usize) -> u32 {
            unsafe {
                let mut a = HeapAlloc { len: n as u64, fd: 0, fd_flags: (libc::O_RDWR | libc::O_CLOEXEC) as u32,
                                        heap_flags: 0 };
                if self.heap_fd < 0 || libc::ioctl(self.heap_fd, DMA_HEAP_ALLOC as _, &mut a) != 0 {
                    return 0;
                }
                let mut p = PrimeHandle { handle: 0, flags: 0, fd: a.fd as i32 };
                let r = libc::ioctl(self.drm_fd, PRIME_FD_TO_HANDLE as _, &mut p);
                libc::close(a.fd as i32); // (the handle keeps the buffer)
                if r != 0 { 0 } else { p.handle }
            }
        }

        unsafe fn new_bo(&self, n: usize, cached: bool) -> Result<(u64, Buf), String> {
            unsafe {
                // a large contiguous allocation can fail while the kernel is still
                // migrating pages out of the CMA area (just after another buffer was
                // freed): try a few times
                let mut c = CreateBo { size: n as u64, handle: 0, flags: ZOCL_BO_FLAGS_CMA };
                let mut tries = 0;
                loop {
                    if cached {
                        c.handle = self.heap_bo(n);
                    }
                    if c.handle != 0 || libc::ioctl(self.drm_fd, ZOCL_CREATE_BO as _, &mut c) == 0 {
                        break;
                    }
                    tries += 1;
                    if tries == 10 {
                        return Err(err("zocl: allocate a memory buffer"));
                    }
                    std::thread::sleep(std::time::Duration::from_millis(200));
                }
                let close = |h| {
                    let mut g = GemClose { handle: h, pad: 0 };
                    libc::ioctl(self.drm_fd, GEM_CLOSE as _, &mut g);
                };
                let mut i = InfoBo { handle: c.handle, flags: 0, size: 0, paddr: 0 };
                if libc::ioctl(self.drm_fd, ZOCL_INFO_BO as _, &mut i) != 0 {
                    let e = err("zocl: buffer address");
                    close(c.handle);
                    return Err(e);
                }
                let off = if self.per_program {
                    if i.paddr < self.win_phys || i.paddr + n as u64 > self.win_phys + self.win_len {
                        close(c.handle);
                        return Err(format!("zocl gave a buffer at {:#x}, outside CMA ({:#x} + {:#x}): \
                                            is cma=SIZE@BASE on the command line right?",
                                           i.paddr, self.win_phys, self.win_len));
                    }
                    i.paddr - self.win_phys
                } else {
                    0
                };
                let mut m = MapBo { handle: c.handle, pad: 0, offset: 0 };
                if libc::ioctl(self.drm_fd, ZOCL_MAP_BO as _, &mut m) != 0 {
                    let e = err("zocl: map a buffer");
                    close(c.handle);
                    return Err(e);
                }
                let v = libc::mmap(ptr::null_mut(), n, libc::PROT_READ | libc::PROT_WRITE,
                                   libc::MAP_SHARED, self.drm_fd, m.offset as libc::off_t);
                if v == libc::MAP_FAILED {
                    let e = err("mmap a memory buffer");
                    close(c.handle);
                    return Err(e);
                }
                Ok((i.paddr, Buf { off, len: n, ptr: v as *mut u8, handle: c.handle }))
            }
        }

        fn drop_buf(&self, b: &Buf) {
            unsafe {
                libc::munmap(b.ptr as *mut _, b.len);
                let mut g = GemClose { handle: b.handle, pad: 0 };
                libc::ioctl(self.drm_fd, GEM_CLOSE as _, &mut g);
            }
        }

        /// The mapped bytes for [off, off + n) of the window: inside one buffer.
        fn at(&self, off: u64, n: usize) -> *mut u8 {
            let bufs = self.bufs.lock().unwrap();
            let b = bufs.iter().find(|b| off >= b.off && off + n as u64 <= b.off + b.len as u64)
                .unwrap_or_else(|| panic!("DDR access at {off:#x} + {n} is outside every buffer"));
            unsafe { b.ptr.add((off - b.off) as usize) }
        }
    }

    impl Drop for Cma {
        fn drop(&mut self) {
            for b in self.bufs.get_mut().unwrap().drain(..).collect::<Vec<_>>() {
                self.drop_buf(&b);
            }
            unsafe {
                if self.drm_fd >= 0 {
                    libc::close(self.drm_fd);
                }
                if self.heap_fd >= 0 {
                    libc::close(self.heap_fd);
                }
            }
        }
    }

    impl Drop for Board {
        fn drop(&mut self) {
            unsafe { libc::munmap(self.regs as *mut _, self.regs_len) };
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
        fn write_be(&self, addr: u32, v: u32, be: u32) {
            // narrow stores to device memory: the AXI write carries WSTRB for exactly
            // these bytes, which the shell passes on as byte enables (D-079)
            assert!((addr as usize) < self.regs_len && be & 0xF != 0);
            let p = self.regs as *mut u8;
            let b = v.to_le_bytes();
            match be & 0xF {
                0xF => self.write(addr, v),
                0x3 | 0xC => unsafe {
                    let o = if be & 0xF == 0x3 { 0 } else { 2 };
                    let h = u16::from_le_bytes([b[o], b[o + 1]]);
                    ptr::write_volatile(p.add(addr as usize + o) as *mut u16, h)
                },
                m => {
                    for i in 0..4 {
                        if m >> i & 1 != 0 {
                            unsafe { ptr::write_volatile(p.add(addr as usize + i), b[i]) }
                        }
                    }
                }
            }
        }
        fn ddr_window(&self) -> (u64, u64) {
            (self.cma.win_phys, self.cma.win_len)
        }
        fn ddr_read(&self, off: u64, buf: &mut [u8]) {
            let p = self.cma.at(off, buf.len());
            unsafe { ptr::copy_nonoverlapping(p, buf.as_mut_ptr(), buf.len()) }
        }
        fn ddr_write(&self, off: u64, data: &[u8]) {
            let p = self.cma.at(off, data.len());
            unsafe { ptr::copy_nonoverlapping(data.as_ptr(), p, data.len()) }
        }
        fn alloc_mem(&self, bytes: u64, cached: bool) -> Option<Result<u64, String>> {
            if !self.cma.per_program {
                return None;
            }
            // at least a page: a program without memory still gets a (tiny) buffer
            let n = (bytes.max(4096) as usize).next_multiple_of(4096);
            Some(unsafe { self.cma.new_bo(n, cached) }.map(|(_, b)| {
                let off = b.off;
                self.cma.bufs.lock().unwrap().push(b);
                off
            }))
        }
        fn free_mem(&self, off: u64) {
            let b = {
                let mut bufs = self.cma.bufs.lock().unwrap();
                match bufs.iter().position(|b| b.off == off && Some(off) != self.code_off) {
                    Some(i) => bufs.swap_remove(i),
                    None => return,
                }
            };
            self.cma.drop_buf(&b);
        }
        fn export_mem(&self, off: u64) -> Option<std::os::fd::OwnedFd> {
            use std::os::fd::FromRawFd;
            let h = self.cma.bufs.lock().unwrap().iter().find(|b| b.off == off)?.handle;
            let mut p = PrimeHandle { handle: h, flags: (libc::O_CLOEXEC | libc::O_RDWR) as u32, fd: -1 };
            if unsafe { libc::ioctl(self.cma.drm_fd, PRIME_HANDLE_TO_FD as _, &mut p) } != 0 || p.fd < 0 {
                return None;
            }
            Some(unsafe { std::os::fd::OwnedFd::from_raw_fd(p.fd) })
        }
        fn code_area(&self) -> Option<u64> {
            self.code_off
        }
        fn pool_id(&self) -> Option<usize> {
            self.cma.per_program.then(|| Arc::as_ptr(&self.cma) as usize)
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
///   'P' addr value be   -> 'k' (a write with byte enables, linear memory)
pub struct Sim {
    s: Mutex<TcpStream>,
    window: (u64, u64),
    /// programs with threads running (`threaded`)
    threads: std::sync::atomic::AtomicU32,
    slotted: std::sync::atomic::AtomicBool,
    /// with several cores: the buffers in the memory they share, as on the board, and
    /// this core's code area
    pool: Option<(Arc<SimPool>, u64)>,
}

/// The simulated memory's buffers: (offset, bytes), in order, below `top`.
pub struct SimPool {
    top: u64,
    used: Mutex<Vec<(u64, u64)>>,
}

impl SimPool {
    /// `code` bytes at the window's end for each of `cores` code areas.
    pub fn new(window: u64, cores: u32, code: u64) -> Arc<SimPool> {
        Arc::new(SimPool { top: window - cores as u64 * code, used: Mutex::new(Vec::new()) })
    }

    fn alloc(&self, n: u64) -> Result<u64, String> {
        let (n, mut used) = (n.max(1).next_multiple_of(1 << 16), self.used.lock().unwrap());
        let mut at = 0;
        let mut i = 0;
        while i < used.len() && used[i].0 - at < n {
            at = used[i].0 + used[i].1;
            i += 1;
        }
        if at + n > self.top {
            return Err(format!("no {n} bytes left in the simulated memory"));
        }
        used.insert(i, (at, n));
        Ok(at)
    }

    fn free(&self, off: u64) {
        self.used.lock().unwrap().retain(|b| b.0 != off);
    }
}

impl Sim {
    /// Core `k` of several: programs' buffers from `pool`, its code area above them.
    pub fn with_pool(mut self, pool: Arc<SimPool>, k: u32, code: u64) -> Sim {
        let at = pool.top + k as u64 * code;
        self.pool = Some((pool, at));
        self
    }

    pub fn connect(addr: &str) -> Result<Sim, String> {
        let s = TcpStream::connect(addr).map_err(|e| format!("connect {addr}: {e}"))?;
        s.set_nodelay(true).ok();
        let mut sim = Sim { s: Mutex::new(s), window: (0, 0), threads: Default::default(), slotted: Default::default(),
                            pool: None };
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

/// The longest stop wait one request asks the simulation for while a program with
/// threads runs, in simulated ms.
const SIM_WAIT_US: u32 = 1000;
/// With the core's slots: a quarter of a simulated slot (40,000 cycles), so the threads
/// waiting for contexts of other domains do not hold the simulation's one request a
/// slot each.
const SIM_SLOT_WAIT_US: u32 = 100;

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
    fn write_be(&self, addr: u32, v: u32, be: u32) {
        let mut a = le32(addr).to_vec();
        a.extend_from_slice(&le32(v));
        a.extend_from_slice(&le32(be));
        self.req(b"P", &a, &mut [0u8; 1]);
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
    fn read_low(&self, addr: u32, out: &mut [u32]) {
        let mut w = vec![0u32; 2 * out.len()];       // one request beats n round trips
        self.read_block(addr, &mut w);
        for (i, o) in out.iter_mut().enumerate() {
            *o = w[2 * i];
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
    fn alloc_mem(&self, bytes: u64, _cached: bool) -> Option<Result<u64, String>> {
        self.pool.as_ref().map(|p| p.0.alloc(bytes))
    }
    fn free_mem(&self, off: u64) {
        if let Some((p, _)) = &self.pool {
            p.free(off);
        }
    }
    fn code_area(&self) -> Option<u64> {
        self.pool.as_ref().map(|p| p.1)
    }
    fn pool_id(&self) -> Option<usize> {
        self.pool.as_ref().map(|p| Arc::as_ptr(&p.0) as usize)
    }
    fn threaded(&self, on: bool) {
        use std::sync::atomic::Ordering::AcqRel;
        if on {
            self.threads.fetch_add(1, AcqRel);
        } else {
            self.threads.fetch_sub(1, AcqRel);
        }
    }
    fn slotted(&self) {
        self.slotted.store(true, std::sync::atomic::Ordering::Release);
    }
    fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        // the timeout is simulated time, and the simulation serves one request at a
        // time: while a program with threads runs, at most 1 ms (100,000 cycles), so
        // its other threads get their turn (one waiting in the core needs another's
        // notify); with slots, at most 100 us; otherwise the whole wait (each request
        // costs real time). In microseconds.
        let us = timeout.as_micros();
        let us = if self.slotted.load(std::sync::atomic::Ordering::Acquire) {
            us.clamp(1, SIM_SLOT_WAIT_US as u128)
        } else if self.threads.load(std::sync::atomic::Ordering::Acquire) > 0 {
            us.clamp(1, SIM_WAIT_US as u128)
        } else {
            us.min(u32::MAX as u128)
        };
        let mut a = le32(ctx).to_vec();
        a.extend_from_slice(&le32(us as u32));
        let mut b = [0u8; 1];
        self.req(b"S", &a, &mut b);
        b[0] != 0
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::board::cma_pinned;

    #[test]
    fn cma_on_the_command_line() {
        let c = "root=/dev/mmcblk0p2 rw uio_pdrv_genirq.of_id=\"generic-uio\" cma=256M@0x6d800000";
        assert_eq!(cma_pinned(c), Some((0x6d80_0000, 256 << 20)));
        assert_eq!(cma_pinned("cma=1G@2G-4G"), Some((2 << 30, 1 << 30)));
        assert_eq!(cma_pinned("cma=64M@1024K"), Some((1 << 20, 64 << 20)));
        assert_eq!(cma_pinned("cma=256M"), None);            // not pinned
        assert_eq!(cma_pinned("quiet"), None);
        assert_eq!(cma_pinned("cma=64M@0x1000 cma=128M@0x2000"), Some((0x2000, 128 << 20))); // the last wins
    }
}

#[cfg(test)]
mod sim_pool {
    use super::SimPool;

    #[test]
    fn buffers_apart() {
        let p = SimPool::new(8 << 16, 2, 1 << 16);
        let a = [p.alloc(1), p.alloc(2 << 16), p.alloc(3 << 16)].map(|x| x.unwrap());
        assert_eq!(a, [0, 1 << 16, 3 << 16]);
        assert!(p.alloc(1).is_err());
        p.free(1 << 16);
        assert_eq!((p.alloc(1), p.alloc(1)), (Ok(1 << 16), Ok(2 << 16)));
        assert!(p.alloc(1).is_err());
    }
}

#[cfg(test)]
mod byte_enables {
    use super::Transport;
    use std::sync::Mutex;

    /// Memory that takes word writes and byte-enabled writes; any read fails the test
    /// (a partial word must never be read and written back whole, D-079).
    struct Fake {
        m: Mutex<Vec<u8>>,
        partial: Mutex<u32>,
    }

    impl Transport for Fake {
        fn read(&self, _addr: u32) -> u32 {
            panic!("write_bytes read memory")
        }
        fn write(&self, addr: u32, v: u32) {
            assert_eq!(addr & 3, 0);
            self.m.lock().unwrap()[addr as usize..addr as usize + 4].copy_from_slice(&v.to_le_bytes());
        }
        fn write_be(&self, addr: u32, v: u32, be: u32) {
            assert_eq!(addr & 3, 0);
            assert!(be != 0 && be != 0xF && be < 16, "byte enables {be:#x}");
            *self.partial.lock().unwrap() += 1;
            let mut m = self.m.lock().unwrap();
            for i in 0..4 {
                if be >> i & 1 == 1 {
                    m[addr as usize + i] = v.to_le_bytes()[i];
                }
            }
        }
        fn ddr_window(&self) -> (u64, u64) {
            (0, 0)
        }
        fn ddr_read(&self, _off: u64, _buf: &mut [u8]) {}
        fn ddr_write(&self, _off: u64, _data: &[u8]) {}
    }

    #[test]
    fn write_bytes_touches_only_its_bytes() {
        for addr in 0..8u32 {
            for n in 0..20usize {
                let f = Fake { m: Mutex::new(vec![0xEE; 40]), partial: Mutex::new(0) };
                let data: Vec<u8> = (0..n as u8).map(|i| i + 1).collect();
                f.write_bytes(addr, &data);
                let m = f.m.lock().unwrap();
                for (i, &b) in m.iter().enumerate() {
                    let inside = i >= addr as usize && i < addr as usize + n;
                    let want = if inside { data[i - addr as usize] } else { 0xEE };
                    assert_eq!(b, want, "addr {addr} n {n} byte {i}");
                }
                // at most a partial word at each end
                assert!(*f.partial.lock().unwrap() <= 2);
            }
        }
    }
}
