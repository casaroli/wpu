//! An ordinary Rust program, built unmodified for wasm32-wasip1: a sieve, a
//! HashMap, iterators, f64 math, formatting, environment and exit status.
use std::collections::HashMap;
use std::env;
use std::process::ExitCode;

fn sieve(n: usize) -> Vec<usize> {
    let mut is = vec![true; n + 1];
    is[0] = false;
    if n >= 1 {
        is[1] = false;
    }
    let mut i = 2;
    while i * i <= n {
        if is[i] {
            (i * i..=n).step_by(i).for_each(|j| is[j] = false);
        }
        i += 1;
    }
    (0..=n).filter(|&k| is[k]).collect()
}

fn main() -> ExitCode {
    let n: usize = env::args().nth(1).and_then(|s| s.parse().ok()).unwrap_or(10_000);
    let primes = sieve(n);
    let mut gaps: HashMap<usize, usize> = HashMap::new();
    for w in primes.windows(2) {
        *gaps.entry(w[1] - w[0]).or_default() += 1;
    }
    let mut g: Vec<_> = gaps.into_iter().collect();
    g.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
    let ratio = primes.len() as f64 / (n as f64 / (n as f64).ln());
    println!("{} primes up to {}, pi(n)/(n/ln n) = {:.4}", primes.len(), n, ratio);
    for (gap, count) in g.iter().take(5) {
        println!("  gap {:>3}: {:>5} times", gap, count);
    }
    let user = env::var("USER").unwrap_or_else(|_| "stranger".into());
    println!("hello, {user}, from Rust on the WPU");
    if primes.is_empty() { ExitCode::from(3) } else { ExitCode::SUCCESS }
}
