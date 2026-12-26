//! The threads of one program (R2, D-076, D-077, D-080): each runs in a hardware
//! context of its own, on the program's code and memory, and the daemon serves them
//! together. `Group` is what they share; `wpu::Program` runs each one.
//!
//! - **thread-spawn** (`wasi.thread-spawn`, served by the daemon) gives the new thread
//!   a mailbox slot and an OS thread of the daemon, which waits for a context like a
//!   swapped-out program (D-072), instantiates the module again on the same memory
//!   (globals and table anew, memory as it is), runs its start function, then
//!   `wasi_thread_start(tid, arg)`.
//! - **Waits** without a timeout stay in the core (WAITING, woken by a notify). The
//!   manager *keeps* a wait when it has a timeout (the core stops such a wait to the
//!   host) and when it parks a waiter to give its context away (D-072). A waiter is
//!   parked by PARK (VERSION 10, D-080), which the core decides against a notify: the
//!   context is HALTED after it if it was parked, else a notify woke it first. A kept
//!   wait out of its context has its address in the core's notify filter (KW, shared
//!   by every program; physical addresses never match another program's), or, when
//!   the filter is full, SWAIT set for every context of the program (any address);
//!   then a notify on it with count left stops to the host (HC_NOTIFY) and the
//!   manager wakes the kept waits on its address, oldest first. The core parks a wait
//!   only while one of the two holds, and the group's lock is held from before the
//!   PARK until the wait is kept, so no notify falls between.
//! - **memory.grow** zeroes the new pages, then one GROW (VERSION 10) gives the new
//!   size to every context on the program's memory, running or not, and `mem` gets
//!   it, all under `world` written: every start, RESUME and WAKE of a context holds it
//!   for reading and raises that context's MEM to `mem` first.
//! - **Two cores (D-114):** each thread has a home, one of the program's cores (`Place`),
//!   and takes its contexts there. Homes and cores change only while no thread of the program
//!   holds a context (`move_to`). A kept wait is in the filter of one core: a notify asks both.
//! - **The end:** `proc_exit` or a trap in any thread, `_start` returning, or an error
//!   ends the program (`finish`): the other threads halt and give their contexts back.

use std::sync::atomic::{AtomicU8, AtomicU32, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, RwLock};
use std::time::{Duration, Instant};

use crate::regs::{CTX_REGS, REG, g, r};
use crate::wpu::Wpu;

/// The import that starts a thread (wasi-threads), and the export a thread runs.
pub const SPAWN_MODULE: &str = "wasi";
pub const SPAWN: &str = "thread-spawn";
pub const THREAD_START: &str = "wasi_thread_start";
/// Threads of one program at most, the main one included (`--threads`); also the
/// mailbox slots of a threaded program.
pub const MAX_THREADS: usize = 32;
/// A wait's result when its timeout passed.
pub const TIMED_OUT: u32 = 2;

/// A wait the manager keeps (D-076's software path).
struct Kept {
    slot: usize,
    pa: u32,
    seq: u64,
    deadline: Option<Instant>,
    /// out of its context; else still WAITING in it (a wait with a timeout)
    parked: bool,
    /// parked with its address in this core's notify filter (none: counted in `overflow`)
    kw: Option<Arc<Wpu>>,
    /// once woken: 0 (a notify), 2 (timed out)
    result: Option<u32>,
}

/// How a program ended, first come first served.
#[derive(Debug, Clone)]
pub struct End {
    pub kind: u32,
    pub code: u32,
    pub pc: u32,
    pub msg: String,
}

#[derive(Default)]
pub struct State {
    /// live threads by mailbox slot: (tid, the context it holds)
    pub threads: Vec<Option<(u32, Option<u32>)>>,
    pub next_tid: u32,
    pub end: Option<End>,
    kept: Vec<Kept>,
    seq: u64,
    /// parked kept waits the notify filter had no room for: SWAIT is set for the
    /// program's contexts while > 0
    overflow: usize,
    /// threads spawned and contexts swapped, for the log
    pub spawned: u64,
    pub kept_total: u64,
    pub host_wakes: u64,
    pub timeouts: u64,
    pub grows: u64,
    /// the threads' sums, as each ends (the program's report)
    pub retired: u64,
    pub host_calls: u64,
    pub host_ns: u64,
    pub swaps: u64,
    /// host calls whose memory went through the host port: the write buffer did not
    /// drain in time (other threads kept storing)
    pub port_fallbacks: u64,
}

