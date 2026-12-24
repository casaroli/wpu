//! Signals to a program (D-071, D-102): SIGTERM, SIGINT and SIGHUP ask a WASI 0.3 task to
//! end. Only a task lifted with a callback can be told, so only for one are they caught;
//! any other program ends with wpu-run, at once. So does this one at the second signal.
//! After a program that let itself be cancelled, wpu-run ends by the signal, as the
//! shell expects of a program that was asked to.

use std::sync::atomic::{AtomicI32, Ordering};

const CAUGHT: [i32; 3] = [libc::SIGTERM, libc::SIGINT, libc::SIGHUP];

/// The signal that came; the one the program ended for. 0: none.
static ASKED: AtomicI32 = AtomicI32::new(0);
static ENDED: AtomicI32 = AtomicI32::new(0);

/// raise(), by a system call the sandbox lets through (worker.rs; musl's own uses tkill).
fn raise(sig: i32) {
    unsafe { libc::syscall(libc::SYS_tgkill, libc::getpid(), libc::syscall(libc::SYS_gettid), sig) };
}

/// (Only what may be called in a signal handler; the signal's own action is the default
/// again when this runs, SA_RESETHAND.)
extern "C" fn on(sig: i32) {
    if ASKED.swap(sig, Ordering::AcqRel) != 0 {
        raise(sig);
    }
}

/// Catch them, but for those this process was started to ignore (nohup).
pub fn catch() {
    for sig in CAUGHT {
        unsafe {
            let mut a: libc::sigaction = std::mem::zeroed();
            if libc::sigaction(sig, std::ptr::null(), &mut a) != 0 || a.sa_sigaction == libc::SIG_IGN {
                continue;
            }
            a.sa_sigaction = on as extern "C" fn(i32) as usize;
            a.sa_flags = libc::SA_RESETHAND | libc::SA_RESTART;
            libc::sigemptyset(&mut a.sa_mask);
            libc::sigaction(sig, &a, std::ptr::null_mut());
        }
    }
}

pub fn asked() -> Option<i32> {
    Some(ASKED.load(Ordering::Acquire)).filter(|&s| s != 0)
}

/// The program let itself be cancelled: the status it ends with.
pub fn ended() -> u32 {
    let s = ASKED.load(Ordering::Acquire);
    ENDED.store(s, Ordering::Release);
    128 + s as u32
}

/// End this process by the signal the program ended for, if it did.
pub fn pass_on() {
    let s = ENDED.load(Ordering::Acquire);
    if s != 0 {
        unsafe { libc::signal(s, libc::SIG_DFL) };
        raise(s);
    }
}

/// Sleep until a signal comes, or for `d`. (One that comes just before the sleep does
/// not cut it short: callers keep `d` to a second.)
pub fn sleep(d: std::time::Duration) {
    unsafe { libc::poll(std::ptr::null_mut(), 0, d.as_nanos().div_ceil(1_000_000) as i32) };
}
