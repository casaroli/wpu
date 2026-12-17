//! Timestamps for diagnosis (`WPU_MARKS=N`, N million records; 1 if not a number):
//! each mark is a 32-byte record appended without a lock to a file in /dev/shm
//! mapped into memory (`wpu-marks.PID`): CLOCK_MONOTONIC in ns, the thread, the CPU,
//! what (`M`) and two values. `tools/board/marks.py` reads them. Unset, a mark costs
//! one load. The PYNQ kernel has no ftrace: these stand in for it (D-089's switch).
//! A mark makes one system call, getcpu: the client opens its file before its sandbox
//! (`start`), and its seccomp filter lets getcpu through only while marks are on.

use std::sync::OnceLock;
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};

/// What a mark records (a, b): keep in step with tools/board/marks.py.
#[derive(Clone, Copy)]
#[repr(u16)]
pub enum M {
    /// the caches emptied for program a (sched)
    Flush = 1,
    /// program a has the core (sched)
    Owner = 2,
    /// program a's turn ends at its boundary, b ns after it (sched)
    Boundary = 3,
    /// program a gave the core up (sched)
    GiveUp = 4,
    /// a thread of program a woke in `take` (b: its wait timed out)
    Wake = 5,
    /// a thread of program a took context b
    Taken = 6,
    /// context a poked
    Poke = 7,
    /// a thread unparks into context a (start, end)
    Unpark0 = 8,
    Unpark1 = 9,
    /// context a told to go (b: the command)
    Go = 10,
    /// context a seen stopped (b: its state)
    Stop = 11,
    /// a host call on context a (start; end once the host answered)
    Hc0 = 12,
    Hc1 = 13,
    /// a thread parks out of context a (start, end)
    Park0 = 14,
    Park1 = 15,
    /// the daemon posts call a to the client; the client's DONE seen
    Post = 16,
    Done = 17,
    /// program a is client pid b
    Prog = 18,
    /// the waiter for context a sleeps on the interrupt; it woke (b: stopped)
    IrqSleep = 19,
    IrqWake = 20,
    /// the client: call a received; answered
    CCall = 21,
    CDone = 22,
    /// counters at Go and at Stop: a = the context's CYCLES | RETIRED << 32,
    /// b = the core's IC_FILLS | SWITCHES << 32 (low words)
    GoCtr = 23,
    StopCtr = 24,
    /// the run loop's wait for context a returned b (1: stopped; 0: poked or timed out)
    WaitRet = 25,
    /// the run loop asked whether the client is stopped (start; end, b: it is)
    Paused0 = 26,
    Paused1 = 27,
    /// program a's memory buffer is at window offset b
    Buf = 28,
    /// program a's gate opened (b = 1) or shut (b = 0) (sched, Slots)
    Gate = 29,
    /// the client found its gate shut; it opened (a: the client's call in progress)
    GateWait = 30,
    GatePass = 31,
}

struct Buf {
    p: *mut u64,
    cap: usize,
    n: AtomicUsize,
}
// SAFETY: each record is written by the one thread that took its index
unsafe impl Send for Buf {}
unsafe impl Sync for Buf {}

static B: OnceLock<Option<Buf>> = OnceLock::new();

fn init() -> Option<Buf> {
    let v = std::env::var("WPU_MARKS").ok()?;
    let cap = v.parse::<usize>().unwrap_or(1).clamp(1, 64) << 20;
    let path = std::ffi::CString::new(format!("/dev/shm/wpu-marks.{}", std::process::id())).ok()?;
    // SAFETY: plain system calls on our own file; the mapping lives as long as the process
    unsafe {
        let fd = libc::open(path.as_ptr(), libc::O_RDWR | libc::O_CREAT | libc::O_TRUNC | libc::O_CLOEXEC, 0o644);
        if fd < 0 {
            return None;
        }
        let len = cap * 32;
        if libc::ftruncate(fd, len as libc::off_t) != 0 {
            libc::close(fd);
            return None;
        }
        // populated now: no page fault in a mark
        let p = libc::mmap(std::ptr::null_mut(), len, libc::PROT_READ | libc::PROT_WRITE,
                           libc::MAP_SHARED | libc::MAP_POPULATE, fd, 0);
        libc::close(fd);
        if p == libc::MAP_FAILED {
            return None;
        }
        Some(Buf { p: p as *mut u64, cap, n: AtomicUsize::new(0) })
    }
}

/// Threads by number, in the order of their first mark (no system call)
static NEXT: AtomicU32 = AtomicU32::new(1);
thread_local! {
    static TID: u64 = NEXT.fetch_add(1, Ordering::Relaxed) as u64;
}

/// Marks on (and the file open)? One load once it is.
pub fn on() -> bool {
    B.get().is_some_and(|b| b.is_some())
}

/// Open the file now, if marks are on (before a sandbox); true: they are.
pub fn start() -> bool {
    B.get_or_init(init).is_some()
}

#[inline]
pub fn mark(m: M, a: u64, b: u64) {
    let Some(buf) = B.get_or_init(init) else { return };
    let i = buf.n.fetch_add(1, Ordering::Relaxed);
    if i >= buf.cap {
        return;
    }
    let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    // SAFETY: clock_gettime and sched_getcpu write nothing of ours but `ts`
    let cpu = unsafe {
        libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts);
        libc::sched_getcpu()
    };
    let ns = ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64;
    let tid = TID.with(|t| *t);
    // SAFETY: record i is inside the mapping and this thread's alone
    unsafe {
        let r = buf.p.add(i * 4);
        r.add(1).write_volatile((tid & 0xFFFF_FFFF) | (cpu as u64 & 0xFFFF) << 32 | (m as u64) << 48);
        r.add(2).write_volatile(a);
        r.add(3).write_volatile(b);
        r.write_volatile(ns); // last: a record with a time is whole
    }
}
