//! One user's programs at a time on all cores (`--isolate users`, D-113, r4.md §8).
//!
//! The cores share the memory, so a program can tell from the time its misses take whether
//! another core uses it. Here the slots of all cores start on the same cycle, and in each of them
//! every core runs programs of one user, or nothing.
//!
//! - The grid: the cores count the same clock from the same reset, so where their slots
//!   start can be compared to the cycle. One that is off gets one slot of another length
//!   (`align`). After that the grids stay together: every slot is as long as every other.
//! - The round: each user has as many slots in it as it has programs on the core where it has
//!   the most (`round`). A core where it has fewer runs them again; one where it has none
//!   runs nobody.
//! - A change: the cores' tables cannot be written at one moment, so while they differ
//!   only core 0 has programs in its table. The other cores' slots are nobody's until it is
//!   known which entry each will read next (`write`). If a slot starts meanwhile, a core
//!   does nothing for that slot; two users' programs never run at once.

use std::sync::{Arc, Mutex};

use crate::sched::HwSlots;

/// Slots in a round at most (the core's table).
pub const ROUND: usize = 16;

/// What a core says of its slots: whether the slot's run window is open, the slot's
/// index in the table, its domain, and CYCLES at its start and now.
#[derive(Clone, Copy, PartialEq, Debug)]
pub struct Look {
    pub runs: bool,
    pub idx: usize,
    pub dom: u8,
    pub at: u64,
    pub now: u64,
}

/// A core's slot registers (`Wpu`; the tests have a model of them).
pub trait Slots: Send + Sync {
    /// Slots of `len` cycles from the next one on.
    fn set_len(&self, len: u32);
    /// Rounds of `n` slots from the next one on.
    fn set_n(&self, n: usize);
    /// The table's 16 entries, a domain each (0: nobody). Written in more than one piece.
    fn set_table(&self, t: &[u8; ROUND]);
    fn look(&self) -> Look;
    /// `live` programs share the notify filter.
    fn live(&self, live: usize);
}

/// The round for `rings`, each core's programs (domain, user) in the order of their
/// turns: for each core a domain per slot. `users`: the order of the users, kept from round to
/// round; new ones come last.
fn round(rings: &[Vec<(u8, u64)>], users: &mut Vec<u64>) -> Vec<Vec<u8>> {
    let has = |u: u64| rings.iter().flatten().any(|p| p.1 == u);
    users.retain(|&u| has(u));
    for &(_, u) in rings.iter().flatten() {
        if !users.contains(&u) {
            users.push(u);
        }
    }
    let mut out = vec![Vec::new(); rings.len()];
    for &u in users.iter() {
        let of: Vec<Vec<u8>> = rings.iter().map(|r| r.iter().filter(|p| p.1 == u).map(|p| p.0).collect()).collect();
        let most = of.iter().map(|d| d.len()).max().unwrap_or(0);
        for (o, d) in out.iter_mut().zip(&of) {
            o.extend((0..most).map(|i| if d.is_empty() { 0 } else { d[i % d.len()] }));
        }
    }
    if out.iter().any(|o| o.is_empty()) {
        out.iter_mut().for_each(|o| o.push(0));
    }
    out
}

struct St {
    /// each core's programs (domain, user) in the order of their turns
    rings: Vec<Vec<(u8, u64)>>,
    users: Vec<u64>,
    /// what is in each core's table (its first entries, a round)
    tables: Vec<Vec<u8>>,
}

pub struct InStep {
    cores: Vec<Arc<dyn Slots>>,
    st: Mutex<St>,
}

impl InStep {
    /// For `cores` whose slots are on, `len` cycles each, all nobody's: brings their grids
    /// together.
    pub fn new(cores: Vec<Arc<dyn Slots>>, len: u32) -> Result<Arc<InStep>, String> {
        for k in 1..cores.len() {
            same_clock(&*cores[0], &*cores[k]).map_err(|e| format!("core {k}: {e}"))?;
            align(&*cores[0], &*cores[k], len).map_err(|e| format!("core {k}: {e}"))?;
        }
        let n = cores.len();
        Ok(Arc::new(InStep { cores, st: Mutex::new(St { rings: vec![Vec::new(); n], users: Vec::new(),
                                                        tables: vec![vec![0]; n] }) }))
    }

