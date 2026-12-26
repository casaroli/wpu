//! Which programs' threads hold the WPU's hardware contexts (D-072, D-077, D-087).
//!
//! A context is free, reserved for a program, or held by one of its threads. Programs
//! wait for contexts in order; a new one also needs room among the live programs
//! (`max_alive`: each holds memory), and one already live is never stuck behind new
//! ones. A program asks for a context for each of its threads that wants one, and for
//! each of its active threads (not idle: running, or waiting microseconds at a time)
//! that holds none: a ring of threads that pass a token is given a context for each
//! of them, though only one wants a context at a time. A thread takes one of its
//! program's reserved contexts; one not taken within a tick goes back.
//!
//! Turns (D-087): while programs wait and no context is free, a program whose turn
//! is over (it has held contexts for SLICE since it held none) gives all of them back
//! at once: its threads are poked, and each parks as soon as it sees it. It then
//! queues again as a whole, for as many contexts as it has active threads, behind the
//! programs that waited. The programs whose turns end are the oldest first, and only
//! as many as the waiting programs need.
//!
//! Slots (D-089, D-091): the live programs take turns in a fixed rotation. Each turn
//! lasts SLICE and comes round whether its program wants the core or not, so no
//! program's turns tell when another one runs, waits or blocks; a turn ends at its
//! boundary though no thread waits for a context (`clock`). A program's client serves
//! its host calls only in the program's turns (`set_gate`): a call that blocks its
//! thread across a boundary goes on in the program's next turn, not in another's.
//!
//! Handoff (D-087): a thread that wants a context while its program holds others asks
//! its program's threads (they are poked): one that is WAITING in its context parks
//! (`claim`), and the context stays in the program for the thread that asked, without
//! waiting for a tick and without going through the queue. Any context a program's
//! thread gives back while another of its threads wants one stays in the program.

use std::collections::{HashMap, VecDeque};
use std::os::fd::RawFd;
use std::sync::atomic::AtomicUsize;
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

/// Programs that may wait for their first context at once.
const MAX_QUEUE: usize = 64;
/// How often a thread waiting for a context checks the turns and reservations.
const POLL: Duration = Duration::from_millis(10);
/// How often it checks that its client is still there.
const GONE_POLL: Duration = Duration::from_millis(100);
/// With isolation, how long after a turn's end the next program's turn starts:
/// longer than parking a program's contexts takes (25 to 330 us each), so the next
/// program cannot tell from its start how long that took.
const PAD: Duration = Duration::from_millis(5);
/// With isolation, how late after a turn's boundary a thread that waits for the core
/// may see it and still end the turn there (it wakes at the boundary, `next_deadline`)
const GRACE: Duration = Duration::from_millis(2);

/// Time isolation between programs (D-089; `wpu-mgr daemon --isolate`, slots by default).
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Isolation {
    /// programs share the core; turns end only while programs wait (D-087)
    Off,
    /// the core runs one program at a time: both caches are emptied when another
    /// program gets it, and its turn starts PAD after the last one's ended; a
    /// program whose threads all give their contexts back gives its turn up
    Turns,
    /// the live programs take turns in a fixed rotation: a turn lasts SLICE whether
    /// the program's threads run or not, and comes whether it wants the core or not;
    /// its client serves its host calls only in its turns (D-091)
    Slots,
    /// the core's slots (VERSION 11, `--isolate slots`): each live program is a domain
    /// of its own, and the core runs the domains in a fixed rotation (the schedule
    /// table), a slot each, switching and emptying the caches on exact cycles in a
    /// fixed pad. Programs keep their contexts across slots (each up to a share set
    /// by how many programs are live); their clients serve host calls in their slots
    /// only, as in `Slots` (D-091)
    Hw,
}

impl Isolation {
    /// A program's client is held outside its turns or slots (D-091).
    pub fn gated(self) -> bool {
        matches!(self, Isolation::Slots | Isolation::Hw)
    }
}

/// The core's slots (VERSION 11), for `Isolation::Hw`.
pub trait HwSlots: Send + Sync {
    /// The live programs in the order of their slots, from the next slot on: the domain of
    /// each and whose it is (`register`).
    fn sched(&self, progs: &[(u8, u64)]);
    /// Start the schedule's first slot now instead of on the grid: a program is live on a core
    /// where none was, so it need not wait for the end of nobody's slot, and nobody else can learn
    /// from when its slots begin. False: this core's grid stays (it goes by other cores').
    fn restart(&self) -> bool {
        false
    }
    /// The domain of the slot now, whether it runs (its run window, the switch done),
    /// CYCLES at the slot's start, and CYCLES now.
    fn now(&self) -> (u8, bool, u64, u64);
    /// The domain of the next slot that is somebody's; None: the rotation says it.
    fn next(&self) -> Option<u8> {
        None
    }
}

/// The core's clock (cycles a second).
const HZ: u64 = 100_000_000;
/// How long before its slot's run window ends a program's client is held: longer than
/// a client takes to stop after its gate shuts (0.45 ms at most, D-091); a quarter of
/// the window at most (short slots, in simulation).
const GATE_EARLY: u64 = HZ / 1000;

#[derive(Clone, Copy, PartialEq, Debug)]
enum Ctx {
    Free,
    /// given to program `prog` at `at`, for one of its threads to take
    Reserved { prog: u64, at: Instant },
    Held { prog: u64 },
}

#[derive(Default, Debug)]
struct Prog {
    /// not live yet: it counts against `max_alive` from its first context on
    new: bool,
    /// whose it is
    user: u64,
    /// contexts its threads hold, and those reserved for it
    held: usize,
    reserved: usize,
    /// its threads waiting in `take`
    want: usize,
    /// its threads that are not idle (`active`)
    active: usize,
    /// handoffs asked of its threads and not claimed yet; claimed and not given yet
    handoff: usize,
    claimed: usize,
    /// when it got a context while it held none
    turn: Option<Instant>,
    /// its turn is over: its threads give every context back
    releasing: bool,
    /// turns it was asked to end
    turns: u64,
    /// isolation: its memory changed in DDR while it was off the core; the caches are
    /// emptied before its next turn
    stale: bool,
    /// Hw: its domain (1 to 15) once live, and its slots that have ended (gates shut)
    dom: u8,
    ended: u64,
    /// it goes to another core (`leave_for`): it gets no context here any more
    leaving: bool,
}

/// A program's gate, as its scheduler moves it (`Sched::set_gate`).
pub type Gate = Box<dyn Fn(bool) + Send>;

/// A program on its way from some cores' schedulers to others' (R4 steps C and E): what the next
/// ones need to know of it.
pub struct Moving {
    new: bool,
    user: u64,
    turns: u64,
    ended: u64,
}

impl Moving {
    /// One program out of several schedulers.
    pub fn merged(of: &[Moving]) -> Moving {
        Moving { new: of.iter().all(|m| m.new), user: of[0].user, turns: of.iter().map(|m| m.turns).sum(),
                 ended: of.iter().map(|m| m.ended).max().unwrap_or(0) }
    }
}

/// `take`: the program is on another core by now, or on its way there.
pub const MOVED: &str = "moved to another core";

struct St {
    ctx: Vec<Ctx>,
    progs: HashMap<u64, Prog>,
    /// programs waiting for contexts, the oldest first
    queue: VecDeque<u64>,
    next: u64,
    /// programs that hold memory (they got a context once)
    alive: usize,
    /// isolation: the program whose turn it is, the one whose turn it was last, when
    /// the next turn may start, and when this one ends
    owner: Option<u64>,
    last: Option<u64>,
    start_at: Option<Instant>,
    turn_end: Option<Instant>,
    /// Slots: the live programs in the order of their turns (the next one first)
    ring: VecDeque<u64>,
    /// Slots: each program's gate (`set_gate`)
    gates: HashMap<u64, Gate>,
    /// Hw: the program whose gate is open
    open: Option<u64>,
    /// Hw: the program whose slot is next or now (from the last one's gate shutting
    /// to its own): it may take every context (D-093)
    next_turn: Option<u64>,
    /// Hw: how often the slots were started anew (`HwSlots::restart`)
    grid: u64,
}

pub struct Sched {
    st: Mutex<St>,
    cv: Condvar,
    /// Hw: the slots were started anew: `clock_hw` looks at once
    clock: Condvar,
    max_alive: usize,
    /// programs holding a memory buffer of their own (D-070): one that finds none
    /// waits while any does
    /// (one count for all cores, as their programs' buffers come from one place)
    pub with_mem: Arc<AtomicUsize>,
    /// wake the thread that drives a context (`Wpu::poke`)
    poke: Box<dyn Fn(u32) + Send + Sync>,
    /// from one program's id to the next one's
    step: u64,
    slice: Duration,
    tick: Duration,
    iso: Isolation,
    /// PAD (shorter in tests)
    pad: Duration,
    /// with isolation, a program's turn starts: empty the core's caches and show its
    /// addresses in the notify filter (`Wpu::flush_caches`, `Wpu::kw_show`)
    flush: Box<dyn Fn(u64) + Send + Sync>,
    /// Hw: the core's slots, their length and pad (cycles)
    hw: Option<(Arc<dyn HwSlots>, u64, u64)>,
}

/// Contexts `p` should be given now: one for each thread that waits for one, and,
/// while any does, one for each active thread without one (at most `nctx` in all).
fn need(p: &Prog, nctx: usize) -> usize {
    if p.want == 0 || p.releasing || p.leaving {
        return 0;
    }
    p.want.max(p.active.min(nctx).saturating_sub(p.held)).saturating_sub(p.reserved)
}

/// Contexts `p` lacks for a turn of its own: one for each active thread without one,
/// whether or not a thread waits for one now. In a ring one thread runs and the others
/// have just parked their waits: at a given instant none may be asking, though every
/// hop needs another context (D-093, "Later").
fn lack(p: &Prog, nctx: usize) -> usize {
    if p.releasing || p.leaving {
        return 0;
    }
    need(p, nctx).max(p.active.min(nctx).saturating_sub(p.held + p.reserved))
}

/// WPU_TRACE, or WPU_SCHED_TRACE for the scheduler alone.
fn trace() -> bool {
    static T: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    crate::wpu::trace() || *T.get_or_init(|| std::env::var_os("WPU_SCHED_TRACE").is_some())
}

impl Sched {
    pub fn new(nctx: u32, max_alive: usize, poke: Box<dyn Fn(u32) + Send + Sync>, iso: Isolation,
               flush: Box<dyn Fn(u64) + Send + Sync>) -> Sched {
        Sched::with_times(nctx, max_alive, poke, crate::wpu::SLICE, crate::wpu::TICK, iso, flush)
    }

