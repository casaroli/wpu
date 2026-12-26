//! wpu-mgr: the native manager of the WPU (R1, D-065, D-066).
//!
//! Every tenant's WASI runs in its own worker process, sandboxed by the kernel on the
//! board (`worker.rs`); `--inproc` runs it inside the manager instead (for comparison).
//!
//!   wpu-mgr [--sim HOST:PORT] [--inproc] info
//!   wpu-mgr [--sim HOST:PORT] run [--env K=V]... [--stdin FILE] [--pages N] [--fuel N]
//!           [--ctx N] [--stats] [--fixed] [--dir HOST[::GUEST]]... [--dir-ro HOST[::GUEST]]...
//!           PROG.wpu [ARGS...]
//!           (--fixed: the demo's fixed clock and random bytes, to compare with the model)
//!   wpu-mgr [--sim HOST:PORT] demo [--quick] DIR   the R1 demo: seven tenants at once
//!           (--quick: smaller runs, for the simulation)
//!   wpu-mgr [--sim HOST:PORT] bench DIR     host-call cost (isum, fsum, writes)
//!   wpu-mgr [--sim HOST:PORT] daemon [--socket PATH] [--spin-us N] [--no-irq] [--contexts N]
//!           wpu-mgrd (D-069): owns the WPU; programs connect to it (daemon.rs)
//!   wpu-mgr exec [--pages N] [--threads N] [--one-core] [--stats] PROG.wasm [ARGS...]   (also as `wpu-run`)
//!           run a program through the daemon, serving its WASI here (client.rs)
//!
//! Programs are images converted offline by the Python converter (tools/wpu_convert.py).
//! On the board (the default) the bitstream must be loaded first; the manager maps
//! the WPU's registers through /dev/mem and allocates linear memory from zocl, so it
//! runs as root.

mod broker;
mod canon;
mod client;
mod compose;
mod daemon;
mod fs;
mod guest;
mod image;
mod irq;
mod mark;
mod mbox;
mod regs;
mod sched;
mod sha256;
mod signal;
mod step;
mod threads;
mod transport;
mod wasi;
mod wasi2;
mod wasi3;
mod worker;
mod wpu;

