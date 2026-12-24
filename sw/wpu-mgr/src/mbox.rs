//! The broker ↔ worker mailbox (D-066): one shared-memory region per tenant (a memfd
//! both processes map), a state word both sides wait on (futex), the host call's
//! arguments and results, and a data area for memory requests.
//!
//!   broker: CALL ─▶ worker serves; for memory it cannot reach itself:
//!                   worker: MEMOP ─▶ broker copies ─▶ MEMDONE ─▶ worker ...
//!           worker: DONE ─▶ broker writes the results, resumes the context
//!                   or, for results that need memory of the program's (WASI 0.2):
//!                   ALLOC ─▶ broker runs the program's cabi_realloc (D-095)
//!                   ─▶ ALLOCATED ─▶ worker writes them ... ALLOC or DONE
//!                   or, in a composition (D-098), for a call into another program:
//!                   RUN (or ALLOC in that program) ─▶ broker runs its function; the
//!                   function's own host calls come as CALLs, served as any other
//!                   ─▶ RAN ─▶ worker goes on
//!                   or, for a call that waits (WASI 0.3, D-101): DONE with R_LEAVE: the
//!                   program is left in its host call, and whoever ran it hears that by
//!                   RAN; a RUN of function LEFT goes on with it, the call's results as
//!                   its arguments
//!   broker: QUIT ─▶ the worker exits
//!
//! A program with threads (R2) has a slot like this per thread, one after another
//! in the same memfd (slot 0: the main thread). The daemon sets a thread's bit in
//! slot 0's `spawned` and bumps `spawn_seq` (a futex) before the thread's first call;
//! the client then serves that slot too.
//!
//! Slot 0's `gate` (Slots, D-091): the daemon shuts it when the program's turn ends
//! and opens it when the next one starts; the client serves host calls in steps of at
//! most STEP bytes of memory (SYS_STEP through a system call) and looks at the gate
//! before each (`pass`), so the work of a call that spans a boundary waits for the
//! program's next turn instead of running in another program's.

use std::sync::atomic::{AtomicI32, AtomicU32, AtomicUsize, Ordering};

use crate::wpu::HostResult;

pub const IDLE: u32 = 0;
pub const CALL: u32 = 1;
pub const MEMOP: u32 = 2;
pub const MEMDONE: u32 = 3;
pub const DONE: u32 = 4;
pub const QUIT: u32 = 5;
/// `idx` of a CALL no program made: run the composition's task (wasi3.rs), answer
/// with its status
pub const TASK: u32 = u32::MAX;
/// `idx` of a RUN: go on with the call the program was left in, whose results are `args`
pub const LEFT: u32 = u32::MAX;
/// `results[..nres]`: the blocks to allocate, align << 32 | size each
pub const ALLOC: u32 = 6;
/// `results`: their addresses; `mem_size` and `direct` as for CALL (the memory may
/// have grown)
pub const ALLOCATED: u32 = 7;
/// run function `idx` of program `prog` with `args[..nargs]` (a composition, D-098)
pub const RUN: u32 = 8;
/// it returned `results[..nres]` (or the addresses of an ALLOC in another program than
/// the caller), or nres LEFT: it was left in a host call; `mem_size` and `direct`: that
/// program's
pub const RAN: u32 = 9;

pub const MAX_ARGS: usize = 64;
pub const MAX_RESULTS: usize = 16;
pub const DATA: usize = 64 << 10;
/// Small writes the worker reports instead of a cache invalidation: at most this many
/// ranges of at most WRITES_BYTES in all
pub const MAX_WRITES: usize = 8;
pub const WRITES_BYTES: u32 = 256;
/// The most guest memory the client copies between looks at its gate: 16 KiB take
/// about 0.1 ms through an uncached mapping and a tenth of that through a cached one
/// (D-104), well inside the pad between two turns (sched::PAD, 5 ms)
pub const STEP: usize = 16 << 10;
/// The most one of its system calls moves (a write into the page cache, getrandom
/// fills a quarter of this): about a millisecond on the board's A53
pub const SYS_STEP: usize = 256 << 10;

// results: status
pub const R_OK: u32 = 0;
pub const R_EXIT: u32 = 1;
pub const R_TRAP: u32 = 2;
pub const R_LEAVE: u32 = 3;
// memory requests
pub const M_READ: u32 = 1;
pub const M_WRITE: u32 = 2;