    fn with_times(nctx: u32, max_alive: usize, poke: Box<dyn Fn(u32) + Send + Sync>, slice: Duration,
                  tick: Duration, iso: Isolation, flush: Box<dyn Fn(u64) + Send + Sync>) -> Sched {
        Sched {
            st: Mutex::new(St { ctx: vec![Ctx::Free; nctx as usize], progs: HashMap::new(), queue: VecDeque::new(),
                                next: 1, alive: 0, owner: None, last: None, start_at: None, turn_end: None,
                                ring: VecDeque::new(), gates: HashMap::new(), open: None,
                                next_turn: None, grid: 0 }),
            cv: Condvar::new(), clock: Condvar::new(), max_alive, with_mem: Default::default(), poke, step: 1, slice, tick, iso, flush,
            pad: PAD, hw: None,
        }
    }

    /// One of several cores: `core` of `step`, for program ids that differ from the other
    /// cores', and `with_mem` in common.
    pub fn of_core(mut self, core: u64, step: u64, with_mem: Arc<AtomicUsize>) -> Sched {
        self.st.get_mut().unwrap().next = 1 + core;
        self.step = step;
        self.with_mem = with_mem;
        self
    }

    /// Programs here, those that wait for their first context too.
    pub fn count(&self) -> usize {
        self.lock().progs.len()
    }

    /// Of these, `user`'s.
    pub fn count_of(&self, user: u64) -> usize {
        self.lock().progs.values().filter(|p| p.user == user).count()
    }

    /// Whose programs are here, each user once.
    pub fn users(&self) -> Vec<u64> {
        let mut v: Vec<u64> = self.lock().progs.values().map(|p| p.user).collect();
        v.sort_unstable();
        v.dedup();
        v
    }

    /// Hw: the core's slots, `len` cycles each, the last `pad` of each the switch
    /// (the caller has turned them on).
    pub fn with_hw(mut self, hw: Arc<dyn HwSlots>, len: u64, pad: u64) -> Sched {
        self.hw = Some((hw, len, pad));
        self
    }

    /// Hw: program `id`'s domain, once it is live.
    pub fn dom(&self, id: u64) -> Option<u8> {
        if self.iso != Isolation::Hw {
            return None;
        }
        self.lock().progs.get(&id).map(|p| p.dom).filter(|&d| d != 0)
    }

    /// Hw: contexts program `id` may hold: an equal share of them for each live
    /// program, the first in the rotation taking the rest (it depends on how many are
    /// live and its place among them, nothing else); all of them for the program whose
    /// slot is next or now (D-093: it takes them from the others at the gate, `turn_over`).
    fn quota(&self, g: &St, id: u64) -> usize {
        let (nctx, n) = (g.ctx.len(), g.ring.len().max(1));
        if g.next_turn == Some(id) {
            return nctx;
        }
        let i = g.ring.iter().position(|&q| q == id).unwrap_or(n);
        nctx / n + usize::from(i < nctx % n)
    }

    /// Hw: the rotation into the schedule table (from the next slot on).
    fn hw_sched(&self, g: &St) {
        if let Some((hw, ..)) = &self.hw {
            let progs: Vec<_> = g.ring.iter().filter_map(|q| g.progs.get(q)).map(|p| (p.dom, p.user)).collect();
            hw.sched(&progs);
        }
    }

    /// Hw: open the gate of the program whose slot it is until GATE_EARLY before its
    /// run window ends; shut the others'. Runs for good, on a thread of its own: it
    /// wakes at those edges, read from the core (its slots keep to their own cycles).
    pub fn clock_hw(&self) {
        let Some((hw, len, pad)) = self.hw.clone() else { return };
        // the core's cycles a second, as measured between looks: HZ on the board, far
        // fewer in simulation, where sleeping by HZ would make this thread read the
        // core's registers without pause and starve everyone else's host accesses
        let mut rate = HZ as f64;
        let mut last: Option<(Instant, u64)> = None;
        loop {
            let grid = self.lock().grid;
            let (d, go, at, now) = hw.now();
            let t = Instant::now();
            if let Some((t0, c0)) = last
                && t - t0 >= Duration::from_millis(1) && now > c0 {
                rate = (now - c0) as f64 / (t - t0).as_secs_f64();
            }
            if last.is_none_or(|(t0, _)| t - t0 >= Duration::from_millis(1)) {
                last = Some((t, now));
            }
            let ns = |c: u64| Duration::from_secs_f64((c as f64 / rate).min(1.0));
            let shut = (at + len).saturating_sub(pad + GATE_EARLY.min((len - pad) / 4));
            let mut g = self.lock();
            if g.grid != grid {
                continue; // what it read is of a slot that is no more
            }
            let who = if go && now < shut {
                g.ring.iter().copied().find(|q| g.progs.get(q).is_some_and(|p| p.dom == d))
            } else {
                None
            };
            if who != g.open {
                let shut = g.open;
                if let Some(o) = shut {
                    self.gate(&g, o, false);
                    if let Some(p) = g.progs.get_mut(&o) {
                        p.ended += 1;
                    }
                }
                if let Some(w) = who {
                    self.gate(&g, w, true);
                    if g.next_turn != Some(w) {
                        g.next_turn = Some(w); // the first slot, or one after a program left
                    }
                }
                g.open = who;
                if let Some(o) = shut
                    && who.is_none() {
                    self.turn_over(&mut g, o);
                }
            }
            // the next edge: the gate shuts, or the next slot's window opens (the
            // switch takes a few microseconds of the pad: look again a little later)
            let next = if who.is_some() || go && now < shut { shut } else { at + len + pad.min(HZ / 10_000) };
            let wait = if next > now { ns(next - now).max(Duration::from_micros(20)) } else { Duration::from_micros(20) };
            // (or the slots start anew)
            drop(self.clock.wait_timeout_while(g, wait, |g| g.grid == grid).unwrap());
        }
    }