use std::io::Read;
use std::process::{ExitCode, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::Instant;

use image::Image;
use transport::Transport;
use wasi::Wasi;
use wpu::{Host, HostResult, Limits, Mem, Outcome, Program, Wpu};

/// WASI inside the manager instead of in workers
static INPROC: AtomicBool = AtomicBool::new(false);
/// talking to the simulation: workers run without the sandbox and reach memory
/// through the broker
static SIM: AtomicBool = AtomicBool::new(false);

const WPU_PHYS: u64 = 0xA000_0000; // the first core's AXI-Lite window (build.tcl); the next one follows it
const WPU_SPAN: usize = 0x1000_0000; // the whole window: registers, pools, linear memory
const MEM_BYTES: usize = 128 << 20; // at most; the core's window and free CMA decide (D-069)

fn open(sim: &Option<String>) -> Result<Arc<Wpu>, String> {
    let t: Arc<dyn Transport> = match sim {
        Some(a) => Arc::new(transport::Sim::connect(a.split(',').next().unwrap_or(a))?),
        #[cfg(target_os = "linux")]
        None => Arc::new(transport::board::Board::open(WPU_PHYS, WPU_SPAN, MEM_BYTES, None)?),
        #[cfg(not(target_os = "linux"))]
        None => return Err("no board transport on this system; use --sim".into()),
    };
    Ok(Arc::new(Wpu::open(t)?))
}

/// Every core of the build (R4 step C): the first one says how many there are. `--sim`:
/// an address for each, with commas between. Their programs' memory is in common, if
/// each program has a buffer of its own (D-070).
fn open_all(sim: &Option<String>) -> Result<Vec<Arc<Wpu>>, String> {
    let cores = |t: &dyn Transport| 1 + (t.read(regs::REG | regs::g::FEATURES) >> 4 & 15);
    let mut ts: Vec<Arc<dyn Transport>> = Vec::new();
    match sim {
        Some(a) => {
            let first = transport::Sim::connect(a.split(',').next().unwrap_or(a))?;
            let (n, window) = (cores(&first), first.ddr_window().1);
            if n == 1 {
                ts.push(Arc::new(first));
            } else {
                let code = 1u64 << first.read(regs::REG | regs::g::CODE_MAX).max(1).ilog2();
                let pool = transport::SimPool::new(window, n, code);
                ts.push(Arc::new(first.with_pool(pool.clone(), 0, code)));
                for k in 1..n {
                    let a = a.split(',').nth(k as usize).ok_or(format!("--sim: no address for core {k}"))?;
                    ts.push(Arc::new(transport::Sim::connect(a)?.with_pool(pool.clone(), k, code)));
                }
            }
        }
        #[cfg(target_os = "linux")]
        None => {
            let first = transport::board::Board::open(WPU_PHYS, WPU_SPAN, MEM_BYTES, None)?;
            let (n, mem) = (cores(&first), first.memory());
            ts.push(Arc::new(first));
            for k in 1..n as u64 {
                ts.push(Arc::new(transport::board::Board::open(WPU_PHYS + k * WPU_SPAN as u64, WPU_SPAN, MEM_BYTES,
                                                               Some(mem.clone()))?));
            }
        }
        #[cfg(not(target_os = "linux"))]
        None => return Err("no board transport on this system; use --sim".into()),
    }
    let mut all: Vec<Arc<Wpu>> = Vec::new();
    for (k, t) in ts.into_iter().enumerate() {
        let mut w = Wpu::open(t)?;
        w.beside(k as u32, all.first());
        all.push(Arc::new(w));
    }
    Ok(all)
}

fn load_image(path: &str) -> Result<Image, String> {
    let b = std::fs::read(path).map_err(|e| format!("{path}: {e}"))?;
    Image::parse(&b).map_err(|e| format!("{path}: {e}"))
}

fn sink_stdout() -> wasi::Sink {
    Box::new(|b: &[u8]| {
        use std::io::Write;
        let mut o = std::io::stdout().lock();
        let _ = o.write_all(b);
        let _ = o.flush();
    })
}

fn sink_stderr() -> wasi::Sink {
    Box::new(|b: &[u8]| {
        use std::io::Write;
        let _ = std::io::stderr().write_all(b);
    })
}

// ----------------------------------------------------------------------- tenants
/// Where a tenant's output goes.
enum Out {
    Inherit,
    Discard,
    /// stdout and stderr, in order, into one buffer
    Capture(Arc<Mutex<Vec<u8>>>),
}

/// The WASI side of one tenant.
enum Hosted {
    InProc(Wasi),
    Worker(broker::WorkerHost, Option<JoinHandle<()>>),
}

impl Host for Hosted {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        match self {
            Hosted::InProc(w) => w.call(idx, args, mem),
            Hosted::Worker(h, _) => h.call(idx, args, mem),
        }
    }
    fn resume(&mut self, at: &[u64], mem: &mut Mem) -> HostResult {
        match self {
            Hosted::InProc(w) => w.resume(at, mem),
            Hosted::Worker(h, _) => h.resume(at, mem),
        }
    }
}

impl Hosted {
    /// End the worker and wait until its output is collected.
    fn finish(self) {
        if let Hosted::Worker(h, r) = self {
            drop(h);
            if let Some(r) = r {
                let _ = r.join();
            }
        }
    }
    fn memops(&self) -> u64 {
        if let Hosted::Worker(h, _) = self { h.memops } else { 0 }
    }
}

struct Spec {
    args: Vec<String>,
    env: Vec<(String, String)>,
    stdin: Vec<u8>,
    fixed: bool,
    /// preopened directories: (guest name, host path, read-only)
    dirs: Vec<(String, String, bool)>,
}

fn capture(b: &Arc<Mutex<Vec<u8>>>) -> wasi::Sink {
    let b = b.clone();
    Box::new(move |x: &[u8]| b.lock().unwrap().extend_from_slice(x))
}

