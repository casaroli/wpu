//! The stop interrupt (D-069): the WPU raises PL-PS IRQ0 while a context that has its
//! IRQ_EN bit set is pending in IRQ_PEND (it left RUNNING). On the board the line is
//! the PYNQ image's "fabric" UIO device (generic-uio, GIC SPI 89).
//!
//! A waiter spins on the context's STATE for a short while (a host call usually comes
//! back within microseconds) and then sleeps: it enables its context's bit, clears the
//! bit's stale pending state, checks STATE once more, and waits. One thread takes the
//! interrupt, reads and clears IRQ_PEND, and wakes the contexts whose bits were set.
//! A context's bit is enabled only while its waiter sleeps, so the spin path costs no
//! interrupts.

use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use crate::regs::{REG, g};
use crate::transport::Transport;

struct State {
    /// contexts whose waiter sleeps (IRQ_EN as written)
    en: u32,
    /// contexts the interrupt thread saw stop, not yet consumed
    events: u32,
}

pub struct Irq {
    t: Arc<dyn Transport>,
    st: Mutex<State>,
    cv: Condvar,
    spin: Duration,
    pub interrupts: std::sync::atomic::AtomicU64,
}

/// The UIO device named `name` (/sys/class/uio/uioN/name), opened.
fn open_uio(name: &str) -> Result<i32, String> {
    let dir = std::fs::read_dir("/sys/class/uio").map_err(|e| format!("/sys/class/uio: {e}"))?;
    for e in dir.flatten() {
        let n = std::fs::read_to_string(e.path().join("name")).unwrap_or_default();
        if n.trim() == name {
            let dev = format!("/dev/{}", e.file_name().to_string_lossy());
            let c = std::ffi::CString::new(dev.clone()).unwrap();
            let fd = unsafe { libc::open(c.as_ptr(), libc::O_RDWR | libc::O_CLOEXEC) };
            if fd < 0 {
                return Err(format!("open {dev}: {}", std::io::Error::last_os_error()));
            }
            return Ok(fd);
        }
    }
    Err(format!("no UIO device named {name} (the PYNQ image's PL interrupt)"))
}

impl Irq {
    /// Take the interrupt of UIO device `name`, which the cores behind `ts` share, and
    /// start the interrupt thread; an `Irq` for each core.
    pub fn start(ts: Vec<Arc<dyn Transport>>, name: &str, spin: Duration) -> Result<Vec<Arc<Irq>>, String> {
        let fd = open_uio(name)?;
        let irqs: Vec<Arc<Irq>> = ts.into_iter().map(|t| {
            t.write(REG | g::IRQ_EN, 0);
            t.write(REG | g::IRQ_PEND, u32::MAX);
            Arc::new(Irq { t, st: Mutex::new(State { en: 0, events: 0 }), cv: Condvar::new(), spin,
                           interrupts: 0.into() })
        }).collect();
        let all = irqs.clone();
        std::thread::Builder::new().name("wpu-irq".into()).spawn(move || Irq::run(fd, &all))
            .map_err(|e| e.to_string())?;
        Ok(irqs)
    }

    fn run(fd: i32, irqs: &[Arc<Irq>]) {
        loop {
            // unmask (generic-uio masks the line when it fires), then wait for it
            let one: u32 = 1;
            unsafe { libc::write(fd, &one as *const u32 as *const _, 4) };
            let mut n: u32 = 0;
            let k = unsafe { libc::read(fd, &mut n as *mut u32 as *mut _, 4) };
            if k != 4 {
                if std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                eprintln!("wpu-irq: read: {}", std::io::Error::last_os_error());
                std::thread::sleep(Duration::from_millis(10));
                continue;
            }
            // the line stays up while any core has a bit pending and enabled: one that
            // comes after its core was read raises it again
            for i in irqs {
                i.take();
            }
        }
    }

    /// Take this core's stops and wake their waiters.
    fn take(&self) {
        let pend = self.t.read(REG | g::IRQ_PEND);
        if pend == 0 {
            return;
        }
        self.interrupts.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        self.t.write(REG | g::IRQ_PEND, pend);
        let mut st = self.st.lock().unwrap();
        st.events |= pend & st.en;
        drop(st);
        self.cv.notify_all();
    }

    fn running(&self, ctx: u32) -> bool {
        crate::transport::live(&*self.t, ctx)
    }

    /// Wait until context `ctx` is not live (RUNNING, or WAITING without a timeout:
    /// o_run): spin, then sleep on the interrupt.
    /// False after `timeout`, or as soon as `ctx`'s bit in `pokes` is set (`wake`).
    pub fn wait_stop(&self, ctx: u32, timeout: Duration, pokes: &AtomicU32) -> bool {
        let t0 = Instant::now();
        let spin_end = t0 + self.spin.min(timeout);
        while self.running(ctx) {
            if pokes.load(Ordering::SeqCst) >> ctx & 1 != 0 {
                return false;
            }
            if Instant::now() >= spin_end {
                crate::mark::mark(crate::mark::M::IrqSleep, ctx as u64, 0);
                let s = self.sleep(ctx, t0 + timeout, pokes);
                crate::mark::mark(crate::mark::M::IrqWake, ctx as u64, s as u64);
                return s;
            }
        }
        true
    }

    /// Wake the sleepers (`wait_stop`) to look at their pokes: the poker set its bit
    /// first, and a sleeper checks it under the lock taken here.
    pub fn wake(&self) {
        let _g = self.st.lock().unwrap();
        self.cv.notify_all();
    }

    fn sleep(&self, ctx: u32, end: Instant, pokes: &AtomicU32) -> bool {
        let bit = 1u32 << ctx;
        let mut st = self.st.lock().unwrap();
        st.en |= bit;
        st.events &= !bit;
        self.t.write(REG | g::IRQ_EN, st.en);
        self.t.write(REG | g::IRQ_PEND, bit); // a stop from before is not this one
        let stopped = loop {
            // the interrupt thread sets our event under this lock, so a stop after
            // this check wakes the wait below
            if !self.running(ctx) {
                break true;
            }
            if pokes.load(Ordering::SeqCst) & bit != 0 {
                break false;
            }
            let now = Instant::now();
            if now >= end {
                break false;
            }
            st = self.cv.wait_timeout(st, end - now).unwrap().0;
            st.events &= !bit;
        };
        st.en &= !bit;
        self.t.write(REG | g::IRQ_EN, st.en);
        stopped
    }
}