    fn lock(&self) -> MutexGuard<'_, St> {
        self.st.lock().unwrap()
    }

    /// Hw (D-093): program `a`'s gate shut, its slot's run window ends in GATE_EARLY.
    /// The next program in the rotation may take every context from now on; if it
    /// lacks more than are free or on their way back, programs give theirs back, `a`
    /// first (its slot comes round last), then the ones before it, until it has
    /// enough; they stay free for it until its own gate shuts (`dispatch_hw`). Their threads park now, in `a`'s window and the pad, never in the next
    /// program's; the next program's threads take the contexts (loading in the pad or
    /// its own window).
    fn turn_over(&self, g: &mut St, a: u64) {
        let n = g.ring.len();
        let Some(i) = g.ring.iter().position(|&q| q == a) else { return };
        let next = self.hw.as_ref().and_then(|(hw, ..)| hw.next());
        let b = next.and_then(|d| g.ring.iter().copied().find(|q| g.progs.get(q).is_some_and(|p| p.dom == d)))
            .unwrap_or(g.ring[(i + 1) % n]);
        g.next_turn = Some(b);
        if trace() {
            let st: Vec<String> = g.ring.iter().filter_map(|q| g.progs.get(q).map(|p| format!(
                "p{q}: {} held {} reserved {} want {} active {} asked {} claimed{}", p.held, p.reserved, p.want,
                p.active, p.handoff, p.claimed, if p.releasing { " releasing" } else { "" }))).collect();
            eprintln!("[sched] p{a}'s gate shut, p{b} next; {} free; {}",
                      g.ctx.iter().filter(|x| **x == Ctx::Free).count(), st.join("; "));
        }
        if b == a {
            return;
        }
        let nctx = g.ctx.len();
        let want = g.progs.get(&b).map_or(0, |p| lack(p, nctx));
        let mut have = g.ctx.iter().filter(|x| **x == Ctx::Free).count()
            + g.progs.values().filter(|p| p.releasing).map(|p| p.held).sum::<usize>();
        for k in 0..n {
            if have >= want {
                break;
            }
            let q = g.ring[(i + n - k) % n];
            if q == b {
                continue;
            }
            let Some(p) = g.progs.get(&q) else { continue };
            if p.releasing || p.held + p.reserved == 0 {
                continue;
            }
            have += p.held + p.reserved;
            if trace() {
                eprintln!("[sched] p{q}: gives its contexts to p{b} (it lacks {want})");
            }
            self.release(g, q);
        }
        self.maintain(g);
        self.cv.notify_all();
    }

    pub fn isolation(&self) -> Isolation {
        self.iso
    }

    /// Isolation: another program than `id` has the core.
    pub fn elsewhere(&self, id: u64) -> bool {
        if let (Isolation::Hw, Some((hw, ..))) = (self.iso, &self.hw) {
            let Some(mine) = self.dom(id) else { return true };
            let (d, go, ..) = hw.now();
            return !(go && d == mine);
        }
        self.lock().owner.is_some_and(|o| o != id)
    }

    /// Isolation: `id`'s memory changed in DDR behind the caches. Unless it has the
    /// core, they are emptied before its next turn (true); if it has, the caller
    /// invalidates them (false).
    pub fn defer_flush(&self, id: u64) -> bool {
        if self.iso == Isolation::Hw {
            return false; // `Mem::end` invalidates in its slot only (Turn::dom)
        }
        let mut g = self.lock();
        if g.owner == Some(id) {
            return false;
        }
        if let Some(p) = g.progs.get_mut(&id) {
            p.stale = true;
        }
        true
    }

    /// Slots: `gate` lets program `id`'s client serve its host calls (true) or holds
    /// it (false). It is open in the program's turns only (set now as it should be),
    /// and is dropped when the program leaves. Other modes keep none: the client is
    /// never held.
    pub fn set_gate(&self, id: u64, gate: Gate) {
        if !self.iso.gated() {
            return;
        }
        let mut g = self.lock();
        if g.progs.contains_key(&id) {
            gate(if self.iso == Isolation::Hw { g.open == Some(id) } else { g.owner == Some(id) });
            g.gates.insert(id, gate);
        }
    }

    fn gate(&self, g: &St, id: u64, open: bool) {
        if let Some(f) = g.gates.get(&id) {
            crate::mark::mark(crate::mark::M::Gate, id, open as u64);
            f(open);
        }
    }

    /// Slots: end each turn at its boundary and start the next on time whether or not
    /// any thread waits for a context; without it a turn would run on while nobody
    /// looked (its program's threads run; the next program's are in host calls).
    /// Runs for good, on a thread of its own.
    pub fn clock(&self) {
        let mut g = self.lock();
        loop {
            let before = (g.owner, g.start_at, g.turn_end);
            self.maintain(&mut g);
            if (g.owner, g.start_at, g.turn_end) != before {
                self.cv.notify_all();
            }
            let now = Instant::now();
            let wait = match self.next_deadline(&g) {
                Some(t) if t > now => t - now,
                Some(_) => POLL,
                None => Duration::from_secs(1),
            };
            g = self.cv.wait_timeout(g, wait).unwrap().0;
        }
    }

    /// A new program of `user` (not live until it gets a context); its threads count
    /// themselves active (`active`).
    pub fn register(&self, user: u64) -> u64 {
        let mut g = self.lock();
        let id = g.next;
        g.next += self.step;
        g.progs.insert(id, Prog { new: true, user, ..Prog::default() });
        id
    }

    /// A thread of program `id` became active (`up`: it wants a context, or it
    /// started), or idle (it parked to wait for long, or ended).
    pub fn active(&self, id: u64, up: bool) {
        let mut g = self.lock();
        if let Some(p) = g.progs.get_mut(&id) {
            if up {
                p.active += 1;
            } else {
                p.active = p.active.saturating_sub(1);
            }
        }
    }

    /// Wait for a context for a thread of program `id`; None if its client left
    /// meanwhile (`sock`), or `stop` says to give up (the program ended).
    pub fn take(&self, id: u64, sock: Option<RawFd>, stop: &dyn Fn() -> bool) -> Result<Option<u32>, String> {
        let mut g = self.lock();
        // (it was registered, or its caller would not ask)
        if g.progs.get(&id).is_none_or(|p| p.leaving) {
            return Err(MOVED.into());
        }
        let new = g.progs.get(&id).is_some_and(|p| p.new);
        if new && g.queue.iter().filter(|q| g.progs.get(q).is_some_and(|p| p.new)).count() >= MAX_QUEUE {
            return Err(format!("{MAX_QUEUE} programs are already waiting for a context"));
        }
        g.progs.get_mut(&id).unwrap().want += 1;
        let (mut checked, mut again) = (Instant::now(), false);
        let r = loop {
            if g.progs.get(&id).is_none_or(|p| p.leaving) {
                break Err(MOVED.to_string());
            }
            if let Some(c) = self.pick(&mut g, id) {
                crate::mark::mark(crate::mark::M::Taken, id, c as u64);
                break Ok(Some(c));
            }
            if !g.queue.contains(&id) {
                g.queue.push_back(id);
            }
            self.maintain(&mut g);
            if let Some(c) = self.pick(&mut g, id) {
                crate::mark::mark(crate::mark::M::Taken, id, c as u64);
                break Ok(Some(c));
            }
            self.ask_handoff(&mut g, id, again);
            let now = Instant::now();
            let wait = match self.next_deadline(&g) {
                Some(t) if t > now => (t - now).min(POLL),
                _ => POLL,
            };
            let w = self.cv.wait_timeout(g, wait).unwrap();
            g = w.0;
            crate::mark::mark(crate::mark::M::Wake, id, w.1.timed_out() as u64);
            // a handoff nobody claimed within POLL (no thread of it was WAITING
            // then): asked again, since a thread that starts to wait is not woken
            again = w.1.timed_out();
            if checked.elapsed() >= GONE_POLL {
                drop(g);
                let gone = sock.is_some_and(crate::daemon::peer_gone) || stop();
                g = self.lock();
                if gone {
                    break Ok(None);
                }
                checked = Instant::now();
            }
        };
        if let Some(p) = g.progs.get_mut(&id) {
            p.want -= 1;
            p.handoff = p.handoff.min(p.want.saturating_sub(p.reserved + p.claimed));
        }
        self.maintain(&mut g);
        drop(g);
        self.cv.notify_all();
        r
    }

    /// `take`, if a context is free for `id` now (a composition: the program holds
    /// others, which it gives back rather than wait).
    pub fn take_now(&self, id: u64) -> Option<u32> {
        let mut g = self.lock();
        g.progs.get_mut(&id)?.want += 1;
        let mut c = self.pick(&mut g, id);
        if c.is_none() {
            let queued = g.queue.contains(&id);
            if !queued {
                g.queue.push_back(id);
            }
            self.maintain(&mut g);
            c = self.pick(&mut g, id);
            if !queued {
                g.queue.retain(|&q| q != id);
            }
        }
        if let Some(p) = g.progs.get_mut(&id) {
            p.want -= 1;
        }
        self.maintain(&mut g);
        drop(g);
        self.cv.notify_all();
        c
    }

    /// A context reserved for `id`, now held.
    fn pick(&self, g: &mut St, id: u64) -> Option<u32> {
        let p = g.progs.get_mut(&id)?;
        if p.releasing || p.leaving || p.reserved == 0 {
            return None;
        }
        let c = g.ctx.iter().position(|x| matches!(*x, Ctx::Reserved { prog, .. } if prog == id))?;
        g.ctx[c] = Ctx::Held { prog: id };
        p.reserved -= 1;
        p.held += 1;
        Some(c as u32)
    }

    /// A thread of `id` waits and none of the program's contexts is reserved for it:
    /// ask the program's threads to hand one over (each poked; a WAITING one claims).
    /// `again`: poke them again though nothing new is asked.
    fn ask_handoff(&self, g: &mut St, id: u64, again: bool) {
        let Some(p) = g.progs.get_mut(&id) else { return };
        if p.releasing || p.held == 0 {
            return;
        }
        let short = p.want.saturating_sub(p.reserved + p.claimed);
        if short > p.handoff || again && p.handoff > 0 {
            p.handoff = p.handoff.max(short);
            self.poke_all(g, id);
        }
    }

    fn poke_all(&self, g: &St, id: u64) {
        for (c, x) in g.ctx.iter().enumerate() {
            if *x == (Ctx::Held { prog: id }) {
                (self.poke)(c as u32);
            }
        }
    }

    /// A thread of `id` that waits in its context claims a handoff: it parks and its
    /// context stays in the program (`give_back`). False: none asked.
    pub fn claim(&self, id: u64) -> bool {
        let mut g = self.lock();
        let Some(p) = g.progs.get_mut(&id) else { return false };
        if p.handoff == 0 || p.releasing {
            return false;
        }
        p.handoff -= 1;
        p.claimed += 1;
        true
    }

    /// A claim that did not park (a notify woke the thread first): asked again.
    pub fn unclaim(&self, id: u64) {
        let mut g = self.lock();
        let Some(p) = g.progs.get_mut(&id) else { return };
        p.claimed = p.claimed.saturating_sub(1);
        if p.releasing {
            return;
        }
        let short = p.want.saturating_sub(p.reserved + p.claimed);
        if short > p.handoff {
            p.handoff = short;
            self.poke_all(&g, id);
        }
    }

    /// A thread of `id` gave context `ctx` back (it parked, or ended): it stays in
    /// the program if another of its threads waits for one, unless its turn is over.
    pub fn give_back(&self, id: u64, ctx: u32) {
        let mut guard = self.lock();
        let g = &mut *guard;
        g.ctx[ctx as usize] = Ctx::Free;
        if let Some(p) = g.progs.get_mut(&id) {
            p.held = p.held.saturating_sub(1);
            p.claimed = p.claimed.saturating_sub(1);
            if p.releasing {
                if p.held == 0 {
                    self.released(g, id);
                }
            } else if p.want > p.reserved {
                g.ctx[ctx as usize] = Ctx::Reserved { prog: id, at: Instant::now() };
                p.reserved += 1;
            } else if p.held + p.reserved == 0 {
                p.turn = None;
            }
        }
        self.maintain(g);
        drop(guard);
        self.cv.notify_all();
    }

    /// `id`'s turn is over (`turns`): reservations go back, its threads are poked to
    /// give their contexts back, and it leaves the queue until they all have.
    fn release(&self, g: &mut St, id: u64) {
        let now = Instant::now();
        let Some(p) = g.progs.get_mut(&id) else { return };
        if trace() {
            eprintln!("[sched] p{id}: turn over after {} ms: {} held, {} reserved, {} want, {} active",
                      p.turn.map_or(0, |t| (now - t).as_millis()), p.held, p.reserved, p.want, p.active);
        }
        p.releasing = true;
        p.turns += 1;
        p.handoff = 0;
        p.reserved = 0;
        for x in g.ctx.iter_mut() {
            if matches!(*x, Ctx::Reserved { prog, .. } if prog == id) {
                *x = Ctx::Free;
            }
        }
        g.queue.retain(|&q| q != id);
        if g.progs[&id].held == 0 {
            self.released(g, id);
        } else {
            self.poke_all(g, id);
        }
    }

    /// `id` gave every context back: it queues again behind the others, if a thread
    /// of it waits for one.
    fn released(&self, g: &mut St, id: u64) {
        let Some(p) = g.progs.get_mut(&id) else { return };
        p.releasing = false;
        p.turn = None;
        p.claimed = 0;
        let want = p.want;
        if trace() {
            eprintln!("[sched] p{id}: out: {want} want, {} active", p.active);
        }
        if want > 0 && !g.queue.contains(&id) {
            g.queue.push_back(id);
        }
        // with isolation the core is free once the turn's contexts are all back; the
        // next turn starts PAD after the turn's end, however long they took
        if g.owner == Some(id) {
            let end = g.turn_end.unwrap_or_else(Instant::now);
            self.give_up(g, end);
        }
    }

    /// With isolation, when the scheduler next has something to do on its own: the
    /// next turn's start, or the end of this one. A thread that waits for a context
    /// wakes then, not up to POLL later, so the next turn starts when it should
    /// (its start does not depend on when the last program's threads woke it).
    fn next_deadline(&self, g: &St) -> Option<Instant> {
        if matches!(self.iso, Isolation::Off | Isolation::Hw) {
            return None;
        }
        match g.owner {
            // its threads' give_back wakes the waiters
            Some(o) if g.progs.get(&o).is_some_and(|p| p.releasing) => None,
            Some(_) => g.turn_end,
            None if g.ring.is_empty() && g.queue.is_empty() => None,
            None => g.start_at,
        }
    }

    /// The program whose turn it is gives the core up (isolation): the next turn may
    /// start PAD after `at`.
    fn give_up(&self, g: &mut St, at: Instant) {
        crate::mark::mark(crate::mark::M::GiveUp, g.owner.unwrap_or(0), 0);
        if trace() {
            let (now, pad) = (Instant::now(), self.pad);
            let late = now.saturating_duration_since(at + pad);
            eprintln!("[sched] p{}: core given up {} us after the boundary{}", g.owner.unwrap_or(0),
                      now.saturating_duration_since(at).as_micros(),
                      if late.is_zero() { String::new() } else { format!(", {} us after the pad", late.as_micros()) });
        }
        g.owner = None;
        g.start_at = Some(at + self.pad);
    }

    /// Reservations not taken for a tick go back; free contexts go to the programs
    /// that wait, in order; turns end where programs wait and none is free.
    fn maintain(&self, g: &mut St) {
        let now = Instant::now();
        for c in 0..g.ctx.len() {
            if let Ctx::Reserved { prog, at } = g.ctx[c]
                && now - at >= self.tick {
                g.ctx[c] = Ctx::Free;
                if let Some(p) = g.progs.get_mut(&prog) {
                    p.reserved -= 1;
                    if p.held + p.reserved == 0 {
                        p.turn = None;
                    }
                }
            }
        }
        self.dispatch(g);
        if self.turns(g) {
            self.dispatch(g);
        }
    }

    /// Can `p` get a context now (a new program needs room among the live ones)?
    fn can_go(&self, g: &St, p: &Prog) -> bool {
        !p.new || g.alive < self.max_alive
    }

    /// Free contexts to the programs that wait, the first first, each as many as it
    /// needs; a program that needs none leaves the queue.
    fn dispatch(&self, g: &mut St) {
        if self.iso == Isolation::Hw {
            return self.dispatch_hw(g);
        }
        if self.iso != Isolation::Off {
            return self.dispatch_isolated(g);
        }
        let nctx = g.ctx.len();
        let now = Instant::now();
        while let Some(c) = g.ctx.iter().position(|x| *x == Ctx::Free) {
            let Some(id) = g.queue.iter().copied()
                .find(|q| g.progs.get(q).is_some_and(|p| need(p, nctx) > 0 && self.can_go(g, p))) else { break };
            let p = g.progs.get_mut(&id).unwrap();
            let was_new = p.new;
            p.new = false;
            if p.held + p.reserved == 0 {
                p.turn = Some(now);
            }
            p.reserved += 1;
            g.ctx[c] = Ctx::Reserved { prog: id, at: now };
            if was_new {
                g.alive += 1;
            }
        }
        let progs = &g.progs;
        g.queue.retain(|q| progs.get(q).is_some_and(|p| need(p, nctx) > 0));
    }

    /// `dispatch` with isolation: free contexts go only to the program whose turn it
    /// is. With none, the first program that waits gets the turn once `start_at` is
    /// past, the caches emptied first if another program had the last turn.
    fn dispatch_isolated(&self, g: &mut St) {
        let nctx = g.ctx.len();
        let now = Instant::now();
        if g.owner.is_none() && g.start_at.is_none_or(|t| now >= t) {
            let first = if self.iso == Isolation::Slots {
                self.next_in_ring(g)
            } else {
                g.queue.iter().copied()
                    .find(|q| g.progs.get(q).is_some_and(|p| need(p, nctx) > 0 && self.can_go(g, p)))
            };
            if let Some(q) = first {
                let stale = g.progs.get_mut(&q).is_some_and(|p| std::mem::take(&mut p.stale));
                if g.last != Some(q) || stale {
                    crate::mark::mark(crate::mark::M::Flush, q, 0);
                    (self.flush)(q);
                }
                crate::mark::mark(crate::mark::M::Owner, q, 0);
                g.owner = Some(q);
                g.last = Some(q);
                // Slots: the turn ends SLICE after its due start (the turns keep to a
                // grid however late this thread woke), unless the core sat free longer
                let start = match g.start_at {
                    Some(t) if self.iso == Isolation::Slots && now - t < GRACE => t,
                    _ => now,
                };
                g.turn_end = Some(start + self.slice);
                let p = g.progs.get_mut(&q).unwrap();
                p.turn = Some(now);
                if p.new {
                    p.new = false;
                    g.alive += 1;
                }
                self.gate(g, q, true);
                if trace() {
                    eprintln!("[sched] {:?} p{q}: has the core", std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_micros() % 100_000_000);
                }
            }
        }
        if let Some(o) = g.owner {
            while let Some(c) = g.ctx.iter().position(|x| *x == Ctx::Free) {
                let Some(p) = g.progs.get_mut(&o) else { break };
                if need(p, nctx) == 0 {
                    break;
                }
                p.reserved += 1;
                g.ctx[c] = Ctx::Reserved { prog: o, at: now };
            }
        }
        let progs = &g.progs;
        g.queue.retain(|q| progs.get(q).is_some_and(|p| need(p, nctx) > 0));
    }

    /// Hw: program `q` is live from now on: a domain of its own, a slot at the end of the
    /// round (`share` next).
    fn join(&self, g: &mut St, q: u64) {
        // not the domain of the slot now, if a program that ended had it: `q` would run in the rest of
        // that slot, before the caches are emptied (it has left the schedule: no later slot is its)
        let d = (1..=15u8).find(|d| self.dom_free(g, *d)).expect("a domain for each live program");
        self.join_as(g, q, d);
    }

    /// Hw: may a program that becomes live now have domain `d`?
    fn dom_free(&self, g: &St, d: u8) -> bool {
        d != self.hw.as_ref().map_or(0, |(hw, ..)| hw.now().0)
            && !g.ring.iter().any(|r| g.progs.get(r).is_some_and(|p| p.dom == d))
    }

    fn join_as(&self, g: &mut St, q: u64, d: u8) {
        let p = g.progs.get_mut(&q).unwrap();
        p.new = false;
        p.dom = d;
        g.alive += 1;
        g.ring.push_back(q);
        crate::mark::mark(crate::mark::M::Owner, q, d as u64);
        if trace() {
            eprintln!("[sched] p{q}: domain {d}, {} live", g.ring.len());
        }
    }

    /// Hw: programs joined: the schedule, and what each held above its new share back.
    /// `empty`: none was live before, so the first of them runs at once.
    fn share(&self, g: &mut St, empty: bool) {
        self.hw_sched(g);
        if empty && self.hw.as_ref().is_some_and(|(hw, ..)| hw.restart()) {
            g.grid += 1;
            self.clock.notify_all();
        }
        let ring: Vec<u64> = g.ring.iter().copied().collect();
        for id in ring {
            let q = self.quota(g, id);
            let Some(p) = g.progs.get(&id) else { continue };
            if p.releasing || p.held + p.reserved <= q {
                continue;
            }
            if p.held <= q {
                // its reservations above the share go back
                let mut extra = p.held + p.reserved - q;
                for x in g.ctx.iter_mut() {
                    if extra > 0 && matches!(*x, Ctx::Reserved { prog, .. } if prog == id) {
                        *x = Ctx::Free;
                        extra -= 1;
                    }
                }
                let p = g.progs.get_mut(&id).unwrap();
                p.reserved = q - p.held;
            } else {
                self.release(g, id);
            }
        }
    }

    // ------------------------------------------- programs that move (R4 step C, Hw)
    /// Room for one more live program: its first context would not wait for one to end.
    pub fn room(&self) -> bool {
        let g = self.lock();
        g.alive < self.max_alive.min(g.ctx.len()).min(14) && !g.progs.values().any(|p| p.new)
    }

    /// The program to move to a core with fewer: the last that waits to become live, else
    /// the last in the rotation (it waits longest for its next slot). `user`: one of theirs.
    pub fn spare(&self, user: Option<u64>) -> Option<u64> {
        let g = self.lock();
        let ok = |q: &u64, new: bool| g.progs.get(q)
            .is_some_and(|p| !p.leaving && (p.new || !new) && user.is_none_or(|u| p.user == u));
        g.queue.iter().rev().copied().find(|q| ok(q, true))
            .or_else(|| g.ring.iter().rev().copied().find(|q| ok(q, false)))
    }

    /// Program `id` is to go (`on`) to another core: its threads are asked for its contexts,
    /// and `take` gives none (`MOVED`). Or it stays after all.
    pub fn leave_for(&self, id: u64, on: bool) {
        let mut g = self.lock();
        let Some(p) = g.progs.get_mut(&id) else { return };
        p.leaving = on;
        if on && !p.releasing {
            self.release(&mut g, id);
        }
        self.maintain(&mut g);
        drop(g);
        self.cv.notify_all();
    }

    /// Has program `id`, asked to leave (`leave_for`), given everything back, and does no thread
    /// of it wait here? If so that stays, as `take` gives it nothing. None: it is not here (it ended).
    pub fn is_out(&self, id: u64) -> Option<bool> {
        self.lock().progs.get(&id)
            .map(|p| p.leaving && !p.releasing && p.held + p.reserved + p.want + p.claimed == 0)
    }

    /// What keeps `id` from being out (`is_out`), for a message.
    pub fn still(&self, id: u64) -> String {
        self.lock().progs.get(&id).map_or("not there".into(), |p| {
            format!("{} held, {} reserved, {} claimed, {} threads waiting{}", p.held, p.reserved, p.claimed, p.want,
                    if p.releasing { ", asked for its contexts" } else { "" })
        })
    }

    /// Program `id` out of this scheduler (`is_out`).
    pub fn take_out(&self, id: u64) -> Option<Moving> {
        let mut g = self.lock();
        let (prog, gate) = self.remove(&mut g, id);
        if let Some(f) = &gate {
            f(false);
        }
        self.maintain(&mut g);
        drop(g);
        self.cv.notify_all();
        prog.map(|p| Moving { new: p.new, user: p.user, turns: p.turns, ended: p.ended })
    }

    /// A program from other cores' schedulers into those of `to`, with so many active threads and
    /// this gate in each. Live there at once if it was before, with the same domain in all: the
    /// link between two cores goes by it. False: no domain is free in all of them.
    pub fn put_in(to: Vec<(&Sched, usize, Option<Gate>)>, id: u64, m: &Moving) -> bool {
        let mut gs: Vec<_> = to.iter().map(|t| t.0.lock()).collect();       // (one thread moves programs)
        let dom = (1..=15u8).find(|&d| to.iter().zip(&gs).all(|(t, g)| t.0.dom_free(g, d)));
        let Some(dom) = dom.or(m.new.then_some(0)) else { return false };
        for (k, ((s, active, gate), g)) in to.into_iter().zip(&mut gs).enumerate() {
            g.progs.insert(id, Prog { new: true, user: m.user, active, turns: if k == 0 { m.turns } else { 0 }, ended: m.ended,
                                      ..Prog::default() });
            if let Some(f) = gate {
                g.gates.insert(id, f);
            }
            if !m.new {
                let empty = g.alive == 0;
                s.join_as(g, id, dom);
                s.share(g, empty);
            }
            s.maintain(g);
            s.cv.notify_all();
        }
        true
    }

    /// `dispatch` in Hw. The programs that wait for their first context join the
    /// rotation while there is room (a context each at least: at most NCTX live, and 14,
    /// as one of the 15 domains may still have the slot now), each a domain of its own, at the end of the round; the shares
    /// change with them, and a program holding more than its new share gives its
    /// contexts back (`release`) and takes its share again. Then free contexts go to
    /// the programs that wait, the first first, each up to its share, but as many as
    /// the program whose slot is next or now lacks stay free for it (no other can run
    /// before the next gate).
    fn dispatch_hw(&self, g: &mut St) {
        let nctx = g.ctx.len();
        let cap = self.max_alive.min(nctx).min(14);
        let (mut joined, empty) = (false, g.alive == 0);
        while g.alive < cap {
            let Some(q) = g.queue.iter().copied()
                .find(|q| g.progs.get(q).is_some_and(|p| p.new && need(p, nctx) > 0)) else { break };
            self.join(g, q);
            joined = true;
        }
        if joined {
            self.share(g, empty);
        }
        let now = Instant::now();
        while let Some(c) = g.ctx.iter().position(|x| *x == Ctx::Free) {
            let free = g.ctx.iter().filter(|x| **x == Ctx::Free).count();
            let kept = g.next_turn.and_then(|q| g.progs.get(&q)).map_or(0, |p| lack(p, nctx));
            // the program whose slot is next first (D-093), then the queue's order
            let ok = |q: &u64| g.progs.get(q).is_some_and(|p| {
                !p.new && need(p, nctx) > 0 && p.held + p.reserved < self.quota(g, *q)
            });
            let first = g.next_turn.filter(|q| g.queue.contains(q) && ok(q));
            let other = || g.queue.iter().copied().find(ok).filter(|_| free > kept);
            let Some(id) = first.or_else(other) else { break };
            let p = g.progs.get_mut(&id).unwrap();
            if p.held + p.reserved == 0 {
                p.turn = Some(now);
            }
            p.reserved += 1;
            g.ctx[c] = Ctx::Reserved { prog: id, at: now };
        }
        let progs = &g.progs;
        g.queue.retain(|q| progs.get(q).is_some_and(|p| need(p, nctx) > 0));
    }

    /// Slots: the programs that wait for their first context join the rotation while
    /// there is room, at the end of the round (before the program whose turn was
    /// last); then the next program in it, whether it wants the core or not.
    fn next_in_ring(&self, g: &mut St) -> Option<u64> {
        let nctx = g.ctx.len();
        while g.alive < self.max_alive {
            let Some(q) = g.queue.iter().copied()
                .find(|q| g.progs.get(q).is_some_and(|p| p.new && need(p, nctx) > 0)) else { break };
            g.progs.get_mut(&q).unwrap().new = false;
            g.alive += 1;
            let at = if g.last.is_some() && g.ring.back() == g.last.as_ref() { g.ring.len() - 1 } else { g.ring.len() };
            g.ring.insert(at, q);
        }
        let q = g.ring.pop_front()?;
        g.ring.push_back(q);
        Some(q)
    }

    /// `turns` in Slots: the turn is its program's up to its boundary, whatever its
    /// threads do. There it ends if another program is in the rotation or may join it
    /// (its gate shuts; its contexts come back, `release`, or it holds none); alone,
    /// the program keeps the core and the turn renews. True: the turn ended.
    fn slot_boundary(&self, g: &mut St, o: u64, now: Instant) -> bool {
        let nctx = g.ctx.len();
        let mut end = g.turn_end.unwrap_or(now);
        if now < end {
            return false;
        }
        let here = g.progs.contains_key(&o);
        let others = g.ring.iter().any(|&q| q != o)
            || g.alive < self.max_alive
                && g.queue.iter().any(|q| g.progs.get(q).is_some_and(|p| p.new && need(p, nctx) > 0));
        if here && !others {
            while end <= now {
                end += self.slice;
            }
            g.turn_end = Some(end);
            return false;
        }
        crate::mark::mark(crate::mark::M::Boundary, o, (now - end).as_nanos() as u64);
        if trace() {
            eprintln!("[sched] {:?} p{o}: boundary seen {} us after it", std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_micros() % 100_000_000,
                (now - end).as_micros());
        }
        self.gate(g, o, false);
        if g.progs.get(&o).is_some_and(|p| p.held + p.reserved > 0) {
            self.release(g, o);
        } else {
            self.give_up(g, end);
        }
        true
    }

    /// `turns` with isolation. A turn renews every SLICE from its start while no other
    /// program waits, so it ends only on those boundaries (a program that arrives
    /// between two waits for the next): at one, if another program waits, its
    /// contexts all come back (`release`; `released` gives the core up). A program
    /// that holds no context gives its turn up at once; one that ended, likewise.
    /// Slots: `slot_boundary`. True: the turn ended.
    fn turns_isolated(&self, g: &mut St) -> bool {
        let nctx = g.ctx.len();
        let now = Instant::now();
        let Some(o) = g.owner else { return false };
        // its turn ended at `turn_end`: it gives the core up once its contexts are back
        if g.progs.get(&o).is_some_and(|p| p.releasing) {
            return false;
        }
        if self.iso == Isolation::Slots {
            return self.slot_boundary(g, o, now);
        }
        // the boundary: `turn_end`, moved on past those nobody looked at in time
        let mut end = g.turn_end.unwrap_or(now);
        if now >= end + GRACE {
            let k = ((now - end).as_nanos() / self.slice.as_nanos()) as u32;
            end += self.slice * k;
            if now >= end + GRACE {
                end += self.slice;
            }
            g.turn_end = Some(end);
        }
        let at_end = now >= end;
        let p = g.progs.get(&o);
        if p.is_none_or(|p| p.held + p.reserved == 0) {
            self.give_up(g, now);
            return true;
        }
        if at_end {
            let others = g.queue.iter()
                .any(|q| *q != o && g.progs.get(q).is_some_and(|p| need(p, nctx) > 0 && self.can_go(g, p)));
            if others {
                crate::mark::mark(crate::mark::M::Boundary, o, (now - end).as_nanos() as u64);
                if trace() {
                    eprintln!("[sched] {:?} p{o}: boundary seen {} us after it", std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_micros() % 100_000_000,
                        (now - end).as_micros());
                }
                self.release(g, o);
                return true;
            }
            g.turn_end = Some(end + self.slice);
        }
        false
    }

    /// While the programs that wait need more contexts than are free or on their way
    /// back, end the turn of the program whose turn began first, if it is over and
    /// others than it wait. True: a turn ended.
    fn turns(&self, g: &mut St) -> bool {
        if self.iso == Isolation::Hw {
            return false; // the core's slots end turns; shares change as programs join
        }
        if self.iso != Isolation::Off {
            return self.turns_isolated(g);
        }
        let nctx = g.ctx.len();
        let now = Instant::now();
        let mut ended = false;
        loop {
            let free = g.ctx.iter().filter(|x| **x == Ctx::Free).count();
            let coming: usize = g.progs.values().filter(|p| p.releasing).map(|p| p.held).sum();
            let needs: Vec<(u64, usize)> = g.queue.iter()
                .filter_map(|q| g.progs.get(q).filter(|p| self.can_go(g, p)).map(|p| (*q, need(p, nctx))))
                .filter(|x| x.1 > 0).collect();
            let total: usize = needs.iter().map(|x| x.1).sum();
            if total <= free + coming {
                return ended;
            }
            let over = g.progs.iter()
                .filter(|(_, p)| !p.releasing && p.held + p.reserved > 0
                        && p.turn.is_some_and(|t| now - t >= self.slice))
                .filter(|(id, _)| {
                    let own = needs.iter().find(|x| x.0 == **id).map_or(0, |x| x.1);
                    total - own > free + coming
                })
                .min_by_key(|(_, p)| p.turn)
                .map(|(id, _)| *id);
            let Some(id) = over else { return ended };
            self.release(g, id);
            ended = true;
        }
    }

    /// Programs wait for a context (another program, or another thread of `id`) and
    /// none is free: a thread of `id` that is idle, or blocked in a host call, gives
    /// its context up.
    pub fn contended(&self, id: u64) -> bool {
        let g = self.lock();
        if self.iso != Isolation::Off {
            // its own threads wait for its contexts; or, in Turns, another program
            // waits for the core, which it gets once this one's threads all wait
            let nctx = g.ctx.len();
            return g.progs.get(&id).is_some_and(|p| p.want > p.reserved + p.claimed)
                || self.iso == Isolation::Turns && g.queue.iter()
                    .any(|q| *q != id && g.progs.get(q).is_some_and(|p| need(p, nctx) > 0 && self.can_go(&g, p)));
        }
        if g.ctx.contains(&Ctx::Free) {
            return false;
        }
        let nctx = g.ctx.len();
        g.progs.get(&id).is_some_and(|p| p.want > p.reserved + p.claimed)
            || g.queue.iter().any(|q| *q != id
                                  && g.progs.get(q).is_some_and(|p| need(p, nctx) > 0 && self.can_go(&g, p)))
    }

    /// `id`'s turn is over: each of its threads gives its context back now.
    pub fn releasing(&self, id: u64) -> bool {
        self.lock().progs.get(&id).is_some_and(|p| p.releasing)
    }

    /// Another thread of `id` waits for a context and none was handed over: a thread
    /// of it that has run for a slice gives its own up.
    pub fn siblings_wait(&self, id: u64) -> bool {
        self.lock().progs.get(&id).is_some_and(|p| p.want > p.reserved + p.claimed)
    }

    /// Hw: slots of `id` that have ended (`Host::turns_ended`).
    pub fn turns_ended(&self, id: u64) -> Option<u64> {
        if self.iso != Isolation::Hw {
            return None;
        }
        self.lock().progs.get(&id).map(|p| p.ended)
    }

    /// Turns `id` was asked to end.
    pub fn turns_of(&self, id: u64) -> u64 {
        self.lock().progs.get(&id).map_or(0, |p| p.turns)
    }

    /// Program `id` ended (its threads hold no context). `idle` runs, the lock held,
    /// if no program is live now (none can become live meanwhile).
    pub fn leave(&self, id: u64, idle: impl FnOnce()) {
        let mut g = self.lock();
        let gate = self.remove(&mut g, id).1;
        if g.alive == 0 {
            idle();
        }
        self.maintain(&mut g);
        drop(g);
        drop(gate);
        self.cv.notify_all();
    }

    fn remove(&self, g: &mut St, id: u64) -> (Option<Prog>, Option<Gate>) {
        let p = g.progs.remove(&id);
        if p.as_ref().is_some_and(|p| !p.new) {
            g.alive -= 1;
        }
        for x in g.ctx.iter_mut() {
            if matches!(*x, Ctx::Reserved { prog, .. } | Ctx::Held { prog } if prog == id) {
                *x = Ctx::Free;
            }
        }
        g.queue.retain(|&q| q != id);
        let in_ring = g.ring.contains(&id);
        g.ring.retain(|&q| q != id);
        if in_ring && self.iso == Isolation::Hw {
            self.hw_sched(g);
        }
        if g.open == Some(id) {
            g.open = None;
        }
        if g.next_turn == Some(id) {
            g.next_turn = None;
        }
        (p, g.gates.remove(&id))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicU32, Ordering};

    const SLICE: Duration = Duration::from_millis(40);
    const TICK: Duration = Duration::from_millis(40);

    fn sched(nctx: u32) -> (Arc<Sched>, Arc<AtomicU32>) {
        sched_slice(nctx, SLICE)
    }

    fn sched_slice(nctx: u32, slice: Duration) -> (Arc<Sched>, Arc<AtomicU32>) {
        let pokes = Arc::new(AtomicU32::new(0));
        let p = pokes.clone();
        let s = Sched::with_times(nctx, 16, Box::new(move |c| {
            p.fetch_or(1 << c, Ordering::SeqCst);
        }), slice, TICK, Isolation::Off, Box::new(|_| {}));
        (Arc::new(s), pokes)
    }

    /// A context for `id`; a wait that does not end fails the test, not hangs it.
    fn take(s: &Sched, id: u64) -> u32 {
        let t0 = Instant::now();
        s.take(id, None, &|| t0.elapsed() > Duration::from_secs(20)).unwrap().expect("a context within 20 s")
    }

    /// An isolated scheduler: the programs whose turns began (each one's flush).
    fn isolated(nctx: u32, iso: Isolation) -> (Arc<Sched>, Arc<AtomicU32>, Arc<Mutex<Vec<u64>>>) {
        let pokes = Arc::new(AtomicU32::new(0));
        let p = pokes.clone();
        let flushed = Arc::new(Mutex::new(Vec::new()));
        let f = flushed.clone();
        let mut s = Sched::with_times(nctx, 16, Box::new(move |c| {
            p.fetch_or(1 << c, Ordering::SeqCst);
        }), SLICE, TICK, iso, Box::new(move |id| f.lock().unwrap().push(id)));
        s.pad = Duration::from_millis(5);
        (Arc::new(s), pokes, flushed)
    }

    /// A fake of the core's slots: the schedules written.
    struct FakeSlots(Mutex<Vec<Vec<u8>>>);

    impl HwSlots for FakeSlots {
        fn sched(&self, progs: &[(u8, u64)]) {
            self.0.lock().unwrap().push(progs.iter().map(|p| p.0).collect());
        }
        fn now(&self) -> (u8, bool, u64, u64) {
            (0, false, 0, 0)
        }
    }

    /// A core's slots with a clock: long ones, so that a wait for the grid shows.
    struct ClockSlots { st: Mutex<(Vec<u8>, u8, Instant)>, t0: Instant, restarts: AtomicU32 }

    impl HwSlots for ClockSlots {
        fn sched(&self, progs: &[(u8, u64)]) {
            self.st.lock().unwrap().0 = progs.iter().map(|p| p.0).collect();
        }
        fn restart(&self) -> bool {
            let mut st = self.st.lock().unwrap();
            (st.1, st.2) = (st.0.first().copied().unwrap_or(0), Instant::now());
            self.restarts.fetch_add(1, Ordering::SeqCst);
            true
        }
        fn now(&self) -> (u8, bool, u64, u64) {
            let st = self.st.lock().unwrap();
            let cyc = |t: Instant| (t - self.t0).as_nanos() as u64 / 10;
            (st.1, true, cyc(st.2), cyc(Instant::now()))
        }
    }

    /// A program that joins an empty core has its slot, and its gate open, at once: not after
    /// the rest of nobody's slot (here 30 s). One that joins beside another waits for the grid.
    #[test]
    fn hw_empty_core_starts_at_once() {
        let now = Instant::now();
        let hw = Arc::new(ClockSlots { st: Mutex::new((Vec::new(), 0, now)), t0: now, restarts: AtomicU32::new(0) });
        let s = Arc::new(Sched::with_times(4, 4, Box::new(|_| {}), SLICE, TICK, Isolation::Hw,
                                           Box::new(|_| panic!("no flush in Hw"))).with_hw(hw.clone(), 3_000_000_000, 1000));
        let c = s.clone();
        std::thread::spawn(move || c.clock_hw());
        std::thread::sleep(Duration::from_millis(30));       // it sleeps until the end of nobody's slot
        for n in 1..=2 {
            let (a, b) = (s.register(0), s.register(0));
            let open = Arc::new(AtomicU32::new(0));
            let o = open.clone();
            s.set_gate(a, Box::new(move |up| o.store(up as u32, Ordering::SeqCst)));
            s.active(a, true);
            let ca = take(&s, a);
            let t = Instant::now();
            while open.load(Ordering::SeqCst) == 0 {
                assert!(t.elapsed() < Duration::from_millis(400), "its gate opens at once");
                std::thread::sleep(Duration::from_millis(1));
            }
            s.active(b, true);
            let cb = take(&s, b);
            assert_eq!(hw.restarts.load(Ordering::SeqCst), n, "only for the first on an empty core");
            s.give_back(a, ca);
            s.give_back(b, cb);
            s.leave(a, || ());
            s.leave(b, || ());
        }
    }

    /// The core's slots: programs hold contexts at once (no turns), each a domain of
    /// its own in the schedule, up to an equal share; one joining takes its share
    /// from one holding more (its contexts come back and it takes its share again);
    /// one leaving leaves the schedule, and the others' shares grow.
    #[test]
    fn hw_slots_shares() {
        let fake = Arc::new(FakeSlots(Mutex::new(Vec::new())));
        let pokes = Arc::new(AtomicU32::new(0));
        let p = pokes.clone();
        let s = Arc::new(Sched::with_times(4, 16, Box::new(move |c| {
            p.fetch_or(1 << c, Ordering::SeqCst);
        }), SLICE, TICK, Isolation::Hw, Box::new(|_| panic!("no flush in Hw"))).with_hw(fake.clone(), 1000, 100));
        let (a, b) = (s.register(0), s.register(0));
        s.active(a, true);
        let a1 = take(&s, a);
        assert_eq!(s.dom(a), Some(1));
        assert_eq!(*fake.0.lock().unwrap(), vec![vec![1]]);
        // a alone: its share is every context
        let mut held = vec![a1];
        for _ in 0..3 {
            s.active(a, true);
            held.push(take(&s, a));
        }
        held.sort();
        assert_eq!(held, vec![0, 1, 2, 3]);
        // b joins: a must give two back (all four come back, it takes two again)
        s.active(b, true);
        let s2 = s.clone();
        let hb = std::thread::spawn(move || take(&s2, b));
        let t0 = Instant::now();
        while !s.releasing(a) {
            assert!(t0.elapsed() < Duration::from_secs(1), "a is asked to give contexts back");
            std::thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(s.dom(b), Some(2));
        assert_eq!(fake.0.lock().unwrap().last().unwrap(), &vec![1, 2]);
        assert_ne!(pokes.load(Ordering::SeqCst), 0);
        for &c in &held {
            s.give_back(a, c);
        }
        let b1 = hb.join().unwrap();
        // a's share is two now: two of its threads get one, a third waits
        let (x, y) = (take(&s, a), take(&s, a));
        let s3 = s.clone();
        let ha = std::thread::spawn(move || take(&s3, a));
        std::thread::sleep(Duration::from_millis(30));
        assert!(!ha.is_finished(), "a holds its share");
        assert!(![x, y].contains(&b1));
        // b leaves: the schedule is a's alone, and a's third thread gets a context
        s.give_back(b, b1);
        s.leave(b, || {});
        assert_eq!(fake.0.lock().unwrap().last().unwrap(), &vec![1]);
        let z = ha.join().unwrap();
        assert!(![x, y].contains(&z));
    }

    /// Hw with more programs than contexts: the ones waiting join as the live ones
    /// leave.
    #[test]
    fn hw_slots_turn_over() {
        // D-093: two programs of three threads on four contexts hold two each; when A's
        // gate shuts, B (next) needs a third: A gives its contexts back, B takes one
        let fake = Arc::new(FakeSlots(Mutex::new(Vec::new())));
        let s = Arc::new(Sched::with_times(4, 4, Box::new(|_| {}), SLICE, TICK, Isolation::Hw,
                                           Box::new(|_| panic!("no flush in Hw"))).with_hw(fake.clone(), 1000, 100));
        let (a, b) = (s.register(0), s.register(0));
        for _ in 0..3 {
            s.active(a, true);
            s.active(b, true);
        }
        let (a1, a2, b1, b2) = (take(&s, a), take(&s, a), take(&s, b), take(&s, b));
        let s2 = s.clone();
        let h = std::thread::spawn(move || take(&s2, b));
        std::thread::sleep(Duration::from_millis(30));
        assert!(!h.is_finished(), "B has its share");
        {
            let mut g = s.lock();
            s.turn_over(&mut g, a);
            assert_eq!(g.next_turn, Some(b));
        }
        assert!(s.releasing(a), "A gives its contexts back");
        s.give_back(a, a1);
        s.give_back(a, a2);
        let b3 = h.join().unwrap();
        assert!(![b1, b2].contains(&b3) && [a1, a2].contains(&b3), "B takes one of A's");
        assert!(!s.releasing(a));
    }

    #[test]
    fn hw_slots_turn_over_ring() {
        // B's three threads take turns (a ring): two hold a context, the third has just
        // parked its wait, and none asks for one when A's gate shuts. B still lacks one:
        // A gives its two back, and may not take the one B lacks before B does
        let fake = Arc::new(FakeSlots(Mutex::new(Vec::new())));
        let s = Arc::new(Sched::with_times(4, 4, Box::new(|_| {}), SLICE, TICK, Isolation::Hw,
                                           Box::new(|_| panic!("no flush in Hw"))).with_hw(fake.clone(), 1000, 100));
        let (a, b) = (s.register(0), s.register(0));
        for _ in 0..3 {
            s.active(b, true);
        }
        s.active(a, true);
        s.active(a, true);
        let (a1, a2, b1, b2) = (take(&s, a), take(&s, a), take(&s, b), take(&s, b));
        {
            let mut g = s.lock();
            assert_eq!(g.progs[&b].want, 0);
            s.turn_over(&mut g, a);
        }
        assert!(s.releasing(a), "A gives its contexts back though B asks for none now");
        s.give_back(a, a1);
        s.give_back(a, a2);
        let s2 = s.clone();
        let h1 = std::thread::spawn(move || take(&s2, a));
        let s2 = s.clone();
        let h2 = std::thread::spawn(move || take(&s2, a));
        std::thread::sleep(Duration::from_millis(30));
        assert_eq!([&h1, &h2].iter().filter(|h| h.is_finished()).count(), 1, "one stays free for B");
        let b3 = take(&s, b);
        assert!(![b1, b2].contains(&b3) && [a1, a2].contains(&b3));
        // B's gate shuts: A lacks one, B gives back, A's second thread goes on
        {
            let mut g = s.lock();
            s.turn_over(&mut g, b);
        }
        for c in [b1, b2, b3] {
            s.give_back(b, c);
        }
        h1.join().unwrap();
        h2.join().unwrap();
    }

    #[test]
    fn hw_slots_waiting_join() {
        let fake = Arc::new(FakeSlots(Mutex::new(Vec::new())));
        let s = Arc::new(Sched::with_times(2, 4, Box::new(|_| {}), SLICE, TICK, Isolation::Hw,
                                           Box::new(|_| panic!("no flush in Hw"))).with_hw(fake.clone(), 1000, 100));
        let ids: Vec<u64> = (0..4).map(|_| s.register(0)).collect();
        for &i in &ids {
            s.active(i, true);
        }
        let (a1, b1) = (take(&s, ids[0]), take(&s, ids[1]));
        let hs: Vec<_> = ids[2..].iter().map(|&i| {
            let s2 = s.clone();
            std::thread::spawn(move || take(&s2, i))
        }).collect();
        std::thread::sleep(Duration::from_millis(30));
        assert!(hs.iter().all(|h| !h.is_finished()), "two live at most");
        s.give_back(ids[0], a1);
        s.leave(ids[0], || {});
        s.give_back(ids[1], b1);
        s.leave(ids[1], || {});
        let t0 = Instant::now();
        while !hs.iter().all(|h| h.is_finished()) {
            assert!(t0.elapsed() < Duration::from_secs(2), "the waiting programs join: {:?}",
                    fake.0.lock().unwrap());
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    /// With isolation only one program holds contexts, though more are free; the
    /// next one's turn starts at a boundary of the first one's (SLICE after it began)
    /// plus the pad, with the caches emptied first; the first one's own threads still
    /// get free contexts in its turn.
    #[test]
    fn isolated_one_program_at_a_time() {
        let (s, pokes, flushed) = isolated(4, Isolation::Turns);
        let (a, b) = (s.register(0), s.register(0));
        s.active(a, true);
        s.active(b, true);
        let t0 = Instant::now();
        let ca = take(&s, a);
        assert_eq!(*flushed.lock().unwrap(), vec![a]);
        let s2 = s.clone();
        let hb = std::thread::spawn(move || (take(&s2, b), Instant::now()));
        std::thread::sleep(Duration::from_millis(10));
        assert!(!hb.is_finished(), "b waits though three contexts are free");
        s.active(a, true);
        let ca2 = take(&s, a);
        assert_ne!(ca, ca2);
        while !s.releasing(a) {
            assert!(t0.elapsed() < SLICE * 3);
            std::thread::sleep(Duration::from_millis(1));
        }
        let ended = t0.elapsed();
        assert!(ended >= SLICE && ended < SLICE + GRACE, "{ended:?}");
        assert_eq!(pokes.load(Ordering::SeqCst), 1 << ca | 1 << ca2);
        assert!(s.elsewhere(b) && !s.elsewhere(a));
        std::thread::sleep(Duration::from_millis(2));
        s.give_back(a, ca);
        s.give_back(a, ca2);
        let (_, at) = hb.join().unwrap();
        let start = at - t0;
        assert!(start >= SLICE + s.pad && start < SLICE + s.pad + GRACE, "{start:?}");
        assert_eq!(*flushed.lock().unwrap(), vec![a, b]);
        assert!(s.elsewhere(a) && !s.elsewhere(b));
        // a's memory changed while it was off the core: emptied before its next turn
        assert!(s.defer_flush(a));
        assert!(!s.defer_flush(b), "b has the core: it invalidates at once");
    }

    /// Turns: a program whose threads all give their contexts back gives the core up
    /// at once. Slots: it keeps it to the boundary.
    #[test]
    fn isolated_idle_program() {
        for iso in [Isolation::Turns, Isolation::Slots] {
            let (s, _, _) = isolated(2, iso);
            let (a, b) = (s.register(0), s.register(0));
            s.active(a, true);
            s.active(b, true);
            let t0 = Instant::now();
            let ca = take(&s, a);
            let s2 = s.clone();
            let hb = std::thread::spawn(move || (take(&s2, b), Instant::now()));
            std::thread::sleep(Duration::from_millis(10));
            s.active(a, false);
            s.give_back(a, ca);
            let start = hb.join().unwrap().1 - t0;
            match iso {
                Isolation::Turns => assert!(start < Duration::from_millis(10) + s.pad + GRACE, "{start:?}"),
                _ => assert!(start >= SLICE + s.pad && start < SLICE + s.pad + GRACE, "{start:?}"),
            }
        }
    }

    /// Slots: the programs take turns in a fixed rotation, whether they want the core
    /// or not (a program in a host call keeps its turns, for its client to serve the
    /// call), and a turn ends at its boundary though no thread waits for a context.
    /// Each program's gate is open in its turns only.
    #[test]
    fn slots_fixed_rotation() {
        let (s, _, _) = isolated(2, Isolation::Slots);
        let s2 = s.clone();
        std::thread::spawn(move || s2.clock());
        let (a, b) = (s.register(0), s.register(0));
        s.active(a, true);
        s.active(b, true);
        let t0 = Instant::now();
        let ca = take(&s, a);
        let log = Arc::new(Mutex::new(Vec::new()));
        for id in [a, b] {
            let l = log.clone();
            s.set_gate(id, Box::new(move |open| l.lock().unwrap().push((id, open, t0.elapsed()))));
        }
        let s2 = s.clone();
        let hb = std::thread::spawn(move || (take(&s2, b), t0.elapsed()));
        // a's thread goes into a long host call: it gives its context back
        s.active(a, false);
        s.give_back(a, ca);
        let (cb, start) = hb.join().unwrap();
        let turn = SLICE + s.pad;
        assert!(start >= turn && start < turn + GRACE, "{start:?}");
        // b runs on and no thread waits: its turn ends at its boundary all the same
        while !s.releasing(b) {
            assert!(t0.elapsed() < 3 * turn, "b's turn did not end");
            std::thread::sleep(Duration::from_millis(1));
        }
        let ended = t0.elapsed();
        assert!(ended >= turn + SLICE && ended < turn + SLICE + GRACE, "{ended:?}");
        s.give_back(b, cb);
        // b wants the core again: it waits out a's turn, though a wants none
        let c = take(&s, b);
        let again = t0.elapsed();
        assert!(again >= 3 * turn && again < 3 * turn + GRACE, "{again:?}");
        s.give_back(b, c);
        let l = log.lock().unwrap();
        let ev: Vec<(u64, bool)> = l.iter().map(|x| (x.0, x.1)).collect();
        assert_eq!(ev, vec![(a, true), (b, false), (a, false), (b, true), (b, false), (a, true), (a, false), (b, true)]);
        let due = [SLICE, turn, turn + SLICE, 2 * turn, 2 * turn + SLICE, 3 * turn];
        for (x, d) in l[2..].iter().zip(due) {
            assert!(x.2 >= d && x.2 < d + GRACE, "{:?} at {:?}, due {d:?}", (x.0, x.1), x.2);
        }
    }

    /// A program takes free contexts at once, one per thread; given back, they go to
    /// the next program.
    /// A live program goes from one core's scheduler to another's: its thread gets a context
    /// there, its gate goes along, and the program left behind has the first core alone.
    #[test]
    fn a_program_moves() {
        let of = |k| {
            let hw = Arc::new(FakeSlots(Mutex::new(Vec::new())));
            let s = Sched::new(2, 4, Box::new(|_| {}), Isolation::Hw, Box::new(|_| {}))
                .of_core(k, 2, Default::default()).with_hw(hw.clone(), 1000, 100);
            (Arc::new(s), hw)
        };
        let ((a, ha), (b, hb)) = (of(0), of(1));
        let (p, q) = (a.register(0), a.register(0));
        assert!(b.room());
        let (cp, cq) = (take(&a, p), take(&a, q));
        assert_eq!((a.dom(p), a.dom(q), a.room()), (Some(1), Some(2), false));
        assert_eq!(a.spare(None), Some(q));
        let open = Arc::new(Mutex::new(Vec::new()));
        let o = open.clone();
        a.active(q, true);
        a.set_gate(q, Box::new(move |on| o.lock().unwrap().push(on)));
        a.leave_for(q, true);
        assert!(a.releasing(q), "its threads are asked for its contexts");
        assert_eq!(a.is_out(q), Some(false), "it still holds one");
        assert_eq!(a.take(q, None, &|| false), Err(MOVED.into()));
        a.give_back(q, cq);
        assert_eq!(a.is_out(q), Some(true));
        let m = a.take_out(q).expect("it is there");
        assert_eq!(ha.0.lock().unwrap().last(), Some(&vec![1]));
        assert_eq!((a.count(), a.dom(q), b.dom(q)), (1, None, None));
        let o = open.clone();
        assert!(Sched::put_in(vec![(&b, 1, Some(Box::new(move |on| o.lock().unwrap().push(on))))], q, &m));
        assert_eq!(hb.0.lock().unwrap().last(), Some(&vec![1]));
        assert_eq!((b.count(), b.dom(q)), (1, Some(1)));
        assert_eq!(a.take(q, None, &|| false), Err(MOVED.into()));
        let c = take(&b, q);
        assert!(b.turns_of(q) == 1 && !b.releasing(q));
        b.give_back(q, c);
        b.active(q, false);
        b.leave(q, || {});
        a.give_back(p, cp);
        a.leave(p, || {});
        assert_eq!(*open.lock().unwrap(), [false, false], "shut, and shut as it left");
        assert_eq!((a.count(), b.count()), (0, 0));
    }

    /// One that waits for its first context goes first; one told to stay gets contexts again.
    #[test]
    fn a_waiting_program_moves_first() {
        let hw = || Arc::new(FakeSlots(Mutex::new(Vec::new())));
        let of = |k| Arc::new(Sched::new(1, 4, Box::new(|_| {}), Isolation::Hw, Box::new(|_| {}))
            .of_core(k, 2, Default::default()).with_hw(hw(), 1000, 100));
        let (a, b) = (of(0), of(1));
        let (p, q) = (a.register(0), a.register(0));
        let c = take(&a, p);
        let s = a.clone();
        let t = std::thread::spawn(move || s.take(q, None, &|| false));
        while a.spare(None) != Some(q) {
            std::thread::yield_now();
        }
        a.leave_for(q, true);
        assert_eq!(t.join().unwrap(), Err(MOVED.into()));
        assert_eq!(a.is_out(q), Some(true));
        let m = a.take_out(q).unwrap();
        assert!(Sched::put_in(vec![(&b, 0, None)], q, &m));
        assert_eq!(b.dom(q), None, "not live before its first context");
        take(&b, q);
        assert_eq!(b.dom(q), Some(1));
        a.leave_for(p, true);
        a.give_back(p, c);
        a.leave_for(p, false);
        take(&a, p);
    }

    /// A program on two cores: the same domain on both, the first that is free on both; a thread
    /// waits for a context of its own core only; and back on one with what it had on two.
    #[test]
    fn a_program_on_two_cores() {
        let of = |k| {
            let hw = Arc::new(FakeSlots(Mutex::new(Vec::new())));
            Arc::new(Sched::new(2, 4, Box::new(|_| {}), Isolation::Hw, Box::new(|_| {}))
                .of_core(k, 2, Default::default()).with_hw(hw, 1000, 100))
        };
        let (a, b) = (of(0), of(1));
        let (p, q, r) = (a.register(7), a.register(0), b.register(0));
        let (cp, _cq, cr) = (take(&a, p), take(&a, q), take(&b, r));
        a.leave_for(p, true);
        a.give_back(p, cp);
        let m = Moving::merged(&[a.take_out(p).unwrap()]);
        assert!(Sched::put_in(vec![(&a, 2, None), (&b, 1, None)], p, &m));
        // (1 is r's on b, 2 q's on a)
        assert_eq!((a.dom(q), b.dom(r)), (Some(2), Some(1)));
        assert_eq!((a.dom(p), b.dom(p)), (Some(3), Some(3)));
        assert_eq!((a.count_of(7), b.count_of(7), a.count(), b.count()), (1, 1, 2, 2));
        let (x, y) = (take(&a, p), take(&b, p));
        a.leave_for(p, true);
        b.leave_for(p, true);
        a.give_back(p, x);
        assert_eq!((a.is_out(p), b.is_out(p)), (Some(true), Some(false)));
        b.give_back(p, y);
        assert_eq!(b.is_out(p), Some(true));
        b.give_back(r, cr);
        b.leave(r, || {});
        let turns = a.turns_of(p) + b.turns_of(p);
        let m = Moving::merged(&[a.take_out(p).unwrap(), b.take_out(p).unwrap()]);
        assert!(Sched::put_in(vec![(&b, 3, None)], p, &m));
        assert_eq!((a.count(), b.count(), b.dom(p), b.turns_of(p)), (1, 1, Some(1), turns));
        assert_eq!(a.take(p, None, &|| false), Err(MOVED.into()));
        take(&b, p);
    }

    /// Without a domain that is free on both cores a program stays on one.
    #[test]
    fn no_domain_on_both_cores() {
        let of = |k| Arc::new(Sched::new(15, 14, Box::new(|_| {}), Isolation::Hw, Box::new(|_| {}))
            .of_core(k, 2, Default::default()).with_hw(Arc::new(FakeSlots(Mutex::new(Vec::new()))), 1000, 100));
        let (a, b) = (of(0), of(1));
        let on = |s: &Arc<Sched>, n: usize| (0..n).map(|_| {
            let id = s.register(0);
            take(s, id);
            id
        }).collect::<Vec<_>>();
        let (pa, pb) = (on(&a, 8), on(&b, 13));
        // b keeps the domains from 7 on
        for &id in &pb[..6] {
            b.leave(id, || {});
        }
        let p = pa[7];
        a.leave_for(p, true);
        let c = (0..15).find(|&c| a.lock().ctx[c as usize] == Ctx::Held { prog: p }).unwrap();
        a.give_back(p, c);
        let m = a.take_out(p).unwrap();
        // a has 1 to 7, b 7 to 13: 14 is left
        assert!(Sched::put_in(vec![(&a, 1, None), (&b, 1, None)], p, &m));
        assert_eq!((a.dom(p), b.dom(p)), (Some(14), Some(14)));
        on(&b, 1);
        let q = pa[6];
        a.leave_for(q, true);
        let c = (0..15).find(|&c| a.lock().ctx[c as usize] == Ctx::Held { prog: q }).unwrap();
        a.give_back(q, c);
        let m = a.take_out(q).unwrap();
        // 1 to 6 and 14 on a, and on b 1 and 7 to 14: 15 is left, then none
        assert!(Sched::put_in(vec![(&a, 1, None), (&b, 1, None)], q, &m));
        assert_eq!((a.dom(q), b.dom(q)), (Some(15), Some(15)));
    }

    #[test]
    fn cores_share_ids_and_memory() {
        let mem: Arc<AtomicUsize> = Default::default();
        let of = |k| Sched::new(2, 4, Box::new(|_| {}), Isolation::Off, Box::new(|_| {})).of_core(k, 2, mem.clone());
        let (a, b) = (of(0), of(1));
        assert_eq!([a.register(0), b.register(0), a.register(0), b.register(0)], [1, 2, 3, 4]);
        assert_eq!((a.count(), b.count()), (2, 2));
        a.leave(1, || {});
        assert_eq!((a.count(), b.count()), (1, 2));
        a.with_mem.fetch_add(1, Ordering::AcqRel);
        assert_eq!(b.with_mem.load(Ordering::Acquire), 1);
    }

    #[test]
    fn free_contexts_in_order() {
        let (s, _) = sched(2);
        let a = s.register(0);
        s.active(a, true);
        s.active(a, true);
        let (c0, c1) = (take(&s, a), take(&s, a));
        assert_ne!(c0, c1);
        let b = s.register(0);
        s.active(b, true);
        let s2 = s.clone();
        let h = std::thread::spawn(move || take(&s2, b));
        std::thread::sleep(Duration::from_millis(20));
        assert!(s.contended(a));
        s.active(a, false);
        s.give_back(a, c1);
        assert_eq!(h.join().unwrap(), c1);
        assert!(!s.contended(b));
    }

    /// A context given back while another thread of the same program waits stays in
    /// the program, though another program waited first; a handoff is asked of the
    /// program's threads (poked) while it holds contexts.
    #[test]
    fn handoff_stays_in_the_program() {
        // a's turn must outlast the first part, also on a loaded host: once it is over,
        // a must give both contexts back, and its thread would wait for the first alone
        let slice = Duration::from_millis(1000);
        let (s, pokes) = sched_slice(2, slice);
        let (a, b) = (s.register(0), s.register(0));
        for _ in 0..3 {
            s.active(a, true);
        }
        s.active(b, true);
        let (c0, c1) = (take(&s, a), take(&s, a));
        let s2 = s.clone();
        let hb = std::thread::spawn(move || take(&s2, b));
        std::thread::sleep(Duration::from_millis(15));
        let s3 = s.clone();
        let ha = std::thread::spawn(move || take(&s3, a));
        std::thread::sleep(Duration::from_millis(15));
        assert_eq!(pokes.load(Ordering::SeqCst), 1 << c0 | 1 << c1);
        assert!(s.claim(a));
        assert!(!s.claim(a), "one handoff for one thread");
        s.give_back(a, c0);
        assert_eq!(ha.join().unwrap(), c0);
        // b gets a context only when a's turn is over: then a gives both back
        std::thread::sleep(slice);
        let t0 = Instant::now();
        while !s.releasing(a) {
            assert!(t0.elapsed() < Duration::from_secs(10));
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(s.turns_of(a) == 1);
        s.give_back(a, c0);
        s.give_back(a, c1);
        hb.join().unwrap();
    }

    /// A program comes back for as many contexts as it has active threads, though
    /// only one of them wants a context: they are reserved for it, and a reservation
    /// not taken goes back after a tick.
    #[test]
    fn gang_comes_back_whole() {
        let (s, _) = sched(4);
        let a = s.register(0);
        for _ in 0..4 {
            s.active(a, true);
        }
        let c = take(&s, a);
        // three more reserved at once: the first take reserved for 4 active threads
        let t0 = Instant::now();
        let more: Vec<u32> = (0..3).map(|_| take(&s, a)).collect();
        assert!(t0.elapsed() < Duration::from_millis(5), "reserved, not waited for");
        let mut all = more.clone();
        all.push(c);
        all.sort();
        all.dedup();
        assert_eq!(all.len(), 4);
        for x in more {
            s.give_back(a, x);
        }
        s.give_back(a, c);
        // a reservation nobody takes goes back after a tick
        let b = s.register(0);
        s.active(b, true);
        s.active(b, true);
        let _ = take(&s, b);
        let g = s.lock();
        let reserved = g.ctx.iter().filter(|x| matches!(x, Ctx::Reserved { .. })).count();
        drop(g);
        assert_eq!(reserved, 1);
        std::thread::sleep(TICK + Duration::from_millis(5));
        s.maintain(&mut s.lock());
        assert!(!s.lock().ctx.iter().any(|x| matches!(x, Ctx::Reserved { .. })));
    }

    /// Two programs of two threads on two contexts take turns as wholes: each turn
    /// ends after the slice, with both of its contexts at once.
    #[test]
    fn turns_whole_programs() {
        let (s, pokes) = sched(2);
        let ids: Vec<u64> = (0..2).map(|_| s.register(0)).collect();
        for &id in &ids {
            s.active(id, true);
            s.active(id, true);
        }
        let a = ids[0];
        let ca = [take(&s, a), take(&s, a)];
        let b = ids[1];
        let s2 = s.clone();
        let hb = std::thread::spawn(move || [take(&s2, b), take(&s2, b)]);
        let t0 = Instant::now();
        while !s.releasing(a) {
            assert!(t0.elapsed() < SLICE * 4);
            std::thread::sleep(Duration::from_millis(2));
        }
        assert!(t0.elapsed() >= SLICE - Duration::from_millis(5));
        assert_eq!(pokes.load(Ordering::SeqCst), 0b11);
        s.give_back(a, ca[0]);
        s.give_back(a, ca[1]);
        let cb = hb.join().unwrap();
        assert_ne!(cb[0], cb[1]);
        assert!(!s.releasing(a));
        assert_eq!(s.turns_of(a), 1);
    }

    /// A new program waits for room among the live ones; leaving makes room.
    #[test]
    fn new_programs_wait_for_room() {
        let pokes = Box::new(|_| {});
        let s = Arc::new(Sched::with_times(4, 1, pokes, SLICE, TICK, Isolation::Off, Box::new(|_| {})));
        let a = s.register(0);
        let c = s.take(a, None, &|| false).unwrap().unwrap();
        let b = s.register(0);
        let s2 = s.clone();
        let h = std::thread::spawn(move || s2.take(b, None, &|| false).unwrap());
        std::thread::sleep(Duration::from_millis(30));
        assert!(!h.is_finished());
        s.give_back(a, c);
        s.leave(a, || {});
        assert!(h.join().unwrap().is_some());
    }
}