/// Load `img` into context `ctx`, give it its WASI host (a worker, or in-process) and
/// run its start function.
fn launch(wpu: &Arc<Wpu>, img: Image, ctx: u32, lim: Limits, spec: Spec, out: Out)
          -> Result<(Program, Hosted), String> {
    let imports = Wasi::imports_of(&img);
    let grants: Vec<u32> = imports.iter().map(|x| x.0).collect();
    let mut p = Program::new(wpu.clone(), img, ctx, &grants, lim)?;
    let mut host = if INPROC.load(Ordering::Relaxed) {
        if !spec.dirs.is_empty() {
            return Err("the file system runs in workers only (D-066): drop --inproc".into());
        }
        let (so, se) = match &out {
            Out::Inherit => (sink_stdout(), sink_stderr()),
            Out::Discard => (Box::new(|_: &[u8]| {}) as wasi::Sink, Box::new(|_: &[u8]| {}) as wasi::Sink),
            Out::Capture(b) => (capture(b), capture(b)),
        };
        let mut w = Wasi::new(spec.args, spec.env, spec.stdin, so, se);
        if spec.fixed {
            fix(&mut w);
        }
        w.bind_names(&imports);
        Hosted::InProc(w)
    } else {
        let sim = SIM.load(Ordering::Relaxed);
        let setup = worker::Setup {
            args: spec.args, env: spec.env, stdin: spec.stdin, fixed: spec.fixed, imports,
            slice: if sim { (0, 0) } else { p.mem_slice() },
            uid: broker::UID_BASE + ctx, gid: broker::UID_BASE + ctx, sandbox: !sim,
            preopens: spec.dirs,
        };
        let (so, se, reader): (Stdio, Stdio, _) = match out {
            Out::Inherit => (Stdio::inherit(), Stdio::inherit(), None),
            Out::Discard => (Stdio::null(), Stdio::null(), None),
            Out::Capture(b) => {
                let (mut r, w) = std::io::pipe().map_err(|e| e.to_string())?;
                let w2 = w.try_clone().map_err(|e| e.to_string())?;
                let h = std::thread::spawn(move || {
                    let mut buf = [0u8; 4096];
                    while let Ok(n) = r.read(&mut buf) {
                        if n == 0 {
                            break;
                        }
                        b.lock().unwrap().extend_from_slice(&buf[..n]);
                    }
                });
                (w.into(), w2.into(), Some(h))
            }
        };
        Hosted::Worker(broker::WorkerHost::spawn(&setup, so, se)?, reader)
    };
    p.run_start(&mut host)?;
    Ok((p, host))
}

fn describe(o: &Outcome) -> String {
    match o {
        Outcome::Done(_) => "ok 0".into(),
        Outcome::Exit(c) => format!("ok {c}"),
        Outcome::Trap { code, pc } => format!("trap {} at {pc:#x}", regs::trap_name(*code)),
        Outcome::Halted => "halted".into(),
        Outcome::Preempted => "preempted".into(),
        Outcome::Left => "left in a host call".into(),
    }
}

/// The result as the demo compares it: ("ok", status) or (trap name, -).
fn result_key(o: &Outcome) -> String {
    match o {
        Outcome::Done(_) => "ok 0".into(),
        Outcome::Exit(c) => format!("ok {c}"),
        Outcome::Trap { code, .. } => regs::trap_name(*code).into(),
        o => format!("{o:?}"),
    }
}

// ----------------------------------------------------------------------- run
fn cmd_run(wpu: Arc<Wpu>, mut a: Vec<String>) -> Result<u8, String> {
    let (mut env, mut stdin, mut lim, mut fuel, mut ctx, mut stats) =
        (Vec::new(), Vec::new(), Limits::default(), None, 0u32, false);
    let mut fixed = false;
    let mut dirs = Vec::new();
    while let Some(f) = a.first().cloned() {
        if !f.starts_with("--") {
            break;
        }
        a.remove(0);
        let mut val = || if a.is_empty() { Err(format!("{f} needs a value")) } else { Ok(a.remove(0)) };
        match f.as_str() {
            "--env" => {
                let v = val()?;
                let (k, x) = v.split_once('=').ok_or("--env K=V")?;
                env.push((k.to_string(), x.to_string()));
            }
            "--stdin" => {
                let p = val()?;
                stdin = if p == "-" {
                    let mut b = Vec::new();
                    std::io::Read::read_to_end(&mut std::io::stdin(), &mut b).map_err(|e| e.to_string())?;
                    b
                } else {
                    std::fs::read(&p).map_err(|e| format!("{p}: {e}"))?
                };
            }
            "--pages" => lim.max_pages = val()?.parse().map_err(|_| "--pages N")?,
            "--fuel" => fuel = Some(val()?.parse().map_err(|_| "--fuel N")?),
            "--ctx" => ctx = val()?.parse().map_err(|_| "--ctx N")?,
            "--stats" => stats = true,
            "--fixed" => fixed = true,
            "--dir" | "--dir-ro" => {
                // HOST[::GUEST], as wasmtime takes it
                let v = val()?;
                let (h, g) = v.split_once("::").unwrap_or((&v, &v));
                let h = std::fs::canonicalize(h).map_err(|e| format!("{h}: {e}"))?;
                dirs.push((g.to_string(), h.to_string_lossy().to_string(), f == "--dir-ro"));
            }
            _ => return Err(format!("unknown option {f}")),
        }
    }
    if a.is_empty() {
        return Err("run: which program?".into());
    }
    let path = a[0].clone();
    let img = load_image(&path)?;
    let name = std::path::Path::new(&path).file_stem().unwrap().to_string_lossy().to_string();
    let mut argv = vec![name];
    argv.extend(a[1..].iter().cloned());
    let t0 = Instant::now();
    let (mut p, mut host) = launch(&wpu, img, ctx, lim, Spec { args: argv, env, stdin, fixed, dirs }, Out::Inherit)?;
    let o = p.run_main(fuel, &mut host)?;
    let dt = t0.elapsed();
    let memops = host.memops();
    host.finish();
    if stats {
        eprintln!("[wpu-mgr] {}: {:.3} s, {} instructions, {} host calls ({:.1} us each in the manager), \
                   {} through the host port, {} memory requests from the worker",
                  describe(&o), dt.as_secs_f64(), p.retired(), p.host_calls,
                  p.host_ns as f64 / 1e3 / p.host_calls.max(1) as f64, p.port_fallbacks, memops);
    }
    match o {
        Outcome::Done(_) => Ok(0),
        Outcome::Exit(c) => Ok(c.min(255) as u8),
        o => {
            eprintln!("wpu-mgr: {}", describe(&o));
            Ok(128)
        }
    }
}

