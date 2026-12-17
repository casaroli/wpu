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
//! Handoff (D-087): a thread that wants a context while its program holds others asks
//! its program's threads (they are poked): one that is WAITING in its context parks
//! (`claim`), and the context stays in the program for the thread that asked, without
//! waiting for a tick and without going through the queue. Any context a program's
//! thread gives back while another of its threads wants one stays in the program.

use std::collections::{HashMap, VecDeque};
use std::os::fd::RawFd;
use std::sync::atomic::AtomicUsize;
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

/// Programs that may wait for their first context at once.
const MAX_QUEUE: usize = 64;
/// How often a thread waiting for a context checks the turns and reservations.
const POLL: Duration = Duration::from_millis(10);
/// How often it checks that its client is still there.
const GONE_POLL: Duration = Duration::from_millis(100);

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
}

struct St {
    ctx: Vec<Ctx>,
    progs: HashMap<u64, Prog>,
    /// programs waiting for contexts, the oldest first
    queue: VecDeque<u64>,
    next: u64,
    /// programs that hold memory (they got a context once)
    alive: usize,
}

pub struct Sched {
    st: Mutex<St>,
    cv: Condvar,
    max_alive: usize,
    /// programs holding a memory buffer of their own (D-070): one that finds none
    /// waits while any does
    pub with_mem: AtomicUsize,
    /// wake the thread that drives a context (`Wpu::poke`)
    poke: Box<dyn Fn(u32) + Send + Sync>,
    slice: Duration,
    tick: Duration,
}

/// Contexts `p` should be given now: one for each thread that waits for one, and,
/// while any does, one for each active thread without one (at most `nctx` in all).
fn need(p: &Prog, nctx: usize) -> usize {
    if p.want == 0 || p.releasing {
        return 0;
    }
    p.want.max(p.active.min(nctx).saturating_sub(p.held)).saturating_sub(p.reserved)
}

fn trace() -> bool {
    crate::wpu::trace()
}

impl Sched {
    pub fn new(nctx: u32, max_alive: usize, poke: Box<dyn Fn(u32) + Send + Sync>) -> Sched {
        Sched::with_times(nctx, max_alive, poke, crate::wpu::SLICE, crate::wpu::TICK)
    }

    fn with_times(nctx: u32, max_alive: usize, poke: Box<dyn Fn(u32) + Send + Sync>, slice: Duration,
                  tick: Duration) -> Sched {
        Sched {
            st: Mutex::new(St { ctx: vec![Ctx::Free; nctx as usize], progs: HashMap::new(), queue: VecDeque::new(),
                                next: 1, alive: 0 }),
            cv: Condvar::new(), max_alive, with_mem: Default::default(), poke, slice, tick,
        }
    }