/// Each thread's home, an index into the place's cores.
#[derive(Default)]
pub struct Homes([AtomicU8; MAX_THREADS]);

impl Homes {
    pub fn of(&self, slot: usize) -> usize {
        self.0[slot].load(Ordering::Acquire) as usize
    }
}

/// Where a program's threads run.
pub struct Place {
    /// one core, or two that are linked
    pub cores: Vec<Arc<Wpu>>,
    /// the program's number on the link (GROUP); 0: on one core
    pub link: u32,
}

pub struct Group {
    pub st: Mutex<State>,
    pub cv: Condvar,
    /// read: a context of the program starts or goes on (its MEM raised to `mem`
    /// first); written: memory.grow
    pub world: RwLock<()>,
    /// MEM, the memory's size in bytes, for every thread (changed under `world`)
    pub mem: AtomicU32,
    /// the cores it runs on (they change only while the program holds no context: `move_to`)
    at: RwLock<Arc<Place>>,
    /// each thread's home, an index into the place's cores (it changes with them)
    homes: Arc<Homes>,
    /// with isolation (D-089): the program's id in the scheduler, and its turns
    pub iso: std::sync::OnceLock<(u64, Arc<dyn crate::wpu::Turn>)>,
}

impl Group {
    pub fn new(wpu: Arc<Wpu>, mem: u32, max_threads: usize) -> Arc<Group> {
        let mut st = State { next_tid: 1, ..State::default() };
        st.threads = vec![None; max_threads.max(1)];
        st.threads[0] = Some((0, None));
        Arc::new(Group { st: Mutex::new(st), cv: Condvar::new(), world: RwLock::new(()),
                         mem: AtomicU32::new(mem), at: RwLock::new(Arc::new(Place { cores: vec![wpu], link: 0 })),
                         homes: Default::default(), iso: std::sync::OnceLock::new() })
    }