// ----------------------------------------------------------------------- demo
const TEXT_A: &[u8] = b"It was the best of times, it was the worst of times, it was the age of \
wisdom, it was the age of foolishness, it was the epoch of belief\n";
const TEXT_B: &[u8] = b"to be or not to be that is the question whether tis nobler in the mind\n";

struct Tenant {
    name: &'static str,
    prog: &'static str,
    argv: &'static [&'static str],
    stdin: &'static [u8],
    fuel: Option<u64>,
    expect: &'static str, // "ok" or a trap name
}

const TENANTS: &[Tenant] = &[
    Tenant { name: "C text A", prog: "textstats", argv: &["textstats"], stdin: TEXT_A, fuel: None, expect: "ok" },
    Tenant { name: "C text B", prog: "textstats", argv: &["textstats"], stdin: TEXT_B, fuel: None, expect: "ok" },
    Tenant { name: "Rust 20000", prog: "primes", argv: &["primes", "20000"], stdin: b"", fuel: None, expect: "ok" },
    Tenant { name: "Rust 3000", prog: "primes", argv: &["primes", "3000"], stdin: b"", fuel: None, expect: "ok" },
    Tenant { name: "WAT hello", prog: "hello", argv: &["hello", "a1"], stdin: b"stdin line\n", fuel: None, expect: "ok" },
    Tenant { name: "snoop", prog: "snoop", argv: &["snoop"], stdin: b"", fuel: None, expect: "OOB_MEMORY" },
    Tenant { name: "spin", prog: "spin", argv: &["spin"], stdin: b"", fuel: Some(200_000_000), expect: "FUEL" },
];

/// The demo's deterministic clock and random bytes (tools/board/wasi_demo.py).
pub(crate) fn fix(w: &mut Wasi) {
    w.clock = Some(1_800_000_000 * 1_000_000_000);
    w.random = Some(Box::new(|n| (0..n).map(|i| ((37 * i + 11) & 255) as u8).collect()));
}

struct Run {
    p: Program,
    host: Option<Hosted>,
    out: Arc<Mutex<Vec<u8>>>,
    result: String,
    seconds: f64,
}

/// The simulation's version of a tenant: fewer primes, less fuel for the spinner.
fn quick(t: &Tenant) -> Tenant {
    let argv: &'static [&'static str] = match t.argv {
        ["primes", "20000"] => &["primes", "2000"],
        ["primes", "3000"] => &["primes", "500"],
        a => a,
    };
    Tenant { argv, fuel: t.fuel.map(|f| f.min(300_000)), ..*t }
}

fn tenant_run(wpu: &Arc<Wpu>, dir: &str, t: &Tenant, ctx: u32) -> Result<Run, String> {
    let img = load_image(&format!("{dir}/{}.wpu", t.prog))?;
    let out = Arc::new(Mutex::new(Vec::new()));
    let spec = Spec { args: t.argv.iter().map(|s| s.to_string()).collect(),
                      env: vec![("USER".into(), "wpu".into())], stdin: t.stdin.to_vec(), fixed: true,
                      dirs: vec![] };
    let (p, host) = launch(wpu, img, ctx, Limits { max_pages: 64, ..Limits::default() }, spec,
                           Out::Capture(out.clone()))?;
    Ok(Run { p, host: Some(host), out, result: String::new(), seconds: 0.0 })
}