    fn lock(&self) -> MutexGuard<'_, St> {
        self.st.lock().unwrap()
    }

    /// A new program (not live until it gets a context); its threads count themselves
    /// active (`active`).
    pub fn register(&self) -> u64 {
        let mut g = self.lock();
        let id = g.next;
        g.next += 1;
        g.progs.insert(id, Prog { new: true, ..Prog::default() });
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
        let new = g.progs.get(&id).is_some_and(|p| p.new);
        if new && g.queue.iter().filter(|q| g.progs.get(q).is_some_and(|p| p.new)).count() >= MAX_QUEUE {
            return Err(format!("{MAX_QUEUE} programs are already waiting for a context"));
        }
        let Some(p) = g.progs.get_mut(&id) else { return Err("not a registered program".into()) };
        p.want += 1;
        let (mut checked, mut again) = (Instant::now(), false);
        let r = loop {
            if let Some(c) = self.pick(&mut g, id) {
                break Some(c);
            }
            if !g.queue.contains(&id) {
                g.queue.push_back(id);
            }
            self.maintain(&mut g);
            if let Some(c) = self.pick(&mut g, id) {
                break Some(c);
            }
            self.ask_handoff(&mut g, id, again);
            let w = self.cv.wait_timeout(g, POLL).unwrap();
            g = w.0;
            // a handoff nobody claimed within POLL (no thread of it was WAITING
            // then): asked again, since a thread that starts to wait is not woken
            again = w.1.timed_out();
            if checked.elapsed() >= GONE_POLL {
                drop(g);
                let gone = sock.is_some_and(crate::daemon::peer_gone) || stop();
                g = self.lock();
                if gone {
                    break None;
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
        Ok(r)
    }

    /// A context reserved for `id`, now held.
    fn pick(&self, g: &mut St, id: u64) -> Option<u32> {
        let p = g.progs.get_mut(&id)?;
        if p.releasing || p.reserved == 0 {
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

    /// While the programs that wait need more contexts than are free or on their way
    /// back, end the turn of the program whose turn began first, if it is over and
    /// others than it wait. True: a turn ended.
    fn turns(&self, g: &mut St) -> bool {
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

    /// Turns `id` was asked to end.
    pub fn turns_of(&self, id: u64) -> u64 {
        self.lock().progs.get(&id).map_or(0, |p| p.turns)
    }

    /// Program `id` ended (its threads hold no context). `idle` runs, the lock held,
    /// if no program is live now (none can become live meanwhile).
    pub fn leave(&self, id: u64, idle: impl FnOnce()) {
        let mut g = self.lock();
        if let Some(p) = g.progs.remove(&id)
            && !p.new {
            g.alive -= 1;
        }
        for x in g.ctx.iter_mut() {
            if matches!(*x, Ctx::Reserved { prog, .. } | Ctx::Held { prog } if prog == id) {
                *x = Ctx::Free;
            }
        }
        g.queue.retain(|&q| q != id);
        if g.alive == 0 {
            idle();
        }
        self.maintain(&mut g);
        drop(g);
        self.cv.notify_all();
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
        let pokes = Arc::new(AtomicU32::new(0));
        let p = pokes.clone();
        let s = Sched::with_times(nctx, 16, Box::new(move |c| {
            p.fetch_or(1 << c, Ordering::SeqCst);
        }), SLICE, TICK);
        (Arc::new(s), pokes)
    }

    fn take(s: &Sched, id: u64) -> u32 {
        s.take(id, None, &|| false).unwrap().unwrap()
    }

    /// A program takes free contexts at once, one per thread; given back, they go to
    /// the next program.
    #[test]
    fn free_contexts_in_order() {
        let (s, _) = sched(2);
        let a = s.register();
        s.active(a, true);
        s.active(a, true);
        let (c0, c1) = (take(&s, a), take(&s, a));
        assert_ne!(c0, c1);
        let b = s.register();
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
        let (s, pokes) = sched(2);
        let (a, b) = (s.register(), s.register());
        for _ in 0..3 {
            s.active(a, true);
        }
        s.active(b, true);
        let (c0, c1) = (take(&s, a), take(&s, a));
        let s2 = s.clone();
        let hb = std::thread::spawn(move || s2.take(b, None, &|| false).unwrap());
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
        std::thread::sleep(SLICE);
        let t0 = Instant::now();
        while !s.releasing(a) {
            assert!(t0.elapsed() < Duration::from_secs(1));
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(s.turns_of(a) == 1);
        s.give_back(a, c0);
        s.give_back(a, c1);
        assert!(hb.join().unwrap().is_some());
    }

    /// A program comes back for as many contexts as it has active threads, though
    /// only one of them wants a context: they are reserved for it, and a reservation
    /// not taken goes back after a tick.
    #[test]
    fn gang_comes_back_whole() {
        let (s, _) = sched(4);
        let a = s.register();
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
        let b = s.register();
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
        let ids: Vec<u64> = (0..2).map(|_| s.register()).collect();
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
        let s = Arc::new(Sched::with_times(4, 1, pokes, SLICE, TICK));
        let a = s.register();
        let c = s.take(a, None, &|| false).unwrap().unwrap();
        let b = s.register();
        let s2 = s.clone();
        let h = std::thread::spawn(move || s2.take(b, None, &|| false).unwrap());
        std::thread::sleep(Duration::from_millis(30));
        assert!(!h.is_finished());
        s.give_back(a, c);
        s.leave(a, || {});
        assert!(h.join().unwrap().is_some());
    }
}
