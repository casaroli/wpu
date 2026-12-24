//! Standard input, output and error, the clocks and a sleep (R3 step C): a program that
//! panics if it has nothing to read. Built for wasm32-wasip3 with rustc alone.
use std::io::{BufRead, Write};
use std::time::{Duration, Instant, SystemTime};
fn main() {
    let t0 = Instant::now();
    let (mut n, mut w, mut h) = (0usize, 0usize, 0xcbf29ce484222325u64);
    for l in std::io::stdin().lock().lines() {
        let l = l.unwrap();
        n += 1;
        w += l.split_whitespace().count();
        for b in l.bytes() { h = (h ^ b as u64).wrapping_mul(0x100000001b3) }
    }
    let mut o = std::io::stdout().lock();
    for i in 0..200 { writeln!(o, "line {i} of some length to fill the buffer {h:016x}").unwrap() }
    eprintln!("err {n} {w}");
    std::thread::sleep(Duration::from_millis(20));
    assert!(t0.elapsed() >= Duration::from_millis(20));
    assert!(SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).unwrap().as_secs() > 1_700_000_000);
    let v: Vec<u64> = (0..5000).map(|i| i * i).collect();
    let mut m = std::collections::HashMap::new();
    for x in &v { *m.entry(x % 97).or_insert(0u32) += 1 }
    println!("{n} lines {w} words {} buckets", m.len());
    if n == 0 { panic!("nothing to read") }
}
