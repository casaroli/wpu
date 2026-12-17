//! The broker ↔ worker mailbox (D-066): one shared-memory region per tenant (a memfd
//! both processes map), a state word both sides wait on (futex), the host call's
//! arguments and results, and a data area for memory requests.
//!
//!   broker: CALL ─▶ worker serves; for memory it cannot reach itself:
//!                   worker: MEMOP ─▶ broker copies ─▶ MEMDONE ─▶ worker ...
//!           worker: DONE ─▶ broker writes the results, resumes the context
//!   broker: QUIT ─▶ the worker exits
//!
//! A program with threads (R2) has a slot like this per thread, one after another
//! in the same memfd (slot 0: the main thread). The daemon sets a thread's bit in
//! slot 0's `spawned` and bumps `spawn_seq` (a futex) before the thread's first call;
//! the client then serves that slot too.

use std::sync::atomic::{AtomicU32, Ordering};

pub const IDLE: u32 = 0;
pub const CALL: u32 = 1;
pub const MEMOP: u32 = 2;
pub const MEMDONE: u32 = 3;
pub const DONE: u32 = 4;
pub const QUIT: u32 = 5;

pub const MAX_ARGS: usize = 64;
pub const MAX_RESULTS: usize = 16;
pub const DATA: usize = 64 << 10;
/// Small writes the worker reports instead of a cache invalidation: at most this many
/// ranges of at most WRITES_BYTES in all
pub const MAX_WRITES: usize = 8;
pub const WRITES_BYTES: u32 = 256;

// results: status
pub const R_OK: u32 = 0;
pub const R_EXIT: u32 = 1;
pub const R_TRAP: u32 = 2;
// memory requests
pub const M_READ: u32 = 1;
pub const M_WRITE: u32 = 2;

#[repr(C)]
pub struct Mbox {
    pub state: AtomicU32,
    // CALL (broker → worker)
    pub idx: u32,
    pub nargs: u32,
    pub mem_size: u32,
    /// 1: DDR is current, the worker may use its mapping of the slice directly
    pub direct: u32,
    // DONE (worker → broker)
    pub status: u32,
    pub code: u32,
    pub nres: u32,
    /// the worker wrote its mapping directly (the broker invalidates the cache)
    pub dirty: u32,
    // MEMOP / MEMDONE
    pub m_op: u32,
    pub m_addr: u32,
    pub m_len: u32,
    pub m_fault: u32,
    /// the worker's time serving the call, ns (profiling, WPU_PROFILE)
    pub svc_ns: u32,
    /// small writes the worker made in its mapping (dirty = 0): (addr, len) each; the
    /// broker writes them again through the WPU's port, which keeps its cache
    /// coherent, instead of invalidating the whole cache
    pub nw: u32,
    pub wr: [[u32; 2]; MAX_WRITES],
    /// slot 0 only (R2): the slots that have a thread (bit per slot), and a futex word
    /// the daemon bumps when it sets one
    pub spawned: AtomicU32,
    pub spawn_seq: AtomicU32,
    pub args: [u64; MAX_ARGS],
    pub results: [u64; MAX_RESULTS],
    pub data: [u8; DATA],
}

pub const SIZE: usize = size_of::<Mbox>().next_multiple_of(4096);

/// A mapped mailbox. Fields other than `state` are only touched by the side whose
/// turn it is; `state` moves the turn with release/acquire ordering.
pub struct Shared(pub *mut Mbox);

unsafe impl Send for Shared {}
unsafe impl Sync for Shared {}

impl Shared {
    /// Map the mailbox in `fd` (a memfd of `SIZE` bytes).
    pub fn map(fd: i32) -> Result<Shared, String> {
        Shared::map_n(fd, 1)
    }

    /// Create a new mailbox; returns it and its fd (for the worker).
    pub fn create(name: &str) -> Result<(Shared, i32), String> {
        Shared::create_n(name, 1)
    }

    /// Create `n` mailbox slots in one memfd (a program with threads, R2); returns
    /// slot 0 (`slot` gives the others) and the fd.
    pub fn create_n(name: &str, n: usize) -> Result<(Shared, i32), String> {
        let c = std::ffi::CString::new(name).unwrap();
        let fd = unsafe { libc::memfd_create(c.as_ptr(), 0) };
        if fd < 0 || unsafe { libc::ftruncate(fd, (n * SIZE) as libc::off_t) } != 0 {
            return Err(format!("mailbox: {}", std::io::Error::last_os_error()));
        }
        Ok((Shared::map_n(fd, n)?, fd))
    }