    pub fn lock(&self) -> MutexGuard<'_, State> {
        self.st.lock().unwrap()
    }

    pub fn place(&self) -> Arc<Place> {
        self.at.read().unwrap().clone()
    }

    /// Thread `slot`'s home: the index of its core in the place's.
    pub fn home(&self, slot: usize) -> usize {
        self.homes.of(slot)
    }

    pub fn homes(&self) -> Arc<Homes> {
        self.homes.clone()
    }

    /// Thread `slot`'s core.
    pub fn wpu(&self, slot: usize) -> Arc<Wpu> {
        self.place().cores[self.home(slot)].clone()
    }

    /// The program goes to the cores `to` (R4 steps C and E), all its contexts given back, each
    /// thread to the home that `home` says: the waits it keeps go from the old cores' notify filters
    /// into the new ones'.
    /// `st` is its lock, taken before the one on where the program is (`daemon::Home`): in the
    /// order in which a thread of it asks its scheduler something.
    pub fn move_to(&self, st: &mut State, to: Place, home: &dyn Fn(usize) -> usize) {
        let kept: Vec<usize> = (0..st.kept.len()).filter(|&i| st.kept[i].parked).collect();
        for &i in &kept {
            let (pa, kw) = (st.kept[i].pa, st.kept[i].kw.take());
            self.filter_off(st, pa, kw);
        }
        *self.at.write().unwrap() = Arc::new(to);
        for (slot, h) in self.homes.0.iter().enumerate() {
            h.store(home(slot) as u8, Ordering::Release);
        }
        for &i in &kept {
            let (slot, pa) = (st.kept[i].slot, st.kept[i].pa);
            st.kept[i].kw = self.filter_on(st, slot, pa);
        }
    }

    /// Its addresses' tag in the notify filter: the program, with isolation.
    fn tag(&self) -> u64 {
        self.iso.get().map_or(0, |x| x.0)
    }

    /// SWAIT of the context that thread `slot` holds. On two cores the write has arrived when
    /// this returns: a PARK on the other core may follow, on another port.
    fn swait(&self, slot: usize, ctx: u32, on: bool) {
        let at = self.place();
        let w = &at.cores[self.home(slot)];
        let mut s = w.swait.lock().unwrap();
        let v = if on { *s | 1 << ctx } else { *s & !(1 << ctx) };
        if v != *s {
            *s = v;
            w.t.write(REG | g::SWAIT, v);
            if at.cores.len() > 1 {
                w.t.read(REG | g::SWAIT);
            }
        }
    }

    /// Thread `slot` holds context `ctx` now (Some), or none (parked, ended).
    pub fn hold(&self, slot: usize, ctx: Option<u32>) {
        let mut st = self.lock();
        let parked = st.overflow > 0;
        let Some(Some(t)) = st.threads.get_mut(slot) else { return };
        let old = std::mem::replace(&mut t.1, ctx);
        if let Some(c) = old {
            self.swait(slot, c, false);
        }
        if let (Some(c), true) = (ctx, parked) {
            self.swait(slot, c, true);
        }
    }

    /// A wait on `pa` goes out of its context: its address in the notify filter, or,
    /// with no room there, SWAIT for every context the program holds while any such
    /// wait is kept. The filter is that of `slot`'s core, the one that parks it; None: there was
    /// no room.
    fn filter_on(&self, st: &mut State, slot: usize, pa: u32) -> Option<Arc<Wpu>> {
        let w = self.wpu(slot);
        if w.kw_add(pa, self.tag()) {
            return Some(w);
        }
        st.overflow += 1;
        if st.overflow == 1 {
            self.swait_all(st, true);
        }
        None
    }

    fn swait_all(&self, st: &State, on: bool) {
        for (slot, t) in st.threads.iter().enumerate() {
            if let Some((_, Some(c))) = t {
                self.swait(slot, *c, on);
            }
        }
    }

    /// `filter_on` undone (the wait is over, or it was not parked after all).
    fn filter_off(&self, st: &mut State, pa: u32, kw: Option<Arc<Wpu>>) {
        if let Some(w) = kw {
            w.kw_remove(pa, self.tag());
            return;
        }
        st.overflow -= 1;
        if st.overflow == 0 {
            self.swait_all(st, false);
        }
    }

    /// Park `slot`'s wait without a timeout (D-080), under the lock a notify's host
    /// side takes: `waiting` reads its address if the context still waits; the address
    /// goes in the filter (`filter_on`); `park` writes PARK and, if the context is
    /// HALTED after it, reads its address again (the thread may have been woken and
    /// have waited again before the PARK, on an address the filter or SWAIT also
    /// covers: the core parks no other); then the wait is kept. False: not parked (a
    /// notify woke the thread first, or it waits on an address not covered: it stays
    /// in the core).
    pub fn park_wait(&self, slot: usize, waiting: &mut dyn FnMut() -> Option<u32>,
                     park: &mut dyn FnMut() -> Option<u32>) -> bool {
        let mut st = self.lock();
        let Some(pa) = waiting() else { return false };
        let kw = self.filter_on(&mut st, slot, pa);
        let Some(at) = park() else {
            self.filter_off(&mut st, pa, kw);
            return false;
        };
        let (pa, kw) = if at == pa {
            (pa, kw)
        } else {
            let kw2 = self.filter_on(&mut st, slot, at);
            self.filter_off(&mut st, pa, kw);
            (at, kw2)
        };
        let seq = st.seq;
        st.seq += 1;
        st.kept_total += 1;
        st.kept.push(Kept { slot, pa, seq, deadline: None, parked: true, kw, result: None });
        true
    }

    /// Keep `slot`'s wait with a timeout (the core stopped it, still WAITING there).
    /// A notify may have kept it already (`notify`): then only the deadline is new.
    pub fn keep_timed(&self, slot: usize, pa: u32, deadline: Instant) {
        let mut st = self.lock();
        if let Some(k) = st.kept.iter_mut().find(|k| k.slot == slot) {
            k.deadline = Some(deadline);
            return;
        }
        let seq = st.seq;
        st.seq += 1;
        st.kept_total += 1;
        st.kept.push(Kept { slot, pa, seq, deadline: Some(deadline), parked: false, kw: None,
                            result: None });
    }

    /// Park `slot`'s kept wait with a timeout (out of its context): its address in the
    /// filter first, since the core no longer sees it; `park` then writes PARK (true:
    /// HALTED after it). True: parked.
    pub fn park_timed(&self, slot: usize, park: &mut dyn FnMut() -> bool) -> bool {
        let mut st = self.lock();
        let Some(i) = st.kept.iter().position(|k| k.slot == slot && !k.parked) else { return false };
        let pa = st.kept[i].pa;
        let kw = self.filter_on(&mut st, slot, pa);
        if !park() {
            self.filter_off(&mut st, pa, kw);
            return false;
        }
        st.kept[i].parked = true;
        st.kept[i].kw = kw;
        true
    }

    /// Wait until `slot`'s kept wait has a result (its deadline passed: 2), the program
    /// ends (None), or `tick` (every 10 ms) says to stop waiting here (None). The wait
    /// stays kept until `woken`: while its context is still WAITING, a notify must not
    /// keep it again.
    pub fn await_wake(&self, slot: usize, tick: &mut dyn FnMut() -> bool) -> Option<u32> {
        let mut st = self.lock();
        loop {
            if st.end.is_some() {
                return None;
            }
            let now = Instant::now();
            let i = st.kept.iter().position(|k| k.slot == slot)?;
            let k = &mut st.kept[i];
            if let Some(r) = k.result {
                return Some(r);
            }
            if k.deadline.is_some_and(|d| d <= now) {
                k.result = Some(TIMED_OUT);
                st.timeouts += 1;
                return Some(TIMED_OUT);
            }
            let wait = k.deadline.map_or(Duration::from_millis(10), |d| (d - now).min(Duration::from_millis(10)));
            st = self.cv.wait_timeout(st, wait).unwrap().0;
            drop(st);
            if !tick() {
                return None;
            }
            st = self.lock();
        }
    }

    /// `slot`'s kept wait is over: `go` runs (writing its result and WAKE, or nothing)
    /// under the lock a notify takes, so a notify never sees the context WAITING with
    /// its wait no longer kept (`go` reads a register back after its WAKE: the write
    /// has then reached the core, which another CPU's read would not otherwise see).
    pub fn woken(&self, slot: usize, go: &mut dyn FnMut()) {
        let mut st = self.lock();
        go();
        self.unkeep(&mut st, slot);
    }

    /// Take `slot`'s kept wait out (woken, or the program ended).
    fn unkeep(&self, st: &mut State, slot: usize) {
        if let Some(i) = st.kept.iter().position(|k| k.slot == slot) {
            let k = st.kept.swap_remove(i);
            if k.parked {
                self.filter_off(st, k.pa, k.kw);
            }
        }
    }

    /// The host side of a notify (HC_NOTIFY): wake up to `n` kept waits on `pa`, oldest
    /// first; returns how many. A wait with a timeout the core stopped but its thread
    /// has not kept yet (it is on its way) is kept here first: the core saw it wait
    /// before this notify.
    pub fn notify(&self, pa: u32, n: u32) -> u32 {
        let mut st = self.lock();
        let at = self.place();
        for slot in 0..st.threads.len() {
            let Some((_, Some(c))) = st.threads[slot] else { continue };
            let t = &at.cores[self.home(slot)].t;
            let b = REG | CTX_REGS | c << 8;
            if st.kept.iter().any(|k| k.slot == slot) || t.read(b | r::STATE) != crate::regs::S_WAITING
                || t.read(b | r::WAIT_INFO) & 1 == 0 || t.read(b | r::WAIT_PA) != pa {
                continue;
            }
            let seq = st.seq;
            st.seq += 1;
            st.kept_total += 1;
            st.kept.push(Kept { slot, pa, seq, deadline: None, parked: false, kw: None, result: None });
        }
        let mut on: Vec<(u64, usize)> = st.kept.iter().enumerate()
            .filter(|(_, k)| k.pa == pa && k.result.is_none()).map(|(i, k)| (k.seq, i)).collect();
        on.sort();
        let mut woke = 0;
        for &(_, i) in on.iter().take(n as usize) {
            st.kept[i].result = Some(0);
            woke += 1;
        }
        st.host_wakes += woke as u64;
        drop(st);
        if woke > 0 {
            self.cv.notify_all();
        }
        woke
    }

    /// End the program (the first end counts); every thread stops.
    pub fn finish(&self, e: End) {
        let mut st = self.lock();
        if st.end.is_none() {
            st.end = Some(e);
        }
        drop(st);
        self.cv.notify_all();
    }

    pub fn ended(&self) -> bool {
        self.lock().end.is_some()
    }

    /// A new thread's slot and id; None at the thread limit.
    pub fn add_thread(&self) -> Option<(usize, u32)> {
        let mut st = self.lock();
        if st.end.is_some() {
            return None;
        }
        let slot = st.threads.iter().position(|t| t.is_none())?;
        let tid = st.next_tid;
        // thread ids are positive i32 (a negative result means the spawn failed)
        st.next_tid = if tid >= 0x1FFF_FFFF { 1 } else { tid + 1 };
        st.threads[slot] = Some((tid, None));
        // its home: the core with the fewest threads of the program
        let mut n = vec![0; self.place().cores.len()];
        for s in (0..st.threads.len()).filter(|&s| s != slot && st.threads[s].is_some()) {
            n[self.home(s)] += 1;
        }
        let home = (0..n.len()).min_by_key(|&k| n[k]).unwrap_or(0);
        self.homes.0[slot].store(home as u8, Ordering::Release);
        st.spawned += 1;
        Some((slot, tid))
    }

    /// Thread `slot` ended; its slot is free again.
    pub fn remove_thread(&self, slot: usize) {
        self.hold(slot, None);
        let mut st = self.lock();
        self.unkeep(&mut st, slot);
        st.threads[slot] = None;
        drop(st);
        self.cv.notify_all();
    }

    /// memory.grow by thread `slot` on context `ctx` (under `world` written; the new pages
    /// zeroed): one GROW gives `mem` to every context whose memory starts where this
    /// one's does (VERSION 10), the running ones too; a context of another program has
    /// another base, so it never gets this size. Threads out of a context get it from
    /// `mem` when they start again. On two cores another one's contexts get it from a GROW through
    /// one of the program's there: one whose MEM_BASE is the program's by now (it may
    /// just be loaded, with the last holder's base still in it). `base`: the memory's.
    pub fn grow(&self, slot: usize, ctx: u32, base: u32, mem: u32) {
        let mut st = self.lock();
        if crate::wpu::trace() {
            eprintln!("[grow c{ctx}] mem {mem:#x}");
        }
        let (at, own) = (self.place(), self.home(slot));
        at.cores[own].t.write(REG | CTX_REGS | ctx << 8 | r::GROW, mem);
        for (k, w) in at.cores.iter().enumerate().filter(|x| x.0 != own) {
            let there = st.threads.iter().enumerate().filter(|x| self.home(x.0) == k).filter_map(|x| x.1.and_then(|t| t.1))
                .map(|c| REG | CTX_REGS | c << 8).find(|b| w.t.read(b | r::MEM_BASE) == base);
            if let Some(b) = there {
                w.t.write(b | r::GROW, mem);
                w.t.read(b | r::MEM);           // it has arrived: this thread may tell the others now
            }
        }
        self.set_mem(mem);
        st.grows += 1;
    }

    /// Live threads, the main one included.
    pub fn live(&self) -> usize {
        self.lock().threads.iter().flatten().count()
    }

    /// Wait until the main thread is the only one left (the program ended); `slow`
    /// runs every 5 s meanwhile.
    pub fn wait_alone(&self, slow: &mut dyn FnMut()) {
        let mut st = self.lock();
        while st.threads.iter().flatten().count() > 1 {
            let (s, t) = self.cv.wait_timeout(st, Duration::from_secs(5)).unwrap();
            st = s;
            if t.timed_out() {
                drop(st);
                slow();
                st = self.lock();
            }
        }
    }

    /// A thread's counts, added as it ends.
    pub fn account(&self, p: &crate::wpu::Program) {
        let mut st = self.lock();
        st.retired += p.retired();
        st.host_calls += p.host_calls;
        st.host_ns += p.host_ns;
        st.swaps += p.swaps;
        st.port_fallbacks += p.port_fallbacks;
    }

    pub fn mem(&self) -> u32 {
        self.mem.load(Ordering::Acquire)
    }
    pub fn set_mem(&self, v: u32) {
        self.mem.store(v, Ordering::Release);
    }
}

impl Drop for Group {
    /// The program is over: the waits still kept (a thread that never came back from
    /// one: the main thread, when another ends the program or the client is killed)
    /// give their addresses back to the notify filter, which other programs share.
    /// SWAIT bits went with the contexts (`hold`).
    fn drop(&mut self) {
        let kept = std::mem::take(&mut self.st.get_mut().unwrap().kept);
        for k in kept.iter().filter(|k| k.parked) {
            if let Some(w) = &k.kw {
                w.kw_remove(k.pa, self.tag());
            }
        }
    }
}