impl Run {
    fn go(&mut self, fuel: Option<u64>) -> Result<(), String> {
        let t0 = Instant::now();
        let o = self.p.run_main(fuel, self.host.as_mut().unwrap())?;
        self.seconds = t0.elapsed().as_secs_f64();
        self.result = result_key(&o);
        Ok(())
    }
    /// The worker's output is complete once it has ended.
    fn finish(&mut self) {
        if let Some(h) = self.host.take() {
            h.finish();
        }
    }
    fn text(&self) -> Vec<u8> {
        self.out.lock().unwrap().clone()
    }
}

fn cmd_demo(wpu: Arc<Wpu>, mut a: Vec<String>) -> Result<u8, String> {
    let q = a.first().map(|s| s == "--quick").unwrap_or(false);
    if q {
        a.remove(0);
    }
    let dir = a.first().map(|s| s.as_str()).unwrap_or("wpu");
    let tenants: Vec<Tenant> = TENANTS.iter().map(|t| if q { quick(t) } else { Tenant { ..*t } }).collect();
    let tenants = &tenants[..];
    println!("WPU build {:#x}, {} contexts, code pool {} KiB, memory window {} MiB in DDR (native manager)",
             wpu.g(regs::g::BUILD), wpu.nctx, wpu.caps[0] >> 10, wpu.caps[5] >> 20);
    // 1. each well-behaved tenant alone, for reference
    let mut alone = std::collections::HashMap::new();
    for t in tenants.iter().filter(|t| t.expect == "ok") {
        let mut r = tenant_run(&wpu, dir, t, 0)?;
        r.go(t.fuel)?;
        r.finish();
        println!("  alone: {:<11} {} {:6.2} s", t.name, r.result, r.seconds);
        alone.insert(t.name, (r.result.clone(), r.text()));
        r.p.close();
    }
    // 2. all of them at once
    let mut runs = Vec::new();
    for (i, t) in tenants.iter().enumerate() {
        runs.push(tenant_run(&wpu, dir, t, i as u32)?);
    }
    let (fence0, sw0) = (wpu.g(regs::g::FENCE), wpu.g(regs::g::SWITCHES));
    let t0 = Instant::now();
    let mut runs: Vec<Run> = std::thread::scope(|s| {
        let hs: Vec<_> = runs.into_iter().zip(tenants).map(|(mut r, t)| {
            s.spawn(move || { let e = r.go(t.fuel); (r, e) })
        }).collect();
        hs.into_iter().map(|h| {
            let (r, e) = h.join().unwrap();
            if let Err(e) = e { eprintln!("error: {e}"); }
            r
        }).collect()
    });
    let wall = t0.elapsed().as_secs_f64();
    for r in runs.iter_mut() {
        r.finish();
    }
    println!("\nall {} at once: {wall:.2} s, {} context switches\n", runs.len(),
             wpu.g(regs::g::SWITCHES).wrapping_sub(sw0));
    let mut ok = true;
    for (r, t) in runs.iter().zip(tenants) {
        let calls = r.p.host_calls;
        let good = if t.expect == "ok" {
            alone.get(t.name) == Some(&(r.result.clone(), r.text()))
        } else {
            r.result == t.expect
        };
        ok &= good;
        println!("{} [{}] {:<11} {:<20} {:>10} insns {:6.2} s  host calls {calls} ({:.1} us each in the manager)",
                 if good { "PASS" } else { "FAIL" }, r.p.ctx, t.name, r.result, r.p.retired(), r.seconds,
                 r.p.host_ns as f64 / 1e3 / r.p.host_calls.max(1) as f64);
        for ln in String::from_utf8_lossy(&r.text()).lines().take(4) {
            println!("        | {ln}");
        }
    }
    let fence = wpu.g(regs::g::FENCE).wrapping_sub(fence0);
    let err = wpu.g(regs::g::MCACHE) >> 16;
    let fb: u64 = runs.iter().map(|r| r.p.port_fallbacks).sum();
    println!("\nfence blocks {fence}, DDR window errors {err}, host calls through the host port {fb}");
    ok &= fence == 0 && err == 0;
    drop(runs);
    println!("R1 DEMO (native manager) {}", if ok { "PASS" } else { "FAIL" });
    Ok(if ok { 0 } else { 1 })
}

