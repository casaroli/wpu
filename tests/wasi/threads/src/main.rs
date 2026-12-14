//! R2 test program: Rust std threads on WASI (wasm32-wasip1-threads).
//! Workers take work from a shared counter, send partial results over a channel,
//! update a Mutex<HashMap> and an AtomicU64; main checks every total.
//!   threads [T [N]]      T = 4 threads, N = 100000 items by default
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Barrier, Mutex};
use std::thread;

fn work(i: u64) -> u64 {
    let mut x = i;
    for _ in 0..16 {
        x = x.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
    }
    x >> 40
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let t: usize = args.get(1).and_then(|s| s.parse().ok()).unwrap_or(4);
    let n: u64 = args.get(2).and_then(|s| s.parse().ok()).unwrap_or(100_000);
    let next = Arc::new(AtomicUsize::new(0));
    let sum = Arc::new(AtomicU64::new(0));
    let buckets = Arc::new(Mutex::new(HashMap::<u64, u64>::new()));
    let barrier = Arc::new(Barrier::new(t));
    let (tx, rx) = mpsc::channel();
    let handles: Vec<_> = (0..t)
        .map(|_| {
            let (next, sum, buckets, barrier, tx) =
                (next.clone(), sum.clone(), buckets.clone(), barrier.clone(), tx.clone());
            thread::spawn(move || {
                barrier.wait();
                let mut mine = 0u64;
                loop {
                    let i = next.fetch_add(1, Ordering::Relaxed) as u64;
                    if i >= n {
                        break;
                    }
                    let w = work(i);
                    sum.fetch_add(w, Ordering::Relaxed);
                    *buckets.lock().unwrap().entry(w % 8).or_insert(0) += 1;
                    mine += 1;
                }
                tx.send(mine).unwrap();
            })
        })
        .collect();
    drop(tx);
    let by_workers: u64 = rx.iter().sum();
    for h in handles {
        h.join().unwrap();
    }
    let expect: u64 = (0..n).map(work).sum();
    let counted: u64 = buckets.lock().unwrap().values().sum();
    let ok = sum.load(Ordering::Relaxed) == expect && by_workers == n && counted == n;
    println!(
        "{t} threads, {n} items: sum {}, {}",
        sum.load(Ordering::Relaxed),
        if ok { "correct" } else { "WRONG" }
    );
    std::process::exit(if ok { 0 } else { 1 });
}