    /// Core `core`'s programs are `ring` now.
    fn ring(&self, core: usize, ring: &[(u8, u64)]) {
        let mut g = self.st.lock().unwrap();
        let g = &mut *g;
        g.rings[core] = ring.to_vec();
        self.cores[core].live(ring.len());
        let tables = round(&g.rings, &mut g.users);
        self.write(&mut g.tables, tables);
    }

    fn write(&self, old: &mut Vec<Vec<u8>>, new: Vec<Vec<u8>>) {
        let n = new[0].len();
        assert!(n <= ROUND, "a round of {n} slots");
        let full = |t: &[u8]| {
            let mut a = [0u8; ROUND];
            a[..t.len()].copy_from_slice(t);
            a
        };
        let (first, others) = self.cores.split_first().unwrap();
        // from their next slot on the others run nobody
        for c in others {
            c.set_table(&[0; ROUND]);
        }
        // so core 0 may start a slot anywhere in here
        first.set_n(n);
        first.set_table(&full(&new[0]));
        old[0] = new[0].clone();
        for (k, c) in others.iter().enumerate() {
            c.set_n(n);
            // the entries that core 0 and this one read next, seen in one and the same slot; from there
            // on they go round together
            let (a, b) = loop {
                let a = first.look();
                let b = c.look();
                // (a look is several reads: a slot may start between them)
                let a2 = first.look();
                if a.runs && b.runs && a2.runs && (a2.idx, a2.at) == (a.idx, a.at) && b.at == a.at {
                    break (a.idx, b.idx);
                }
                std::hint::spin_loop();
            };
            let next = |i: usize| if i + 1 >= n { 0 } else { i + 1 };
            let ahead = (next(a) + n - next(b)) % n;
            let t: Vec<u8> = (0..n).map(|j| new[k + 1][(j + ahead) % n]).collect();
            c.set_table(&full(&t));
            old[k + 1] = t;
        }
    }

    /// The domain of core `core`'s next slot that is somebody's.
    fn next(&self, core: usize) -> Option<u8> {
        let g = self.st.lock().unwrap();
        let (t, i) = (&g.tables[core], self.cores[core].look().idx);
        (1..=t.len()).map(|k| t[(i + k) % t.len()]).find(|&d| d != 0)
    }
}

/// Do both count the same cycles? Read one between two reads of the other.
fn same_clock(a: &dyn Slots, b: &dyn Slots) -> Result<(), String> {
    for _ in 0..8 {
        let (x, y, z) = (a.look().now, b.look().now, a.look().now);
        if !(x <= y && y <= z) {
            return Err(format!("its cycle count {y} is not between core 0's {x} and {z}: the slots cannot go in step"));
        }
    }
    Ok(())
}

/// Bring `b`'s grid to `a`'s: one slot of `b` is as much longer or shorter as it is off.
fn align(a: &dyn Slots, b: &dyn Slots, len: u32) -> Result<(), String> {
    let l = len as i64;
    // (a look may fall between the two halves of a change of slot: only a slot that runs counts)
    let at = |s: &dyn Slots| loop {
        let x = s.look();
        if x.runs {
            break x.at;
        }
        std::thread::sleep(std::time::Duration::from_micros(20));
    };
    let next = |s: &dyn Slots, was: u64| loop {
        let x = at(s);
        if x != was {
            break x;
        }
        std::thread::sleep(std::time::Duration::from_micros(200));
    };
    for _ in 0..20 {
        // how much later than a's slots b's start, from half a slot before to half after
        let (x, y) = (at(a) as i64, at(b) as i64);
        let late = (y - x + l / 2).rem_euclid(l) - l / 2;
        if late == 0 {
            return Ok(());
        }
        let s = at(b);
        b.set_len((l - late) as u32);
        let s = next(b, s);                 // (the slot with that length)
        b.set_len(len);
        next(b, s);
    }
    Err("its slots do not come into step with core 0's".into())
}