// ----------------------------------------------------------------------- bench
fn cmd_bench(wpu: Arc<Wpu>, dir: &str) -> Result<u8, String> {
    for (name, ops) in [("isum", 0u64), ("fsum", 4000), ("writes", 2000)] {
        let img = load_image(&format!("{dir}/{name}.wpu"))?;
        let spec = Spec { args: vec![name.into()], env: vec![], stdin: vec![], fixed: false, dirs: vec![] };
        let (mut p, mut host) = launch(&wpu, img, 0, Limits { max_pages: 1, ..Limits::default() }, spec, Out::Discard)?;
        let c0 = p.cycles();
        let t0 = Instant::now();
        let o = p.run_main(None, &mut host)?;
        let dt = t0.elapsed().as_secs_f64();
        host.finish();
        let core = (p.cycles() - c0) as f64 / 100e6;
        let per = if p.host_calls > 0 {
            format!(", {} host calls, {:.1} us each ({:.1} us in the manager)", p.host_calls,
                    (dt - core) / p.host_calls as f64 * 1e6, p.host_ns as f64 / 1e3 / p.host_calls as f64)
        } else {
            String::new()
        };
        let _ = ops;
        println!("{name:7} {} wall {:8.2} ms, core {:7.2} ms ({} insns){per}", describe(&o), dt * 1e3,
                 core * 1e3, p.retired());
        p.close();
    }
    Ok(0)
}

fn main() -> ExitCode {
    let mut a: Vec<String> = std::env::args().skip(1).collect();
    // binfmt_misc runs `wpu-run PROG ARGS...` (a link to this binary), D-069
    let argv0 = std::env::args().next().unwrap_or_default();
    if argv0.rsplit('/').next() == Some("wpu-run") || a.first().map(|s| s.as_str()) == Some("exec") {
        if a.first().map(|s| s.as_str()) == Some("exec") {
            a.remove(0);
        }
        return match client::main(a) {
            Ok(c) => ExitCode::from(c),
            Err(e) => {
                eprintln!("wpu-run: {e}");
                ExitCode::from(1)
            }
        };
    }
    if a.first().map(|s| s.as_str()) == Some("worker") {
        return match worker::main() {
            Ok(c) => ExitCode::from(c),
            Err(e) => {
                eprintln!("wpu-mgr worker: {e}");
                ExitCode::from(1)
            }
        };
    }
    let mut sim = None;
    loop {
        match a.first().map(|s| s.as_str()) {
            Some("--sim") if a.len() > 1 => {
                a.remove(0);
                sim = Some(a.remove(0));
                SIM.store(true, Ordering::Relaxed);
            }
            Some("--inproc") => {
                a.remove(0);
                INPROC.store(true, Ordering::Relaxed);
            }
            _ => break,
        }
    }
    let r = (|| -> Result<u8, String> {
        let cmd = if a.is_empty() { "help".to_string() } else { a.remove(0) };
        match cmd.as_str() {
            "info" => {
                let w = open(&sim)?;
                println!("WPU build {:#x}, version {}, {} contexts, cores: {}", w.g(regs::g::BUILD), w.g(regs::g::VERSION),
                         w.nctx, w.cores());
                println!("pools: code {} B, stack {} slots, call stack {}, globals {}, table {}, memory {} B",
                         w.caps[0], w.caps[1], w.caps[2], w.caps[3], w.caps[4], w.caps[5]);
                let (b, s) = w.t.ddr_window();
                println!("DDR window {b:#x} + {s:#x}");
                Ok(0)
            }
            "run" => cmd_run(open(&sim)?, a),
            "daemon" => daemon::main(open_all(&sim)?, a),
            "demo" => cmd_demo(open(&sim)?, a),
            "bench" => cmd_bench(open(&sim)?, a.first().map(|s| s.as_str()).unwrap_or("wpu/bench")),
            _ => {
                eprintln!("usage: wpu-mgr [--sim HOST:PORT[,HOST:PORT]] [--inproc] info | run [opts] PROG.wpu [ARGS] | demo DIR | bench DIR | daemon [--socket P] [--spin-us N] [--no-irq] [--contexts N] [--alive N] [--user U] [--isolate slots|users|turns|soft-slots|off]\n       wpu-mgr exec PROG [ARGS] (= wpu-run)");
                Ok(2)
            }
        }
    })();
    match r {
        Ok(c) => ExitCode::from(c),
        Err(e) => {
            eprintln!("wpu-mgr: {e}");
            ExitCode::from(1)
        }
    }
}