#[repr(C)]
pub struct Mbox {
    pub state: AtomicU32,
    // CALL, ALLOCATED (broker → worker)
    pub idx: u32,
    pub nargs: u32,
    pub mem_size: u32,
    /// 1: DDR is current, the worker may use its mapping of the slice directly
    pub direct: u32,
    // DONE, ALLOC (worker → broker)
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
    /// slot 0 only (Slots, D-091): nonzero while the program's turn is over; a futex
    /// word the daemon wakes when it opens
    pub gate: AtomicU32,
    // a composition (D-098); else 0
    /// CALL: whose; ALLOC, RUN: the program to run in; MEMOP: whose memory
    pub prog: u32,
    /// whose memory `dirty` is about, a bit each (`wr`: one program's)
    pub wprogs: u32,
    pub args: [u64; MAX_ARGS],
    pub results: [u64; MAX_RESULTS],
    pub data: [u8; DATA],
}

pub const SIZE: usize = size_of::<Mbox>().next_multiple_of(4096);
const _: () = assert!(std::mem::offset_of!(Mbox, gate) + 4 <= 4096);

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

    /// The worker's answer to a call, for DONE.
    pub fn answer(&self, r: HostResult) {
        let m = self.m();
        match r {
            HostResult::Ok(v) => {
                m.status = R_OK;
                m.nres = v.len().min(MAX_RESULTS) as u32;
                m.results[..m.nres as usize].copy_from_slice(&v[..m.nres as usize]);
            }
            HostResult::Exit(c) => {
                m.status = R_EXIT;
                m.code = c;
            }
            HostResult::Trap(c) => {
                m.status = R_TRAP;
                m.code = c;
            }
            HostResult::Leave => m.status = R_LEAVE,
            HostResult::Guest(_) | HostResult::Fail(_) => unreachable!(),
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

/// The daemon's hold on a program's gate (slot 0's `gate`): the mailbox's first page
/// mapped on its own, so that it lives as long as the scheduler keeps it, whatever
/// becomes of the mailbox's mapping. Dropped, it opens the gate.
pub struct Gate(*mut libc::c_void);

unsafe impl Send for Gate {}
unsafe impl Sync for Gate {}

impl Gate {
    pub fn map(fd: i32) -> Result<Gate, String> {
        let p = unsafe {
            libc::mmap(std::ptr::null_mut(), 4096, libc::PROT_READ | libc::PROT_WRITE, libc::MAP_SHARED, fd, 0)
        };
        if p == libc::MAP_FAILED {
            return Err(format!("map the gate: {}", std::io::Error::last_os_error()));
        }
        Ok(Gate(p))
    }

    fn word(&self) -> &AtomicU32 {
        unsafe { &*((self.0 as *const u8).add(std::mem::offset_of!(Mbox, gate)) as *const AtomicU32) }
    }

    pub fn set(&self, open: bool) {
        let w = self.word();
        w.store(!open as u32, Ordering::Release);
        if open {
            unsafe { libc::syscall(libc::SYS_futex, w as *const AtomicU32, libc::FUTEX_WAKE, i32::MAX, 0, 0, 0) };
        }
    }
}

impl Drop for Gate {
    fn drop(&mut self) {
        self.set(true);
        unsafe { libc::munmap(self.0, 4096) };
    }
}

/// The client's gate (slot 0's `gate` in its mapping), once `use_gate` named it, and
/// the daemon's socket.
static GATE: AtomicUsize = AtomicUsize::new(0);
static GATE_SOCK: AtomicI32 = AtomicI32::new(-1);

/// The client (wpu-run): from now on `pass` waits while the gate of mailbox `mb`
/// (slot 0) is shut; `sock` is the daemon's socket (a daemon that is gone lets it on).
pub fn use_gate(mb: &Shared, sock: i32) {
    GATE_SOCK.store(sock, Ordering::Relaxed);
    GATE.store(&mb.m().gate as *const AtomicU32 as usize, Ordering::Release);
}

/// Whether this process has a gate (`use_gate`).
pub fn gated() -> bool {
    GATE.load(Ordering::Relaxed) != 0
}

/// Between two steps of a host call: wait while the program's turn is over (its gate
/// is shut). One load while it is open; nothing in a process without a gate.
pub fn pass() {
    let p = GATE.load(Ordering::Acquire);
    if p == 0 {
        return;
    }
    let g = unsafe { &*(p as *const AtomicU32) };
    if g.load(Ordering::Acquire) == 0 {
        return;
    }
    crate::mark::mark(crate::mark::M::GateWait, 0, 0);
    let sock = GATE_SOCK.load(Ordering::Relaxed);
    loop {
        let ts = libc::timespec { tv_sec: 0, tv_nsec: 100_000_000 };
        unsafe { libc::syscall(libc::SYS_futex, g as *const AtomicU32, libc::FUTEX_WAIT, 1, &ts, 0, 0) };
        if g.load(Ordering::Acquire) == 0 || crate::daemon::peer_gone(sock) {
            break;
        }
    }
    crate::mark::mark(crate::mark::M::GatePass, 0, 0);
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
