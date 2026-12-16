//! R2 measurements (docs/r2.md §9, D-081's candidate rule): threaded Rust that uses
//! compare-exchange in other ways than a mutex. stdout does not depend on scheduling.
//!
//!   rayonbench sum  T N   rayon: sum of work(i) over 0..N in a pool of T threads
//!   rayonbench sort T N   rayon: parallel sort of N pseudo-random numbers
//!   rayonbench rw   T N   T threads read N items under a std RwLock, writing every 16th
//!   rayonbench spin T N   T threads take N items one at a time under a spinlock that
//!                         spins on loads (test-and-test-and-set, as many crates do)
//!   rayonbench cas  T N   T threads add N times in all to counters that start at 0,
//!                         with compare-exchange loops (try_update), 64 counters
//!   rayonbench greedy _ N two threads compute N items each; one also takes a fresh word
//!                         from 0 by compare-exchange every item, as a lock it never gives
//!                         back. stderr: how far it got when the other one ended (a fair
//!                         core shares the core equally whatever a thread's atomics)
use rayon::prelude::*;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering::*};
use std::sync::{Arc, RwLock};

/// A test-and-test-and-set spinlock: compare-exchange, then spin on loads.
struct Spin(AtomicBool);
impl Spin {
    fn lock(&self) {
        while self.0.compare_exchange_weak(false, true, Acquire, Relaxed).is_err() {
            while self.0.load(Relaxed) {
                std::hint::spin_loop();
            }
        }
    }
    fn unlock(&self) {
        self.0.store(false, Release);
    }
}

fn work(i: u64) -> u64 {
    let mut x = i;
    for _ in 0..16 {
        x = x.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
    }
    x >> 40
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let mode = a.get(1).map(String::as_str).unwrap_or("");
    let t: usize = a.get(2).and_then(|s| s.parse().ok()).unwrap_or(4);
    let n: u64 = a.get(3).and_then(|s| s.parse().ok()).unwrap_or(100_000);
    let expect: u64 = (0..n).map(work).sum();
    match mode {
        "sum" | "sort" => {
            let pool = rayon::ThreadPoolBuilder::new().num_threads(t).build().unwrap();
            if mode == "sum" {
                let s: u64 = pool.install(|| (0..n).into_par_iter().map(work).sum());
                println!("sum {t} threads, {n} items: {}", if s == expect { "correct" } else { "WRONG" });
            } else {
                let mut v: Vec<u64> = (0..n).map(work).collect();
                pool.install(|| v.par_sort_unstable());
                let ok = v.windows(2).all(|w| w[0] <= w[1]) && v.iter().sum::<u64>() == expect;
                println!("sort {t} threads, {n} items: {}", if ok { "correct" } else { "WRONG" });
            }
        }
        "rw" => {
            let table = Arc::new(RwLock::new((0..64).map(work).collect::<Vec<u64>>()));
            let next = Arc::new(AtomicU64::new(0));
            let sum = Arc::new(AtomicU64::new(0));
            let hs: Vec<_> = (0..t)
                .map(|_| {
                    let (table, next, sum) = (table.clone(), next.clone(), sum.clone());
                    std::thread::spawn(move || loop {
                        let i = next.fetch_add(1, Relaxed);
                        if i >= n {
                            break;
                        }
                        if i % 16 == 0 {
                            let mut w = table.write().unwrap();
                            let k = (i / 16 % 64) as usize;
                            w[k] = w[k].wrapping_add(0);   // a write that keeps the values
                        }
                        let v = table.read().unwrap()[(i % 64) as usize];
                        sum.fetch_add(v ^ work(i) ^ v, Relaxed);
                    })
                })
                .collect();
            hs.into_iter().for_each(|h| h.join().unwrap());
            let ok = sum.load(Relaxed) == expect;
            println!("rw {t} threads, {n} items: {}", if ok { "correct" } else { "WRONG" });
        }
        "spin" => {
            let lock = Arc::new(Spin(AtomicBool::new(false)));
            let next = Arc::new(AtomicU64::new(0));
            let sum = Arc::new(AtomicU64::new(0));
            let hs: Vec<_> = (0..t)
                .map(|_| {
                    let (lock, next, sum) = (lock.clone(), next.clone(), sum.clone());
                    std::thread::spawn(move || loop {
                        lock.lock();
                        let i = next.load(Relaxed);
                        next.store(i + 1, Relaxed);
                        lock.unlock();
                        if i >= n {
                            break;
                        }
                        sum.fetch_add(work(i), Relaxed);
                    })
                })
                .collect();
            hs.into_iter().for_each(|h| h.join().unwrap());
            let ok = sum.load(Relaxed) == expect;
            println!("spin {t} threads, {n} items: {}", if ok { "correct" } else { "WRONG" });
        }
        "cas" => {
            let ctr: Arc<Vec<AtomicU32>> = Arc::new((0..64).map(|_| AtomicU32::new(0)).collect());
            let hs: Vec<_> = (0..t as u64)
                .map(|k| {
                    let ctr = ctr.clone();
                    std::thread::spawn(move || {
                        let mut i = k;
                        while i < n {
                            let c = &ctr[(work(i) % 64) as usize];
                            c.try_update(Relaxed, Relaxed, |v| Some(v + 1)).unwrap();
                            i += t as u64;
                        }
                    })
                })
                .collect();
            hs.into_iter().for_each(|h| h.join().unwrap());
            let total: u64 = ctr.iter().map(|c| c.load(Relaxed) as u64).sum();
            println!("cas {t} threads, {n} items: {}", if total == n { "correct" } else { "WRONG" });
        }
        "greedy" => {
            let words: Arc<Vec<AtomicU32>> = Arc::new((0..n).map(|_| AtomicU32::new(0)).collect());
            let done = Arc::new(AtomicU64::new(0));
            let (w, d) = (words.clone(), done.clone());
            let greedy = std::thread::spawn(move || {
                let mut s = 0u64;
                for i in 0..n {
                    let taken = w[i as usize].compare_exchange(0, 1, Acquire, Relaxed).is_ok();
                    s = s.wrapping_add(work(i) * taken as u64);
                    d.store(i + 1, Relaxed);
                }
                s
            });
            let d = done.clone();
            let plain = std::thread::spawn(move || {
                let mut s = 0u64;
                for i in 0..n {
                    s = std::hint::black_box(s.wrapping_add(work(i)));
                }
                (s, d.load(Relaxed))
            });
            let sg = greedy.join().unwrap();
            let (sp, at) = plain.join().unwrap();
            let ok = sg == expect && sp == expect;
            println!("greedy 2 threads, {n} items: {}", if ok { "correct" } else { "WRONG" });
            eprintln!("greedy: when the plain thread ended, the greedy one had done {at} of {n}");
        }
        _ => {
            eprintln!("usage: rayonbench sum|sort|rw|spin|cas|greedy T N");
            std::process::exit(2);
        }
    }
}