    /// Map `n` mailbox slots from `fd`.
    pub fn map_n(fd: i32, n: usize) -> Result<Shared, String> {
        let p = unsafe {
            libc::mmap(std::ptr::null_mut(), n * SIZE, libc::PROT_READ | libc::PROT_WRITE, libc::MAP_SHARED, fd, 0)
        };
        if p == libc::MAP_FAILED {
            return Err(format!("map the mailbox: {}", std::io::Error::last_os_error()));
        }
        Ok(Shared(p as *mut Mbox))
    }

    /// Slot `i` of a mailbox made by `create_n` (this is slot 0).
    pub fn slot(&self, i: usize) -> Shared {
        Shared(unsafe { (self.0 as *mut u8).add(i * SIZE) } as *mut Mbox)
    }

    /// Unmap `n` slots (this is slot 0).
    pub fn unmap(&self, n: usize) {
        unsafe { libc::munmap(self.0 as *mut _, n * SIZE) };
    }

    /// Slot 0 (R2): slot `i` has a thread now; wakes the client's dispatcher.
    pub fn announce(&self, i: usize) {
        let m = self.m();
        m.spawned.fetch_or(1 << i, Ordering::Release);
        m.spawn_seq.fetch_add(1, Ordering::Release);
        unsafe {
            libc::syscall(libc::SYS_futex, &m.spawn_seq as *const AtomicU32, libc::FUTEX_WAKE, i32::MAX, 0, 0, 0);
        }
    }

    #[allow(clippy::mut_from_ref)]
    pub fn m(&self) -> &mut Mbox {
        unsafe { &mut *self.0 }
    }

    fn state(&self) -> &AtomicU32 {
        unsafe { &(*self.0).state }
    }

    /// The state word's address: a futex wake there makes `wait_tick` tick at once.
    pub fn state_addr(&self) -> usize {
        self.state() as *const AtomicU32 as usize
    }

    /// Hand the turn over: earlier writes to the mailbox (and to DDR) first.
    pub fn post(&self, s: u32) {
        barrier();
        self.state().store(s, Ordering::Release);
        unsafe {
            libc::syscall(libc::SYS_futex, self.state() as *const AtomicU32, libc::FUTEX_WAKE, 1, 0, 0, 0);
        }
    }

    /// Wait until the state is one of `want`; returns it, or None once `alive` says
    /// the other side is gone. Spins briefly first (the other side usually runs on
    /// another core), then sleeps on the futex, checking `alive` every 50 ms.
    pub fn wait(&self, want: &[u32], alive: &dyn Fn() -> bool) -> Option<u32> {
        self.wait_tick(want, alive, 50, &mut || {})
    }

    /// `wait`, calling `tick` every `ms` milliseconds once it sleeps.
    pub fn wait_tick(&self, want: &[u32], alive: &dyn Fn() -> bool, ms: i64, tick: &mut dyn FnMut())
                     -> Option<u32> {
        let st = self.state();
        for i in 0..20_000u32 {
            let s = st.load(Ordering::Acquire);
            if want.contains(&s) {
                return Some(s);
            }
            if i % 64 == 63 {
                std::hint::spin_loop();
            }
        }
        loop {
            let s = st.load(Ordering::Acquire);
            if want.contains(&s) {
                return Some(s);
            }
            if !alive() {
                return None;
            }
            tick();
            // tv_nsec below one second, or the kernel refuses the wait (EINVAL) at once
            let ts = libc::timespec { tv_sec: ms / 1000, tv_nsec: ms % 1000 * 1_000_000 };
            unsafe {
                libc::syscall(libc::SYS_futex, st as *const AtomicU32, libc::FUTEX_WAIT, s, &ts, 0, 0);
            }
        }
    }
}

/// Order normal and device memory accesses before the state change (aarch64: the
/// worker's slice is device memory).
pub fn barrier() {
    #[cfg(target_arch = "aarch64")]
    unsafe {
        std::arch::asm!("dsb sy")
    };
    std::sync::atomic::fence(Ordering::SeqCst);
}