/// One core's slots among them, for its scheduler.
pub struct Member(pub Arc<InStep>, pub usize);

impl HwSlots for Member {
    fn sched(&self, progs: &[(u8, u64)]) {
        self.0.ring(self.1, progs);
    }
    fn now(&self) -> (u8, bool, u64, u64) {
        let x = self.0.cores[self.1].look();
        (x.dom, x.runs, x.at, x.now)
    }
    fn next(&self) -> Option<u8> {
        self.0.next(self.1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const LEN: u32 = 1000;
    const PAD: u64 = 100;

    /// The slot registers of a few cores as the RTL has them: time goes on by a few cycles with
    /// every access, whichever core it goes to.
    struct Model {
        now: u64,
        /// cycles an access takes: 1 to `slow`
        slow: u64,
        rnd: u64,
        c: Vec<Core>,
        /// domain d of core k is user `user[k][d]`'s; checked every cycle
        user: Vec<[u64; 16]>,
        clash: Vec<String>,
        /// cycles in which core k ran domain d
        ran: Vec<[u64; 16]>,
    }

    struct Core { len_r: u32, len: u32, n: usize, table: [u8; ROUND], idx: usize, dom: u8, at: u64 }

    impl Model {
        fn new(offs: &[u64], slow: u64, seed: u64) -> Arc<Mutex<Model>> {
            let c = offs.iter().map(|&o| Core { len_r: LEN, len: LEN, n: 1, table: [0; ROUND], idx: 0, dom: 0, at: o });
            Arc::new(Mutex::new(Model { now: 5000, slow, rnd: seed | 1, c: c.collect(), clash: Vec::new(),
                                        user: vec![[0; 16]; offs.len()], ran: vec![[0; 16]; offs.len()] }))
        }
        fn step(&mut self) {
            self.now += 1;
            for c in &mut self.c {
                while self.now >= c.at + c.len as u64 {
                    c.at += c.len as u64;
                    c.len = c.len_r;
                    c.idx = if c.idx + 1 >= c.n { 0 } else { c.idx + 1 };
                    c.dom = c.table[c.idx];
                }
            }
            let mut who = None;
            for (k, c) in self.c.iter().enumerate() {
                if c.dom != 0 && self.now < c.at + c.len as u64 - PAD {
                    self.ran[k][c.dom as usize] += 1;
                    let u = self.user[k][c.dom as usize];
                    if who.is_some_and(|w| w != u) {
                        self.clash.push(format!("cycle {}: users {who:?} and {u}", self.now));
                    }
                    who = Some(u);
                }
            }
        }
        fn access(&mut self) {
            self.rnd ^= self.rnd << 13;
            self.rnd ^= self.rnd >> 7;
            self.rnd ^= self.rnd << 17;
            // (now and then the daemon does not run for a while)
            let n = if self.rnd % 97 == 0 { self.rnd / 97 % 2500 } else { 1 + self.rnd % self.slow };
            (0..n).for_each(|_| self.step());
        }
    }

    struct Regs(Arc<Mutex<Model>>, usize);

    impl Regs {
        fn set(&self, f: impl FnOnce(&mut Core)) {
            let mut m = self.0.lock().unwrap();
            m.access();
            f(&mut m.c[self.1]);
        }
    }

    impl Slots for Regs {
        fn set_len(&self, len: u32) {
            self.set(|c| c.len_r = len);
        }
        fn set_n(&self, n: usize) {
            self.set(|c| c.n = n);
        }
        fn set_table(&self, t: &[u8; ROUND]) {
            self.set(|c| c.table[..8].copy_from_slice(&t[..8]));
            self.set(|c| c.table[8..].copy_from_slice(&t[8..]));
        }
        fn look(&self) -> Look {
            let mut m = self.0.lock().unwrap();
            m.access();
            let (now, c) = (m.now, &m.c[self.1]);
            let (runs, idx, dom) = (now < c.at + c.len as u64 - PAD, c.idx, c.dom);
            m.access();
            let at = m.c[self.1].at;
            m.access();
            Look { runs, idx, dom, at, now: m.now }
        }
        fn live(&self, _: usize) {}
    }

    fn cores(m: &Arc<Mutex<Model>>, n: usize) -> Vec<Arc<dyn Slots>> {
        (0..n).map(|k| Arc::new(Regs(m.clone(), k)) as Arc<dyn Slots>).collect()
    }

    #[test]
    fn rounds() {
        // user 7 has two programs on core 0 and one on core 1, user 8 one on core 1, user 9 one on each
        let mut users = Vec::new();
        let r = round(&[vec![(1, 7), (2, 9), (3, 7)], vec![(1, 8), (2, 7), (3, 9)]], &mut users);
        assert_eq!(users, [7, 9, 8]);
        assert_eq!(r, [vec![1, 3, 2, 0], vec![2, 2, 3, 1]]);
        // user 7 leaves: the others keep their order
        assert_eq!(round(&[vec![(2, 9)], vec![(1, 8), (3, 9)]], &mut users), [vec![2, 0], vec![3, 1]]);
        assert_eq!(round(&[vec![], vec![]], &mut users), [vec![0], vec![0]]);
        assert!(users.is_empty());
    }

    #[test]
    fn grids_come_together() {
        for (i, off) in [0, 1, 37, 499, 500, 501, 940, 999].into_iter().enumerate() {
            let m = Model::new(&[0, off], 20, 77 + i as u64);
            InStep::new(cores(&m, 2), LEN).unwrap();
            let g = m.lock().unwrap();
            assert_eq!(g.c[0].at % LEN as u64, g.c[1].at % LEN as u64, "off by {off}");
            assert_eq!(g.c[1].len_r, LEN);
        }
    }

    /// Programs come and go at any moment, on two and three cores: never do two users' programs
    /// run in one cycle, and each program gets its slots.
    #[test]
    fn never_two_users() {
        for seed in 1..=60u64 {
            let ncores = 2 + (seed % 2) as usize;
            let m = Model::new(&vec![0; ncores], 1 + seed % 30, seed * 7919);
            let s = InStep::new(cores(&m, ncores), LEN).unwrap();
            let mut r = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
            let mut rnd = |n: u64| {
                r ^= r << 13;
                r ^= r >> 7;
                r ^= r << 17;
                r % n
            };
            let mut rings: Vec<Vec<(u8, u64)>> = vec![Vec::new(); ncores];
            for _ in 0..150 {
                let k = rnd(ncores as u64) as usize;
                if rings[k].len() < 5 && (rings[k].is_empty() || rnd(2) == 0) {
                    // (as `Sched::join`: a free domain, not the one of the slot now)
                    let now = s.cores[k].look().dom;
                    let d = (1..=15u8).find(|d| *d != now && !rings[k].iter().any(|p| p.0 == *d)).unwrap();
                    let u = 100 + rnd(4);
                    m.lock().unwrap().user[k][d as usize] = u;
                    rings[k].push((d, u));
                } else {
                    let i = rnd(rings[k].len() as u64) as usize;
                    rings[k].remove(i);
                }
                s.ring(k, &rings[k]);
                let n = rnd(3000);
                (0..n).for_each(|_| m.lock().unwrap().step());
            }
            // left alone, every program runs in every round
            let mut g = m.lock().unwrap();
            assert!(g.clash.is_empty(), "seed {seed}: {} of them, first {}", g.clash.len(), g.clash[0]);
            (0..LEN).for_each(|_| g.step());
            g.ran = vec![[0; 16]; ncores];
            (0..ROUND as u32 * LEN).for_each(|_| g.step());
            for (k, ring) in rings.iter().enumerate() {
                for (d, _) in ring {
                    assert!(g.ran[k][*d as usize] >= LEN as u64 - PAD, "seed {seed}: core {k} domain {d} never ran");
                }
            }
            assert!(g.clash.is_empty());
        }
    }
}
