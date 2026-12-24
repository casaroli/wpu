//! WASI 0.2 (R3, D-096): the functions a wasm32-wasip2 program imports, as
//! sw/wpu/wasi2.py has them, and the file system besides.
//!
//! The converter names a program's imports after the functions they lower: module
//! "wasi:io/streams@0.2.12", name "[method]output-stream.write"; here that is
//! "wasi:io/streams#[method]output-stream.write" (any 0.2.x: its minor versions only
//! add). Each function is the canonical ABI's lowering written out: the flat
//! parameters, and results that do not fit one value through a return pointer, the
//! last parameter. A pointer out of the memory, a misaligned one, a bad handle or a
//! string that is not UTF-8 traps, as in Wasmtime.
//!
//! A returned list or string goes where the program's `cabi_realloc` says, and only
//! the manager that drives the context can call it (D-095). So a function whose
//! result has lists does its work, then answers with a `Lower`: the blocks to
//! allocate, in the canonical ABI's order, and what to write once they have
//! addresses. The host asks the manager for them (`HostResult::Guest`, up to
//! `MAX_RESULTS` at a time) and finishes the call when it answers (`Host::resume`).
//!
//! A function that must wait (a blocking read, `poll`) changes nothing before: it
//! answers `Served::Wait`, the caller waits without holding the Wasi, and serves the
//! call again.

use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::fs;
use crate::guest::{Fault, GuestMem};
use crate::mbox;
use crate::regs::trap;
use crate::wasi::{Sink, Wasi, os_random};
use crate::wpu::{HostResult, Results};

/// The functions of a WASI 0.2 import: "interface#name".
pub const FUNCS: &[&str] = &[
    "wasi:cli/environment#get-arguments", "wasi:cli/environment#get-environment", "wasi:cli/environment#initial-cwd",
    "wasi:cli/exit#exit", "wasi:cli/exit#exit-with-code",
    "wasi:cli/stdin#get-stdin", "wasi:cli/stdout#get-stdout", "wasi:cli/stderr#get-stderr",
    "wasi:cli/terminal-stdin#get-terminal-stdin", "wasi:cli/terminal-stdout#get-terminal-stdout",
    "wasi:cli/terminal-stderr#get-terminal-stderr", "wasi:cli/terminal-input#[resource-drop]terminal-input",
    "wasi:cli/terminal-output#[resource-drop]terminal-output",
    "wasi:io/error#[resource-drop]error", "wasi:io/error#[method]error.to-debug-string",
    "wasi:io/streams#[method]input-stream.read", "wasi:io/streams#[method]input-stream.blocking-read",
    "wasi:io/streams#[method]input-stream.skip", "wasi:io/streams#[method]input-stream.blocking-skip",
    "wasi:io/streams#[method]input-stream.subscribe", "wasi:io/streams#[resource-drop]input-stream",
    "wasi:io/streams#[method]output-stream.check-write", "wasi:io/streams#[method]output-stream.write",
    "wasi:io/streams#[method]output-stream.blocking-write-and-flush",
    "wasi:io/streams#[method]output-stream.flush", "wasi:io/streams#[method]output-stream.blocking-flush",
    "wasi:io/streams#[method]output-stream.write-zeroes",
    "wasi:io/streams#[method]output-stream.blocking-write-zeroes-and-flush",
    "wasi:io/streams#[method]output-stream.subscribe",
    "wasi:io/streams#[method]output-stream.splice", "wasi:io/streams#[method]output-stream.blocking-splice",
    "wasi:io/streams#[resource-drop]output-stream",
    "wasi:io/poll#[method]pollable.ready", "wasi:io/poll#[method]pollable.block", "wasi:io/poll#poll",
    "wasi:io/poll#[resource-drop]pollable",
    "wasi:clocks/monotonic-clock#now", "wasi:clocks/monotonic-clock#resolution",
    "wasi:clocks/monotonic-clock#subscribe-instant", "wasi:clocks/monotonic-clock#subscribe-duration",
    "wasi:clocks/wall-clock#now", "wasi:clocks/wall-clock#resolution",
    "wasi:random/random#get-random-bytes", "wasi:random/random#get-random-u64",
    "wasi:random/insecure#get-insecure-random-bytes", "wasi:random/insecure#get-insecure-random-u64",
    "wasi:random/insecure-seed#insecure-seed",
    "wasi:filesystem/preopens#get-directories", "wasi:filesystem/types#filesystem-error-code",
    "wasi:filesystem/types#[method]descriptor.read-via-stream",
    "wasi:filesystem/types#[method]descriptor.write-via-stream",
    "wasi:filesystem/types#[method]descriptor.append-via-stream",
    "wasi:filesystem/types#[method]descriptor.advise", "wasi:filesystem/types#[method]descriptor.sync-data",
    "wasi:filesystem/types#[method]descriptor.get-flags", "wasi:filesystem/types#[method]descriptor.get-type",
    "wasi:filesystem/types#[method]descriptor.set-size", "wasi:filesystem/types#[method]descriptor.set-times",
    "wasi:filesystem/types#[method]descriptor.read", "wasi:filesystem/types#[method]descriptor.write",
    "wasi:filesystem/types#[method]descriptor.read-directory", "wasi:filesystem/types#[method]descriptor.sync",
    "wasi:filesystem/types#[method]descriptor.create-directory-at",
    "wasi:filesystem/types#[method]descriptor.stat", "wasi:filesystem/types#[method]descriptor.stat-at",
    "wasi:filesystem/types#[method]descriptor.set-times-at", "wasi:filesystem/types#[method]descriptor.link-at",
    "wasi:filesystem/types#[method]descriptor.open-at", "wasi:filesystem/types#[method]descriptor.readlink-at",
    "wasi:filesystem/types#[method]descriptor.remove-directory-at",
    "wasi:filesystem/types#[method]descriptor.rename-at", "wasi:filesystem/types#[method]descriptor.symlink-at",
    "wasi:filesystem/types#[method]descriptor.unlink-file-at",
    "wasi:filesystem/types#[method]descriptor.is-same-object",
    "wasi:filesystem/types#[method]descriptor.metadata-hash",
    "wasi:filesystem/types#[method]descriptor.metadata-hash-at",
    "wasi:filesystem/types#[resource-drop]descriptor",
    "wasi:filesystem/types#[method]directory-entry-stream.read-directory-entry",
    "wasi:filesystem/types#[resource-drop]directory-entry-stream",
];

/// The function an import names, if it is one of a WASI 0.2 interface that is served.
pub fn func(module: &str, name: &str) -> Option<&'static str> {
    let (iface, ver) = module.split_once('@')?;
    if !ver.starts_with("0.2.") {
        return None;
    }
    FUNCS.iter().find(|f| f.split_once('#') == Some((iface, name))).copied()
}

/// What a write may be at once (`check-write`): the program asks again for more.
const WRITE_PERMIT: u64 = 1 << 16;
/// The most a read returns at once
const READ_MAX: u64 = 1 << 16;
/// Live handles a program may have
const MAX_HANDLES: usize = 1 << 16;
/// How long a wait lasts at most before its call is served again (whoever waits looks
/// meanwhile whether the daemon is still there)
pub const WAIT_MAX: Duration = Duration::from_secs(1);

// stream-error's cases
const LAST_OPERATION_FAILED: u32 = 0;
const CLOSED: u32 = 1;
/// flags of a descriptor
pub(crate) const DF_READ: u32 = 1;
const DF_WRITE: u32 = 2;
pub(crate) const DF_MUTATE: u32 = 32;

/// An answer to a host call.
pub enum Served {
    Done(HostResult),
    /// the results need memory of the program's (`Lower::requests`)
    Guest(Lower),
    /// wait (`wait`), then serve the call again
    Wait(Until),
}

impl Served {
    fn val(v: u64) -> Served {
        Served::Done(HostResult::Ok(Results::from_slice(&[v])))
    }
    fn none() -> Served {
        Served::Done(HostResult::Ok(Results::from_slice(&[])))
    }
}

type R = Result<Served, Fault>;

/// What a call waits for: input on a descriptor, or a time, whichever is first.
#[derive(Debug, Default, Clone, Copy)]
pub struct Until {
    pub input: Option<i32>,
    pub at: Option<Instant>,
}

/// Wait for `u`, a second at most: the call is then served again.
pub fn wait(u: Until) {
    let d = u.at.map_or(WAIT_MAX, |t| t.saturating_duration_since(Instant::now()).min(WAIT_MAX));
    match u.input {
        Some(fd) => {
            input_ready(fd, d.as_nanos().div_ceil(1_000_000) as i32);
        }
        None => crate::signal::sleep(d),
    }
}

/// Whether `fd` has input (or its end), waiting up to `ms`.
fn input_ready(fd: i32, ms: i32) -> bool {
    let mut p = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
    unsafe { libc::poll(&mut p, 1, ms) > 0 }
}

// ------------------------------------------------------------------- results in memory
struct Block {
    align: u32,
    data: Vec<u8>,
    /// where in `data` the address of another block goes
    ptrs: Vec<(usize, usize)>,
}

/// Results that need memory of the program's: blocks to allocate, in order, then the
/// return area.
pub struct Lower {
    blocks: Vec<Block>,
    /// the addresses the program gave, so far
    at: Vec<u32>,
    ret: u32,
    out: Block,
}

impl Lower {
    /// A result `out` for the return area at `ret`.
    pub fn new(ret: u32, align: u32, out: Vec<u8>) -> Lower {
        Lower { blocks: Vec::new(), at: Vec::new(), ret, out: Block { align, data: out, ptrs: Vec::new() } }
    }

    /// A list of `n` elements, laid out in `data`: its (address, length) goes at `off`
    /// of block `of` (None: the return area). Returns the block's number.
    pub fn list(&mut self, of: Option<usize>, off: usize, align: u32, data: Vec<u8>, n: usize) -> usize {
        let k = self.blocks.len();
        let b = match of {
            Some(i) => &mut self.blocks[i],
            None => &mut self.out,
        };
        b.data[off + 4..off + 8].copy_from_slice(&(n as u32).to_le_bytes());
        b.ptrs.push((off, k));
        self.blocks.push(Block { align, data, ptrs: Vec::new() });
        k
    }

    /// A block nothing points to yet; its number.
    pub fn block(&mut self, align: u32, data: Vec<u8>) -> usize {
        self.blocks.push(Block { align, data, ptrs: Vec::new() });
        self.blocks.len() - 1
    }

    /// The bytes of block `of` (None: the return area).
    pub fn data(&mut self, of: Option<usize>) -> &mut Vec<u8> {
        match of {
            Some(i) => &mut self.blocks[i].data,
            None => &mut self.out.data,
        }
    }

    /// The address block `k` was given.
    pub fn address(&self, k: usize) -> u32 {
        self.at.get(k).copied().unwrap_or(0)
    }

    fn bytes(&mut self, of: Option<usize>, off: usize, data: Vec<u8>) {
        let n = data.len();
        self.list(of, off, 1, data, n);
    }

    /// The next blocks to allocate, `align << 32 | size` each, as many as fit in one
    /// answer; none: `finish`.
    pub fn requests(&self) -> Results {
        let next = &self.blocks[self.at.len()..];
        let mut r = Results::zeros(next.len().min(mbox::MAX_RESULTS));
        for (r, b) in r.iter_mut().zip(next) {
            *r = (b.align as u64) << 32 | b.data.len() as u64;
        }
        r
    }

    /// Nothing to write.
    pub fn is_empty(&self) -> bool {
        self.blocks.is_empty() && self.out.data.is_empty()
    }

    /// The addresses of the blocks `requests` asked for.
    pub fn given(&mut self, at: &[u64]) {
        let left = self.blocks.len() - self.at.len();
        self.at.extend(at.iter().take(left).map(|&a| a as u32));
    }

    /// Write it all.
    pub fn finish(mut self, m: &mut dyn GuestMem) -> Result<(), Fault> {
        self.blocks.push(self.out);
        self.at.push(self.ret);
        for (b, &a) in self.blocks.iter_mut().zip(&self.at) {
            for &(off, k) in &b.ptrs {
                b.data[off..off + 4].copy_from_slice(&self.at[k].to_le_bytes());
            }
            put(m, a, b.align, &b.data)?;
        }
        Ok(())
    }
}

/// `data` at `at`, which must be aligned.
fn put(m: &mut dyn GuestMem, at: u32, align: u32, data: &[u8]) -> Result<(), Fault> {
    if at % align != 0 {
        return Err(Fault);
    }
    crate::guest::check(m.size(), at, data.len())?;
    m.write(at, data)
}

/// Little-endian fields laid out by hand: `n` bytes, the fields at their offsets.
fn rec(n: usize, fields: &[(usize, &[u8])]) -> Vec<u8> {
    let mut v = vec![0; n];
    for (o, f) in fields {
        v[*o..*o + f.len()].copy_from_slice(f);
    }
    v
}

// ------------------------------------------------------------------- resources
/// An open file or directory, closed with its last handle.
pub struct File(pub i32);

impl Drop for File {
    fn drop(&mut self) {
        fs::close(self.0);
    }
}

pub enum Input {
    Stdin,
    File(Arc<File>, u64),
}

pub enum Output {
    Stdout,
    Stderr,
    /// at an offset, or (None) at the file's end
    File(Arc<File>, Option<u64>),
}

#[derive(Clone, Copy)]
pub enum Pollable {
    Ready,
    /// ns of the monotonic clock
    At(u64),
    Stdin,
}

pub struct Desc {
    pub f: Arc<File>,
    pub dir: bool,
    pub flags: u32,
}

pub enum Res {
    Input(Input),
    Output(Output),
    Pollable(Pollable),
    Desc(Desc),
    /// the entries left, last first: (descriptor-type, name)
    Dir(Vec<(u8, Vec<u8>)>),
    /// a stream's error: the file system's error-code
    Error(u8),
    TermIn,
    TermOut,
    // in a composition (D-098):
    /// a resource a program defines, by its number, and what it stands for there
    Guest(u32, u32),
    /// one lent for the call the program is in
    GuestLent(u32, u32),
    /// a WASI resource lent for the call: the handle (program, handle) that has it
    Lent(usize, u32),
    // WASI 0.3 (wasi3.rs), by their numbers there:
    /// an end of a stream or future, or a call that goes on
    Wait(usize),
    /// a waitable set
    Set(usize),
}

/// A resource type of a composition.
pub struct ResDef {
    /// the component that defines it; None: a WASI resource, `name`
    pub owner: Option<u32>,
    pub name: String,
    /// its destructor: a program's function
    pub dtor: Option<(u32, u32)>,
}

/// A program's handles.
#[derive(Default)]
struct Table {
    res: Vec<Option<Res>>,
    free: Vec<u32>,
    /// handles lent to it and not dropped yet, and the call each is for (`State::by`)
    lent: Vec<(u32, usize)>,
    /// its handles lent, and the call it lends each for
    lending: Vec<(u32, usize)>,
}

/// The state WASI 0.2 adds: the handles, a table for each program (one, but for a
/// composition).
#[derive(Default)]
pub struct State {
    tabs: Vec<Table>,
    /// the program whose call is served
    cur: usize,
    /// the call between programs that handles are lent for now (HOST: into the host)
    pub by: usize,
    /// a composition's resource types
    pub defs: Vec<ResDef>,
    /// stdin is at its end
    eof: bool,
    /// stdin, stdout and stderr are terminals
    pub tty: [bool; 3],
    /// in-process host: the call that waits for the program's memory
    pub pending: Option<Lower>,
    /// WASI 0.3's streams, futures, waitable sets and calls
    pub p3: crate::wasi3::P3,
}

macro_rules! getter {
    ($name:ident, $case:ident, $t:ty) => {
        fn $name(&mut self, h: u32) -> Result<&mut $t, Fault> {
            match self.at(h) {
                Some(Some(Res::$case(x))) => Ok(x),
                _ => Err(Fault),
            }
        }
    };
}

impl State {
    /// The next calls are program `i`'s.
    pub fn select(&mut self, i: usize) {
        self.cur = i;
        self.table(i);
    }

    fn table(&mut self, i: usize) -> &mut Table {
        while self.tabs.len() <= i {
            self.tabs.push(Table::default());
        }
        &mut self.tabs[i]
    }

    fn new(&mut self, r: Res) -> Result<u32, Fault> {
        self.new_in(self.cur, r)
    }

    pub(crate) fn new_in(&mut self, i: usize, r: Res) -> Result<u32, Fault> {
        let t = self.table(i);
        if t.res.is_empty() {
            t.res.push(None); // 0 is never a handle
        }
        if let Some(h) = t.free.pop() {
            t.res[h as usize] = Some(r);
            return Ok(h);
        }
        if t.res.len() > MAX_HANDLES {
            return Err(Fault);
        }
        t.res.push(Some(r));
        Ok(t.res.len() as u32 - 1)
    }

    /// The entry handle `h` has: a lent one's is its owner's.
    fn at(&mut self, h: u32) -> Option<&mut Option<Res>> {
        let (i, h) = match self.entry(self.cur, h) {
            Some(Res::Lent(i, h)) => (*i, *h),
            _ => (self.cur, h),
        };
        self.table(i).res.get_mut(h as usize)
    }

    pub(crate) fn entry(&self, i: usize, h: u32) -> Option<&Res> {
        self.tabs.get(i)?.res.get(h as usize)?.as_ref()
    }

    /// Take handle `h` out of table `i`.
    pub(crate) fn take(&mut self, i: usize, h: u32) -> Option<Res> {
        let t = self.table(i);
        let r = t.res.get_mut(h as usize)?.take()?;
        t.free.push(h);
        if matches!(r, Res::Lent(..) | Res::GuestLent(..)) {
            t.lent.retain(|l| l.0 != h);
        }
        Some(r)
    }

    /// Drop handle `h`, which must be of the kind `is` says.
    fn drop(&mut self, h: u32, is: fn(&Res) -> bool) -> R {
        match self.at(h) {
            Some(e) if e.as_ref().is_some_and(is) => {}
            _ => return Err(Fault),
        }
        if self.lends(self.cur, h) {
            return Err(Fault);
        }
        self.take(self.cur, h);
        Ok(Served::none())
    }

    // ---------------------------------------------- handles between programs (D-098)
    /// Whether `x` is a resource of type `r` (a lent WASI one: what it stands for).
    fn is(&self, x: &Res, r: u32) -> bool {
        let Some(d) = self.defs.get(r as usize) else { return false };
        let name = match x {
            Res::Guest(k, _) | Res::GuestLent(k, _) => return *k == r,
            Res::Lent(i, h) => return self.entry(*i, *h).is_some_and(|x| !matches!(x, Res::Lent(..)) && self.is(x, r)),
            Res::Wait(_) | Res::Set(_) => return false,
            Res::Input(_) => "input-stream",
            Res::Output(_) => "output-stream",
            Res::Pollable(_) => "pollable",
            Res::Desc(_) => "descriptor",
            Res::Dir(_) => "directory-entry-stream",
            Res::Error(_) => "error",
            Res::TermIn => "terminal-input",
            Res::TermOut => "terminal-output",
        };
        d.owner.is_none() && d.name == name
    }

    /// Program `i` gives its handle `h` away: the resource, out of its table.
    pub fn lift_own(&mut self, i: usize, h: u32, r: u32) -> Result<Res, Fault> {
        match self.entry(i, h) {
            Some(x) if self.is(x, r) && !matches!(x, Res::Lent(..) | Res::GuestLent(..)) => {}
            _ => return Err(Fault),
        }
        if self.lends(i, h) {
            return Err(Fault);
        }
        self.take(i, h).ok_or(Fault)
    }

    /// Program `i` has lent its handle `h` to a call that is not over.
    fn lends(&self, i: usize, h: u32) -> bool {
        self.tabs.get(i).is_some_and(|t| t.lending.iter().any(|l| l.0 == h))
    }

    /// Program `i` lends what handle `h` has, for call `by`, until `lending_over`.
    pub fn lift_borrow(&mut self, i: usize, h: u32, r: u32) -> Result<Res, Fault> {
        let x = match self.entry(i, h) {
            Some(x) if self.is(x, r) => match x {
                Res::Guest(k, rep) | Res::GuestLent(k, rep) => Res::GuestLent(*k, *rep),
                Res::Lent(j, k) => Res::Lent(*j, *k),
                _ => Res::Lent(i, h),
            },
            _ => return Err(Fault),
        };
        let by = self.by;
        self.tabs[i].lending.push((h, by));
        Ok(x)
    }

    pub fn lower_own(&mut self, i: usize, x: Res) -> Result<u32, Fault> {
        self.new_in(i, x)
    }

    /// A handle of program `i` for what it is lent, or, if the resource is its own,
    /// what that stands for.
    pub fn lower_borrow(&mut self, i: usize, x: Res, own: bool) -> Result<u32, Fault> {
        if let (Res::GuestLent(_, rep), true) = (&x, own) {
            return Ok(*rep);
        }
        let h = self.new_in(i, x)?;
        let by = self.by;
        self.tabs[i].lent.push((h, by));
        Ok(h)
    }

    /// Program `i`'s call `by` is over: what it lent for it is its own again.
    pub fn lending_over(&mut self, i: usize, by: usize) {
        self.table(i).lending.retain(|l| l.1 != by);
    }

    /// Whether program `i` still has handles lent for call `by`.
    pub fn has_lent(&mut self, i: usize, by: usize) -> bool {
        self.table(i).lent.iter().any(|l| l.1 == by)
    }

    /// resource.new, resource.rep and resource.drop of type `r`, by program `i`; a
    /// drop answers what the destructor gets.
    pub fn res_new(&mut self, i: usize, r: u32, rep: u32) -> Result<u32, Fault> {
        self.new_in(i, Res::Guest(r, rep))
    }
    pub fn res_rep(&mut self, i: usize, r: u32, h: u32) -> Result<u32, Fault> {
        match self.entry(i, h) {
            Some(Res::Guest(k, rep) | Res::GuestLent(k, rep)) if *k == r => Ok(*rep),
            _ => Err(Fault),
        }
    }
    pub fn res_drop(&mut self, i: usize, r: u32, h: u32) -> Result<Option<u32>, Fault> {
        match self.entry(i, h) {
            Some(x) if self.is(x, r) && !self.lends(i, h) => {}
            _ => return Err(Fault),
        }
        Ok(match self.take(i, h) {
            Some(Res::Guest(_, rep)) => Some(rep),
            _ => None,
        })
    }

    getter!(input, Input, Input);
    getter!(output, Output, Output);
    getter!(pollable, Pollable, Pollable);
    getter!(desc, Desc, Desc);
    getter!(entries, Dir, Vec<(u8, Vec<u8>)>);
    getter!(error, Error, u8);

    /// A descriptor that is not a directory, for the file operations.
    fn file(&mut self, h: u32) -> Result<Result<Arc<File>, u64>, Fault> {
        let d = self.desc(h)?;
        Ok(if d.dir { Err(fs::EBADF) } else { Ok(d.f.clone()) })
    }

    /// A directory, for the operations on paths.
    fn dir(&mut self, h: u32) -> Result<Result<Arc<File>, u64>, Fault> {
        let d = self.desc(h)?;
        Ok(if d.dir { Ok(d.f.clone()) } else { Err(fs::ENOTDIR) })
    }
}

/// How a read or write on a stream ended without a value.
pub(crate) enum Stop {
    Closed,
    Failed(u64),
    Wait(Until),
}

/// Preview 1's errno as the file system's error-code.
pub(crate) fn code(errno: u64) -> u8 {
    match errno {
        2 | 76 => 0,        // access (and not capable)
        6 => 1,             // would-block
        7 => 2,             // already
        8 => 3,             // bad-descriptor
        10 => 4,            // busy
        16 => 5,            // deadlock
        19 => 6,            // quota
        20 => 7,            // exist
        22 => 8,            // file-too-large
        25 => 9,            // illegal-byte-sequence
        26 => 10,           // in-progress
        27 => 11,           // interrupted
        28 => 12,           // invalid
        31 => 14,           // is-directory
        32 => 15,           // loop
        34 => 16,           // too-many-links
        35 => 17,           // message-size
        37 => 18,           // name-too-long
        43 => 19,           // no-device
        44 => 20,           // no-entry
        46 => 21,           // no-lock
        48 => 22,           // insufficient-memory
        51 => 23,           // insufficient-space
        54 => 24,           // not-directory
        55 => 25,           // not-empty
        56 => 26,           // not-recoverable
        52 | 58 => 27,      // unsupported (and no such system call)
        59 => 28,           // no-tty
        60 => 29,           // no-such-device
        61 => 30,           // overflow
        63 => 31,           // not-permitted
        64 => 32,           // pipe
        69 => 33,           // read-only
        70 => 34,           // invalid-seek
        74 => 35,           // text-file-busy
        75 => 36,           // cross-device
        _ => 13,            // io
    }
}

/// Preview 1's file type as a descriptor-type.
pub(crate) fn kind(t: u8) -> u8 {
    match t {
        1 | 2 | 3 => t, // block device, character device, directory
        4 => 6,         // regular file
        6 => 7,         // socket
        7 => 5,         // symbolic link
        _ => 0,
    }
}

pub(crate) fn mode_kind(mode: u32) -> u8 {
    if mode & libc::S_IFMT == libc::S_IFIFO { 4 } else { kind(fs::ft_of_mode(mode)) }
}

/// result<T, error-code> at `ret`: T laid out in `ok` at `off` (its alignment).
fn result(m: &mut dyn GuestMem, ret: u32, off: usize, r: Result<Vec<u8>, u64>) -> R {
    let v = match r {
        Ok(ok) => rec(off + ok.len(), &[(off, &ok)]),
        Err(e) => rec(off + 1, &[(0, &[1]), (off, &[code(e)])]),
    };
    put(m, ret, off as u32, &v)?;
    Ok(Served::none())
}

/// result<_, error-code>
fn unit(m: &mut dyn GuestMem, ret: u32, r: Result<(), u64>) -> R {
    result(m, ret, 1, r.map(|_| Vec::new()))
}

pub(crate) fn dup(fd: i32) -> Result<Arc<File>, u64> {
    let d = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 3) };
    if d < 0 { Err(fs::last_err()) } else { Ok(Arc::new(File(d))) }
}

pub(crate) fn sys(r: i32) -> Result<(), u64> {
    if r != 0 { Err(fs::last_err()) } else { Ok(()) }
}

fn pread(fd: i32, n: u64, off: u64) -> Result<Vec<u8>, u64> {
    let mut buf = vec![0u8; n.min(READ_MAX) as usize];
    mbox::pass();
    let r = unsafe { libc::pread(fd, buf.as_mut_ptr() as _, buf.len(), off as i64) };
    if r < 0 {
        return Err(fs::last_err());
    }
    buf.truncate(r as usize);
    Ok(buf)
}

/// All of `data` at `off`, or (None) at the end of the file, wherever that is by then.
fn pwrite(fd: i32, data: &[u8], off: Option<u64>) -> Result<(), u64> {
    let mut p = 0;
    while p < data.len() {
        mbox::pass();
        let d = &data[p..];
        let r = match off {
            Some(o) => unsafe { libc::pwrite(fd, d.as_ptr() as _, d.len(), (o + p as u64) as i64) },
            None => {
                let v = libc::iovec { iov_base: d.as_ptr() as *mut _, iov_len: d.len() };
                const RWF_APPEND: i32 = 0x10;
                // (fd, iov, count, offset low and high, flags)
                (unsafe { libc::syscall(libc::SYS_pwritev2, fd, &v, 1usize, 0usize, 0usize, RWF_APPEND) }) as isize
            }
        };
        if r < 0 {
            return Err(fs::last_err());
        }
        p += r as usize;
    }
    Ok(())
}

/// `data` to where output `o` goes; an errno.
pub(crate) fn write_to(o: &mut Output, stdout: &mut Sink, stderr: &mut Sink, data: &[u8]) -> Result<(), u64> {
    match o {
        Output::Stdout => stdout(data),
        Output::Stderr => stderr(data),
        Output::File(f, off) => {
            pwrite(f.0, data, *off)?;
            if let Some(o) = off {
                *o += data.len() as u64;
            }
        }
    }
    Ok(())
}

/// open-at's path-flags, open-flags and descriptor-flags as open(2)'s.
pub(crate) fn open_flags(pf: u32, oflags: u32, fl: u32) -> i32 {
    let mut o = match (fl & DF_READ != 0, fl & DF_WRITE != 0) {
        (true, true) => libc::O_RDWR,
        (false, true) => libc::O_WRONLY,
        _ => libc::O_RDONLY,
    };
    for (bits, bit, flag) in [(oflags, 1, libc::O_CREAT), (oflags, 2, libc::O_DIRECTORY),
                              (oflags, 4, libc::O_EXCL), (oflags, 8, libc::O_TRUNC),
                              (fl, 4, libc::O_SYNC), (fl, 8, libc::O_DSYNC)] {
        if bits & bit != 0 {
            o |= flag;
        }
    }
    if pf & 1 == 0 {
        o |= libc::O_NOFOLLOW;
    }
    o
}

/// metadata-hash: the same for the same file, whatever its name.
pub(crate) fn hash(st: &libc::stat) -> Vec<u8> {
    let mut id = (st.st_dev as u64).to_le_bytes().to_vec();
    id.extend_from_slice(&(st.st_ino as u64).to_le_bytes());
    crate::sha256::digest(&id)[..16].to_vec()
}

/// descriptor-stat
fn stat(st: &libc::stat) -> Vec<u8> {
    let mut v = rec(96, &[(0, &[mode_kind(st.st_mode)]), (8, &(st.st_nlink as u64).to_le_bytes()),
                          (16, &(st.st_size as u64).to_le_bytes())]);
    for (i, (s, n)) in [(st.st_atime, st.st_atime_nsec), (st.st_mtime, st.st_mtime_nsec),
                        (st.st_ctime, st.st_ctime_nsec)].into_iter().enumerate() {
        // option<datetime>; a time before 1970 has none
        if s >= 0 {
            let at = 24 + 24 * i;
            v[at] = 1;
            v[at + 8..at + 16].copy_from_slice(&(s as u64).to_le_bytes());
            v[at + 16..at + 20].copy_from_slice(&(n as u32).to_le_bytes());
        }
    }
    v
}

/// new-timestamp, flat: (case, seconds, nanoseconds)
fn timestamp(a: &[u64]) -> Result<libc::timespec, Fault> {
    let nsec = match a[0] as u32 {
        0 => libc::UTIME_OMIT,
        1 => libc::UTIME_NOW,
        // (a value the kernel refuses, not one of its special ones)
        2 => (a[2] as u32).min(1_000_000_000) as _,
        _ => return Err(Fault),
    };
    Ok(libc::timespec { tv_sec: a[1] as _, tv_nsec: nsec })
}

/// A string parameter that is a path.
fn path(m: &mut dyn GuestMem, p: u64, n: u64) -> Result<Result<Vec<u8>, u64>, Fault> {
    let (p, n) = (p as u32, n as u32 as usize);
    crate::guest::check(m.size(), p, n)?;
    if n > fs::MAX_PATH {
        return Ok(Err(fs::ENAMETOOLONG));
    }
    let v = m.read(p, n)?;
    if std::str::from_utf8(&v).is_err() {
        return Err(Fault);
    }
    Ok(if v.contains(&0) { Err(fs::EINVAL) } else { Ok(v) })
}

// ------------------------------------------------------------------- the functions
impl Wasi {
    /// Serve WASI 0.2 function `f`; a fault traps the program.
    pub fn serve2(&mut self, f: &'static str, args: &[u64], m: &mut dyn GuestMem) -> Served {
        // the flat parameters: the image's own type says how many came
        let mut a = [0u64; 16];
        let n = args.len().min(16);
        a[..n].copy_from_slice(&args[..n]);
        self.call2(f, &a, m).unwrap_or(Served::Done(HostResult::Trap(trap::UNREACHABLE)))
    }

    /// A served call in the manager's own process: its results' blocks asked for, or
    /// all of it written.
    pub fn finish2(&mut self, l: Lower, m: &mut dyn GuestMem) -> HostResult {
        let r = l.requests();
        if !r.is_empty() {
            self.p2.pending = Some(l);
            return HostResult::Guest(r);
        }
        lowered(l, m)
    }

    fn call2(&mut self, f: &str, a: &[u64; 16], m: &mut dyn GuestMem) -> R {
        let (iface, name) = f.split_once('#').ok_or(Fault)?;
        let h = a[0] as u32;
        let ret = a[1] as u32; // a method's return pointer, if it has no other parameter
        match iface {
            "wasi:cli/environment" => match name {
                "get-arguments" => {
                    let mut l = Lower::new(h, 4, vec![0; 8]);
                    let k = l.list(None, 0, 4, vec![0; 8 * self.args.len()], self.args.len());
                    for (i, s) in self.args.iter().enumerate() {
                        l.bytes(Some(k), 8 * i, s.clone());
                    }
                    Ok(Served::Guest(l))
                }
                "get-environment" => {
                    let mut l = Lower::new(h, 4, vec![0; 8]);
                    let k = l.list(None, 0, 4, vec![0; 16 * self.env.len()], self.env.len());
                    for (i, kv) in self.env.iter().enumerate() {
                        let eq = kv.iter().position(|&c| c == b'=').unwrap_or(kv.len());
                        l.bytes(Some(k), 16 * i, kv[..eq].to_vec());
                        l.bytes(Some(k), 16 * i + 8, kv[(eq + 1).min(kv.len())..].to_vec());
                    }
                    Ok(Served::Guest(l))
                }
                // initial-cwd: none
                _ => put(m, h, 4, &[0]).map(|_| Served::none()),
            },
            "wasi:cli/exit" => Ok(Served::Done(HostResult::Exit(match name {
                "exit" => (h != 0) as u32,
                _ => h & 0xFF,
            }))),
            "wasi:cli/stdin" => Ok(Served::val(self.p2.new(Res::Input(Input::Stdin))? as u64)),
            "wasi:cli/stdout" => Ok(Served::val(self.p2.new(Res::Output(Output::Stdout))? as u64)),
            "wasi:cli/stderr" => Ok(Served::val(self.p2.new(Res::Output(Output::Stderr))? as u64)),
            "wasi:cli/terminal-stdin" => self.terminal(0, h, m),
            "wasi:cli/terminal-stdout" => self.terminal(1, h, m),
            "wasi:cli/terminal-stderr" => self.terminal(2, h, m),
            "wasi:cli/terminal-input" => self.p2.drop(h, |r| matches!(r, Res::TermIn)),
            "wasi:cli/terminal-output" => self.p2.drop(h, |r| matches!(r, Res::TermOut)),
            "wasi:io/error" => match name {
                "[resource-drop]error" => self.p2.drop(h, |r| matches!(r, Res::Error(_))),
                _ => {
                    let msg = format!("file system error {}", self.p2.error(h)?);
                    let mut l = Lower::new(ret, 4, vec![0; 8]);
                    l.bytes(None, 0, msg.into_bytes());
                    Ok(Served::Guest(l))
                }
            },
            "wasi:io/streams" => self.streams(name, a, m),
            "wasi:io/poll" => self.poll(name, a, m),
            "wasi:clocks/monotonic-clock" => Ok(Served::val(match name {
                "now" => self.now(1),
                "resolution" => 1,
                "subscribe-instant" => self.p2.new(Res::Pollable(Pollable::At(a[0])))? as u64,
                _ => {
                    let t = self.now(1).saturating_add(a[0]);
                    self.p2.new(Res::Pollable(Pollable::At(t)))? as u64
                }
            })),
            "wasi:clocks/wall-clock" => {
                let t = if name == "now" { self.now(0) } else { 1 };
                put(m, h, 8, &rec(12, &[(0, &(t / 1_000_000_000).to_le_bytes()),
                                        (8, &((t % 1_000_000_000) as u32).to_le_bytes())]))?;
                Ok(Served::none())
            }
            "wasi:random/random" | "wasi:random/insecure" => match name {
                "get-random-u64" | "get-insecure-random-u64" => {
                    let b = self.random_bytes(8);
                    Ok(Served::val(u64::from_le_bytes(b.try_into().unwrap())))
                }
                _ => {
                    if a[0] > m.size() as u64 {
                        return Err(Fault);
                    }
                    let mut l = Lower::new(ret, 4, vec![0; 8]);
                    l.bytes(None, 0, self.random_bytes(a[0] as usize));
                    Ok(Served::Guest(l))
                }
            },
            "wasi:random/insecure-seed" => {
                let b = self.random_bytes(16);
                put(m, h, 8, &b).map(|_| Served::none())
            }
            "wasi:filesystem/preopens" => {
                let dirs: Vec<(i32, Vec<u8>)> =
                    self.fs.iter().flat_map(|f| f.preopens().map(|(d, n)| (d, n.to_vec()))).collect();
                let mut l = Lower::new(h, 4, vec![0; 8]);
                let mut of = Vec::new();
                for (d, _) in &dirs {
                    let f = dup(*d).map_err(|_| Fault)?;
                    let d = Desc { f, dir: true, flags: DF_READ | DF_MUTATE };
                    of.extend_from_slice(&rec(12, &[(0, &self.p2.new(Res::Desc(d))?.to_le_bytes())]));
                }
                let k = l.list(None, 0, 4, of, dirs.len());
                for (i, (_, n)) in dirs.into_iter().enumerate() {
                    l.bytes(Some(k), 12 * i + 4, n);
                }
                Ok(Served::Guest(l))
            }
            "wasi:filesystem/types" => self.files(name, a, m),
            _ => Err(Fault),
        }
    }

    pub(crate) fn random_bytes(&mut self, n: usize) -> Vec<u8> {
        if let Some(f) = &mut self.random {
            return f(n);
        }
        let mut v = Vec::with_capacity(n);
        while v.len() < n {
            v.extend(os_random((n - v.len()).min(mbox::SYS_STEP / 4)));
        }
        v
    }

    /// get-terminal-stdin and the like: option<own>
    fn terminal(&mut self, which: usize, ret: u32, m: &mut dyn GuestMem) -> R {
        let v = if self.p2.tty[which] {
            let h = self.p2.new(if which == 0 { Res::TermIn } else { Res::TermOut })?;
            rec(8, &[(0, &[1]), (4, &h.to_le_bytes())])
        } else {
            vec![0]
        };
        put(m, ret, 4, &v).map(|_| Served::none())
    }

    // --------------------------------------------------------------- wasi:io
    /// stream-error `s` in a result at `ret`, its payload at `off`; or the wait.
    fn stopped(&mut self, s: Stop, ret: u32, off: usize, m: &mut dyn GuestMem) -> R {
        let (case, h) = match s {
            Stop::Wait(u) => return Ok(Served::Wait(u)),
            Stop::Closed => (CLOSED, 0),
            Stop::Failed(e) => (LAST_OPERATION_FAILED, self.p2.new(Res::Error(code(e)))?),
        };
        put(m, ret, off as u32, &rec(off + 8, &[(0, &[1]), (off, &case.to_le_bytes()), (off + 4, &h.to_le_bytes())]))?;
        Ok(Served::none())
    }

    /// Up to `n` bytes from input stream `h`. Empty: none now, unless `block`.
    fn take(&mut self, h: u32, n: u64, block: bool) -> Result<Result<Vec<u8>, Stop>, Fault> {
        let mut i = std::mem::replace(self.p2.input(h)?, Input::Stdin);
        let r = self.read_from(&mut i, n);
        *self.p2.input(h)? = i;
        Ok(match r {
            Err(Stop::Wait(_)) if !block => Ok(Vec::new()),
            r => r,
        })
    }

    /// Up to `n` bytes of `i`, one at least (if n is not 0).
    pub(crate) fn read_from(&mut self, i: &mut Input, n: u64) -> Result<Vec<u8>, Stop> {
        let n = n.min(READ_MAX);
        if let Input::File(f, off) = i {
            let b = pread(f.0, n, *off).map_err(Stop::Failed)?;
            if b.is_empty() && n > 0 {
                return Err(Stop::Closed);
            }
            *off += b.len() as u64;
            return Ok(b);
        }
        if n == 0 {
            return Ok(Vec::new());
        }
        if self.p2.eof {
            return Err(Stop::Closed);
        }
        let b = match self.stdin_fd {
            Some(fd) => {
                let later = Stop::Wait(Until { input: Some(fd), at: None });
                if !input_ready(fd, 0) {
                    return Err(later);
                }
                let mut b = vec![0u8; n as usize];
                let r = unsafe { libc::read(fd, b.as_mut_ptr() as _, b.len()) };
                if r < 0 {
                    return Err(match std::io::Error::last_os_error().kind() {
                        std::io::ErrorKind::Interrupted | std::io::ErrorKind::WouldBlock => later,
                        _ => Stop::Failed(fs::last_err()),
                    });
                }
                b.truncate(r as usize);
                b
            }
            None => self.stdin_take(n as usize),
        };
        if b.is_empty() {
            self.p2.eof = true;
            return Err(Stop::Closed);
        }
        Ok(b)
    }

    /// `data` to output stream `h`.
    fn give(&mut self, h: u32, data: &[u8]) -> Result<Result<(), Stop>, Fault> {
        Ok(write_to(self.p2.output(h)?, &mut self.stdout, &mut self.stderr, data).map_err(Stop::Failed))
    }

    fn streams(&mut self, name: &str, a: &[u64; 16], m: &mut dyn GuestMem) -> R {
        let h = a[0] as u32;
        let block = name.contains(".blocking-");
        match name {
            "[method]input-stream.read" | "[method]input-stream.blocking-read" => {
                let ret = a[2] as u32;
                match self.take(h, a[1], block)? {
                    Ok(b) => {
                        let mut l = Lower::new(ret, 4, vec![0; 12]);
                        l.bytes(None, 4, b);
                        Ok(Served::Guest(l))
                    }
                    Err(s) => self.stopped(s, ret, 4, m),
                }
            }
            "[method]input-stream.skip" | "[method]input-stream.blocking-skip" => {
                let ret = a[2] as u32;
                match self.take(h, a[1], block)? {
                    Ok(b) => {
                        put(m, ret, 8, &rec(16, &[(8, &(b.len() as u64).to_le_bytes())]))?;
                        Ok(Served::none())
                    }
                    Err(s) => self.stopped(s, ret, 8, m),
                }
            }
            "[method]input-stream.subscribe" => {
                let live = self.stdin_fd.is_some();
                let p = match self.p2.input(h)? {
                    Input::Stdin if live => Pollable::Stdin,
                    _ => Pollable::Ready,
                };
                Ok(Served::val(self.p2.new(Res::Pollable(p))? as u64))
            }
            "[resource-drop]input-stream" => self.p2.drop(h, |r| matches!(r, Res::Input(_))),
            "[method]output-stream.check-write" => {
                self.p2.output(h)?;
                put(m, a[1] as u32, 8, &rec(16, &[(8, &WRITE_PERMIT.to_le_bytes())]))?;
                Ok(Served::none())
            }
            "[method]output-stream.write" | "[method]output-stream.blocking-write-and-flush" => {
                let (p, n, ret) = (a[1] as u32, a[2] as u32 as usize, a[3] as u32);
                crate::guest::check(m.size(), p, n)?;
                self.p2.output(h)?;
                // a piece at a time, each a step of the client's (D-091)
                let mut off = 0;
                while off < n {
                    let k = (n - off).min(mbox::SYS_STEP);
                    let piece = m.read(p + off as u32, k)?;
                    if let Err(s) = self.give(h, &piece)? {
                        return self.stopped(s, ret, 4, m);
                    }
                    off += k;
                }
                put(m, ret, 4, &[0]).map(|_| Served::none())
            }
            "[method]output-stream.write-zeroes" | "[method]output-stream.blocking-write-zeroes-and-flush" => {
                let ret = a[2] as u32;
                if a[1] > WRITE_PERMIT {
                    return Err(Fault); // more than check-write allows
                }
                match self.give(h, &vec![0; a[1] as usize])? {
                    Ok(()) => put(m, ret, 4, &[0]).map(|_| Served::none()),
                    Err(s) => self.stopped(s, ret, 4, m),
                }
            }
            "[method]output-stream.splice" | "[method]output-stream.blocking-splice" => {
                let ret = a[3] as u32;
                self.p2.output(h)?;
                let b = match self.take(a[1] as u32, a[2].min(WRITE_PERMIT), block)? {
                    Ok(b) => b,
                    Err(s) => return self.stopped(s, ret, 8, m),
                };
                match self.give(h, &b)? {
                    Ok(()) => {
                        put(m, ret, 8, &rec(16, &[(8, &(b.len() as u64).to_le_bytes())]))?;
                        Ok(Served::none())
                    }
                    Err(s) => self.stopped(s, ret, 8, m),
                }
            }
            "[method]output-stream.flush" | "[method]output-stream.blocking-flush" => {
                self.p2.output(h)?;
                put(m, a[1] as u32, 4, &[0]).map(|_| Served::none())
            }
            "[method]output-stream.subscribe" => {
                self.p2.output(h)?;
                Ok(Served::val(self.p2.new(Res::Pollable(Pollable::Ready))? as u64))
            }
            "[resource-drop]output-stream" => self.p2.drop(h, |r| matches!(r, Res::Output(_))),
            _ => Err(Fault),
        }
    }

    /// Whether `p` is ready; if not, what to wait for is added to `u`.
    fn ready(&self, p: Pollable, u: &mut Until) -> bool {
        match p {
            Pollable::Ready => true,
            Pollable::Stdin if self.p2.eof => true,
            Pollable::Stdin => match self.stdin_fd {
                Some(fd) => input_ready(fd, 0) || {
                    u.input = Some(fd);
                    false
                },
                None => true,
            },
            Pollable::At(t) => {
                let left = t.saturating_sub(self.now(1));
                left == 0 || {
                    let at = Instant::now() + Duration::from_nanos(left).min(WAIT_MAX);
                    u.at = Some(u.at.map_or(at, |x| x.min(at)));
                    false
                }
            }
        }
    }

    fn poll(&mut self, name: &str, a: &[u64; 16], m: &mut dyn GuestMem) -> R {
        let h = a[0] as u32;
        let mut u = Until::default();
        match name {
            "[resource-drop]pollable" => self.p2.drop(h, |r| matches!(r, Res::Pollable(_))),
            "[method]pollable.ready" => {
                let p = *self.p2.pollable(h)?;
                Ok(Served::val(self.ready(p, &mut u) as u64))
            }
            "[method]pollable.block" => {
                let p = *self.p2.pollable(h)?;
                Ok(if self.ready(p, &mut u) { Served::none() } else { Served::Wait(u) })
            }
            _ => {
                let (n, ret) = (a[1] as u32 as usize, a[2] as u32);
                if n == 0 || h % 4 != 0 {
                    return Err(Fault);
                }
                crate::guest::check(m.size(), h, n.saturating_mul(4))?;
                let hs = m.read(h, 4 * n)?;
                let (mut ready, mut k) = (Vec::new(), 0);
                for (i, c) in hs.chunks_exact(4).enumerate() {
                    let p = *self.p2.pollable(u32::from_le_bytes(c.try_into().unwrap()))?;
                    if self.ready(p, &mut u) {
                        ready.extend_from_slice(&(i as u32).to_le_bytes());
                        k += 1;
                    }
                }
                if k == 0 {
                    return Ok(Served::Wait(u));
                }
                let mut l = Lower::new(ret, 4, vec![0; 8]);
                l.list(None, 0, 4, ready, k);
                Ok(Served::Guest(l))
            }
        }
    }

    // --------------------------------------------------------------- wasi:filesystem
    /// result<own<T>, error-code>
    fn own(&mut self, m: &mut dyn GuestMem, ret: u32, r: Result<Res, u64>) -> R {
        let r = match r {
            Ok(x) => Ok(self.p2.new(x)?.to_le_bytes().to_vec()),
            Err(e) => Err(e),
        };
        result(m, ret, 4, r)
    }

    fn files(&mut self, name: &str, a: &[u64; 16], m: &mut dyn GuestMem) -> R {
        let h = a[0] as u32;
        let a32 = |i: usize| a[i] as u32;
        // a step of the client's (D-091) each: the system calls below
        mbox::pass();
        /// the value, or the function's error-code result
        macro_rules! tri {
            ($e:expr, $ret:expr, $off:expr) => {
                match $e {
                    Ok(v) => v,
                    Err(e) => return result(m, $ret, $off, Err(e)),
                }
            };
        }
        let st = &mut self.p2;
        match name {
            "filesystem-error-code" => {
                let c = *st.error(h)?;
                put(m, a32(1), 1, &[1, c]).map(|_| Served::none())
            }
            "[resource-drop]descriptor" => st.drop(h, |r| matches!(r, Res::Desc(_))),
            "[resource-drop]directory-entry-stream" => st.drop(h, |r| matches!(r, Res::Dir(_))),
            "[method]directory-entry-stream.read-directory-entry" => {
                let ret = a32(1);
                match st.entries(h)?.pop() {
                    None => put(m, ret, 4, &rec(5, &[])).map(|_| Served::none()),
                    Some((_, n)) if std::str::from_utf8(&n).is_err() => result(m, ret, 4, Err(25)),
                    Some((t, n)) => {
                        let mut l = Lower::new(ret, 4, rec(20, &[(4, &[1]), (8, &[t])]));
                        l.bytes(None, 12, n);
                        Ok(Served::Guest(l))
                    }
                }
            }
            "[method]descriptor.read-via-stream" => {
                let r = st.file(h)?.map(|f| Res::Input(Input::File(f, a[1])));
                self.own(m, a32(2), r)
            }
            "[method]descriptor.write-via-stream" => {
                let r = st.file(h)?.map(|f| Res::Output(Output::File(f, Some(a[1]))));
                self.own(m, a32(2), r)
            }
            "[method]descriptor.append-via-stream" => {
                let r = st.file(h)?.map(|f| Res::Output(Output::File(f, None)));
                self.own(m, a32(1), r)
            }
            "[method]descriptor.advise" => {
                let r = st.file(h)?.map(|_| ());
                unit(m, a32(4), r)
            }
            "[method]descriptor.sync-data" => {
                let r = sys(unsafe { libc::fdatasync(st.desc(h)?.f.0) });
                unit(m, a32(1), r)
            }
            "[method]descriptor.sync" => {
                let r = sys(unsafe { libc::fsync(st.desc(h)?.f.0) });
                unit(m, a32(1), r)
            }
            "[method]descriptor.get-flags" => result(m, a32(1), 1, Ok(vec![st.desc(h)?.flags as u8])),
            "[method]descriptor.get-type" => {
                let r = fs::fstat(st.desc(h)?.f.0).map(|s| vec![mode_kind(s.st_mode)]);
                result(m, a32(1), 1, r)
            }
            "[method]descriptor.set-size" => {
                let r = st.file(h)?.and_then(|f| sys(unsafe { libc::ftruncate(f.0, a[1] as i64) }));
                unit(m, a32(2), r)
            }
            "[method]descriptor.set-times" => {
                let ts = [timestamp(&a[1..4])?, timestamp(&a[4..7])?];
                let r = sys(unsafe { libc::futimens(st.desc(h)?.f.0, ts.as_ptr()) });
                unit(m, a32(7), r)
            }
            "[method]descriptor.read" => {
                let ret = a32(3);
                let f = tri!(st.file(h)?, ret, 4);
                let b = tri!(pread(f.0, a[1], a[2]), ret, 4);
                let mut l = Lower::new(ret, 4, rec(13, &[(12, &[b.is_empty() as u8])]));
                l.bytes(None, 4, b);
                Ok(Served::Guest(l))
            }
            "[method]descriptor.write" => {
                let (p, n, off, ret) = (a32(1), a32(2) as usize, a[3], a32(4));
                crate::guest::check(m.size(), p, n)?;
                let f = tri!(st.file(h)?, ret, 8);
                let mut put = 0;
                while put < n {
                    let k = (n - put).min(mbox::SYS_STEP);
                    let d = m.read(p + put as u32, k)?;
                    match pwrite(f.0, &d, Some(off.wrapping_add(put as u64))) {
                        Ok(()) => put += k,
                        Err(e) if put == 0 => return result(m, ret, 8, Err(e)),
                        Err(_) => break,
                    }
                }
                result(m, ret, 8, Ok((put as u64).to_le_bytes().to_vec()))
            }
            "[method]descriptor.read-directory" => {
                let r = st.dir(h)?.and_then(|f| fs::read_dir(f.0)).map(|e| {
                    let e = e.into_iter().rev().filter(|(_, _, n)| n != b"." && n != b"..");
                    Res::Dir(e.map(|(_, t, n)| (kind(t), n)).collect())
                });
                self.own(m, a32(1), r)
            }
            "[method]descriptor.create-directory-at" | "[method]descriptor.remove-directory-at"
            | "[method]descriptor.unlink-file-at" => {
                let p = path(m, a[1], a[2])?;
                let op = match name {
                    "[method]descriptor.create-directory-at" => fs::mkdir_at,
                    "[method]descriptor.remove-directory-at" => fs::rmdir_at,
                    _ => fs::unlink_at,
                };
                let r = st.dir(h)?.and_then(|d| op(d.0, &p?));
                unit(m, a32(3), r)
            }
            "[method]descriptor.stat" => {
                let r = fs::fstat(st.desc(h)?.f.0).map(|s| stat(&s));
                result(m, a32(1), 8, r)
            }
            "[method]descriptor.stat-at" => {
                let p = path(m, a[2], a[3])?;
                let r = st.dir(h)?.and_then(|d| fs::stat_at(d.0, &p?, a[1] & 1 != 0)).map(|s| stat(&s));
                result(m, a32(4), 8, r)
            }
            "[method]descriptor.set-times-at" => {
                let p = path(m, a[2], a[3])?;
                let ts = [timestamp(&a[4..7])?, timestamp(&a[7..10])?];
                let r = st.dir(h)?.and_then(|d| fs::set_times_at(d.0, &p?, a[1] & 1 != 0, &ts));
                unit(m, a32(10), r)
            }
            "[method]descriptor.link-at" => {
                let (old, new) = (path(m, a[2], a[3])?, path(m, a[5], a[6])?);
                let (od, nd) = (st.dir(h)?, st.dir(a32(4))?);
                let r = if a[1] & 1 != 0 {
                    Err(fs::EINVAL) // following a symlink there
                } else {
                    od.and_then(|od| fs::link_at(od.0, &old?, nd?.0, &new?))
                };
                unit(m, a32(7), r)
            }
            "[method]descriptor.rename-at" => {
                let (old, new) = (path(m, a[1], a[2])?, path(m, a[4], a[5])?);
                let (od, nd) = (st.dir(h)?, st.dir(a32(3))?);
                let r = od.and_then(|od| fs::rename_at(od.0, &old?, nd?.0, &new?));
                unit(m, a32(6), r)
            }
            "[method]descriptor.symlink-at" => {
                let (old, new) = (path(m, a[1], a[2])?, path(m, a[3], a[4])?);
                let r = st.dir(h)?.and_then(|d| fs::symlink_at(&old?, d.0, &new?));
                unit(m, a32(5), r)
            }
            "[method]descriptor.readlink-at" => {
                let ret = a32(3);
                let p = path(m, a[1], a[2])?;
                let t = tri!(st.dir(h)?.and_then(|d| fs::readlink_at(d.0, &p?, fs::MAX_PATH)), ret, 4);
                if std::str::from_utf8(&t).is_err() {
                    return result(m, ret, 4, Err(25)); // illegal-byte-sequence
                }
                let mut l = Lower::new(ret, 4, vec![0; 12]);
                l.bytes(None, 4, t);
                Ok(Served::Guest(l))
            }
            "[method]descriptor.open-at" => {
                let p = path(m, a[2], a[3])?;
                let (oflags, fl) = (a32(4), a32(5));
                let o = open_flags(a32(1), oflags, fl);
                let r = st.dir(h)?.and_then(|d| fs::open_at(d.0, &p?, o))
                    .map(|(fd, dir)| Res::Desc(Desc { f: Arc::new(File(fd)), dir, flags: fl & 63 }));
                self.own(m, a32(6), r)
            }
            "[method]descriptor.is-same-object" => {
                let (x, y) = (st.desc(h)?.f.0, st.desc(a32(1))?.f.0);
                let id = |fd| fs::fstat(fd).map(|s| (s.st_dev, s.st_ino)).ok();
                Ok(Served::val((id(x).is_some() && id(x) == id(y)) as u64))
            }
            "[method]descriptor.metadata-hash" => {
                let r = fs::fstat(st.desc(h)?.f.0).map(|s| hash(&s));
                result(m, a32(1), 8, r)
            }
            "[method]descriptor.metadata-hash-at" => {
                let p = path(m, a[2], a[3])?;
                let r = st.dir(h)?.and_then(|d| fs::stat_at(d.0, &p?, a[1] & 1 != 0)).map(|s| hash(&s));
                result(m, a32(4), 8, r)
            }
            _ => Err(Fault),
        }
    }
}

/// The results written: the call is served.
pub fn lowered(l: Lower, m: &mut dyn GuestMem) -> HostResult {
    match l.finish(m) {
        Ok(()) => HostResult::Ok(Results::from_slice(&[])),
        Err(Fault) => HostResult::Trap(trap::UNREACHABLE),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fs::{Fs, Preopen};
    use std::sync::Mutex;

    /// Memory with a bump allocator for cabi_realloc from HEAP on.
    struct Mem(Vec<u8>, u32);
    const HEAP: u32 = 4096;
    const RET: u32 = 64;

    impl GuestMem for Mem {
        fn size(&self) -> u32 {
            self.0.len() as u32
        }
        fn read(&mut self, a: u32, n: usize) -> Result<Vec<u8>, Fault> {
            crate::guest::check(self.size(), a, n)?;
            Ok(self.0[a as usize..a as usize + n].to_vec())
        }
        fn write(&mut self, a: u32, d: &[u8]) -> Result<(), Fault> {
            crate::guest::check(self.size(), a, d.len())?;
            self.0[a as usize..a as usize + d.len()].copy_from_slice(d);
            Ok(())
        }
    }

    impl Mem {
        fn u32(&self, a: u32) -> u32 {
            u32::from_le_bytes(self.0[a as usize..a as usize + 4].try_into().unwrap())
        }
        fn u64(&self, a: u32) -> u64 {
            self.u32(a) as u64 | (self.u32(a + 4) as u64) << 32
        }
        /// the list or string whose (address, length) is at `a`
        fn str(&self, a: u32) -> String {
            let (p, n) = (self.u32(a) as usize, self.u32(a + 4) as usize);
            String::from_utf8(self.0[p..p + n].to_vec()).unwrap()
        }
    }

    struct T {
        w: Wasi,
        m: Mem,
        out: Arc<Mutex<Vec<u8>>>,
    }

    fn setup(stdin: &[u8]) -> T {
        let out = Arc::new(Mutex::new(Vec::new()));
        let o = out.clone();
        let w = Wasi::new(vec!["prog".into(), "x y".into()], vec![("A".into(), "b=c".into())], stdin.to_vec(),
                          Box::new(move |b: &[u8]| o.lock().unwrap().extend_from_slice(b)), Box::new(|_: &[u8]| {}));
        T { w, m: Mem(vec![0xEE; 65536], HEAP), out }
    }

    impl T {
        /// Call `f` as the manager does; Err: the trap code (or the exit status).
        fn call(&mut self, f: &str, a: &[u64]) -> Result<u64, u32> {
            let f = FUNCS.iter().find(|x| x.ends_with(f)).unwrap();
            let r = loop {
                match self.w.serve2(f, a, &mut self.m) {
                    Served::Done(r) => break r,
                    Served::Wait(u) => wait(u),
                    Served::Guest(mut l) => {
                        while !l.requests().is_empty() {
                            let at: Vec<u64> = l.requests().iter().map(|r| {
                                let (al, n) = ((r >> 32) as u32, *r as u32);
                                let p = self.m.1.next_multiple_of(al);
                                self.m.1 = p + n;
                                p as u64
                            }).collect();
                            l.given(&at);
                        }
                        break lowered(l, &mut self.m);
                    }
                }
            };
            match r {
                HostResult::Ok(v) => Ok(v.first().copied().unwrap_or(0)),
                HostResult::Trap(c) | HostResult::Exit(c) => Err(c),
                _ => unreachable!(),
            }
        }
        /// A string of the program's at `at`: its (address, length).
        fn put(&mut self, at: u32, s: &str) -> [u64; 2] {
            self.m.write(at, s.as_bytes()).unwrap();
            [at as u64, s.len() as u64]
        }
        /// result<_ or T, error-code> at RET: the error's code, if one
        fn err(&self, off: u32) -> Option<u8> {
            (self.m.0[RET as usize] == 1).then(|| self.m.0[(RET + off) as usize])
        }
    }

    #[test]
    fn names() {
        assert_eq!(func("wasi:io/poll@0.2.12", "poll"), Some("wasi:io/poll#poll"));
        assert_eq!(func("wasi:io/poll@0.3.0", "poll"), None);
        assert_eq!(func("wasi:io/poll", "poll"), None);
        assert_eq!(func("wasi:sockets/tcp@0.2.0", "x"), None);
    }

    #[test]
    fn arguments_and_environment() {
        let mut t = setup(b"");
        t.call("get-arguments", &[RET as u64]).unwrap();
        let (p, n) = (t.m.u32(RET), t.m.u32(RET + 4));
        // the list is allocated before its strings (the canonical ABI's order)
        assert_eq!((p, n), (HEAP, 2));
        assert_eq!((t.m.str(p), t.m.str(p + 8)), ("prog".into(), "x y".into()));
        t.call("get-environment", &[RET as u64]).unwrap();
        let p = t.m.u32(RET);
        assert_eq!((t.m.str(p), t.m.str(p + 8)), ("A".into(), "b=c".into()));
        // a return pointer out of the memory, or misaligned
        assert_eq!(t.call("get-arguments", &[65532]), Err(trap::UNREACHABLE));
        assert_eq!(t.call("get-arguments", &[66]), Err(trap::UNREACHABLE));
    }

    #[test]
    fn many_blocks_go_in_batches() {
        let mut l = Lower::new(RET, 4, vec![0; 8]);
        let k = l.list(None, 0, 4, vec![0; 8 * 40], 40);
        for i in 0..40 {
            l.bytes(Some(k), 8 * i, vec![i as u8; i]);
        }
        let (mut rounds, mut next) = (0, HEAP as u64);
        while !l.requests().is_empty() {
            let r = l.requests();
            assert!(r.len() <= mbox::MAX_RESULTS);
            let at: Vec<u64> = r.iter().map(|r| {
                next += 400;
                assert!(r & 0xFFFF_FFFF <= 400);
                next
            }).collect();
            l.given(&at);
            rounds += 1;
        }
        assert_eq!(rounds, 41usize.div_ceil(mbox::MAX_RESULTS));
        let mut m = Mem(vec![0; 65536], 0);
        l.finish(&mut m).unwrap();
        let p = m.u32(RET);
        assert_eq!((m.u32(p + 8 * 39 + 4), m.0[m.u32(p + 8 * 39) as usize]), (39, 39));
    }

    #[test]
    fn streams_and_handles() {
        let mut t = setup(b"hello");
        let i = t.call("get-stdin", &[]).unwrap();
        t.call("input-stream.read", &[i, 3, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.str(RET + 4)), (0, "hel".into()));
        t.call("input-stream.blocking-read", &[i, 100, RET as u64]).unwrap();
        assert_eq!(t.m.str(RET + 4), "lo");
        t.call("input-stream.read", &[i, 100, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u32(RET + 4)), (1, CLOSED));
        let o = t.call("get-stdout", &[]).unwrap();
        t.call("output-stream.check-write", &[o, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u64(RET + 8)), (0, WRITE_PERMIT));
        let [p, n] = t.put(256, "out");
        t.call("output-stream.write", &[o, p, n, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], &t.out.lock().unwrap()[..]), (0, &b"out"[..]));
        // a handle of another kind, a dropped one, 0
        assert_eq!(t.call("output-stream.check-write", &[i, RET as u64]), Err(trap::UNREACHABLE));
        assert_eq!(t.call("[resource-drop]output-stream", &[o]), Ok(0));
        assert_eq!(t.call("[resource-drop]output-stream", &[o]), Err(trap::UNREACHABLE));
        assert_eq!(t.call("[resource-drop]output-stream", &[0]), Err(trap::UNREACHABLE));
        assert_eq!(t.call("exit-with-code", &[7]), Err(7));
        // not a terminal, then one
        t.call("get-terminal-stdout", &[RET as u64]).unwrap();
        assert_eq!(t.m.0[RET as usize], 0);
        t.w.p2.tty[1] = true;
        t.call("get-terminal-stdout", &[RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u32(RET + 4)), (1, o as u32));
    }

    #[test]
    fn poll_waits_for_the_first() {
        let mut t = setup(b"");
        let long = t.call("subscribe-duration", &[3_600_000_000_000]).unwrap();
        let soon = t.call("subscribe-duration", &[20_000_000]).unwrap();
        assert_eq!(t.call("pollable.ready", &[soon]), Ok(0));
        t.m.put32(256, long as u32).unwrap();
        t.m.put32(260, soon as u32).unwrap();
        let t0 = Instant::now();
        t.call("poll#poll", &[256, 2, RET as u64]).unwrap();
        assert!(t0.elapsed() >= Duration::from_millis(15));
        assert_eq!((t.m.u32(RET + 4), t.m.u32(t.m.u32(RET))), (1, 1));
        t.call("pollable.block", &[soon]).unwrap();
        assert_eq!(t.call("poll#poll", &[256, 0, RET as u64]), Err(trap::UNREACHABLE));
        // live stdin: nothing yet, then input, then its end
        let mut p = [0; 2];
        assert_eq!(unsafe { libc::pipe(p.as_mut_ptr()) }, 0);
        t.w.stdin_fd = Some(p[0]);
        let i = t.call("get-stdin", &[]).unwrap();
        let s = t.call("input-stream.subscribe", &[i]).unwrap();
        assert_eq!(t.call("pollable.ready", &[s]), Ok(0));
        t.call("input-stream.read", &[i, 9, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u32(RET + 8)), (0, 0));
        let h = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(20));
            unsafe {
                libc::write(p[1], b"hi".as_ptr() as _, 2);
                libc::close(p[1]);
            }
        });
        t.call("input-stream.blocking-read", &[i, 9, RET as u64]).unwrap();
        assert_eq!(t.m.str(RET + 4), "hi");
        h.join().unwrap();
        t.call("input-stream.blocking-read", &[i, 9, RET as u64]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u32(RET + 4)), (1, CLOSED));
        assert_eq!(t.call("pollable.ready", &[s]), Ok(1));
        unsafe { libc::close(p[0]) };
    }

    #[test]
    fn file_system() {
        let mut t = setup(b"");
        let top = std::env::temp_dir().join(format!("wpu-p2-{}", std::process::id()));
        std::fs::create_dir_all(&top).unwrap();
        let c = std::ffi::CString::new(top.to_str().unwrap()).unwrap();
        let fd = unsafe { libc::open(c.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY) };
        t.w.fs = Some(Fs::new(vec![Preopen { guest: "/data".into(), host_fd: fd }]));
        t.call("get-directories", &[RET as u64]).unwrap();
        let p = t.m.u32(RET);
        assert_eq!((t.m.u32(RET + 4), t.m.str(p + 4)), (1, "/data".into()));
        let d = t.m.u32(p) as u64;
        let ret = RET as u64;
        // create, write at an offset, append, read back
        let [n, l] = t.put(256, "a.txt");
        t.call("descriptor.open-at", &[d, 0, n, l, 1, 3, ret]).unwrap();
        assert_eq!(t.err(4), None);
        let f = t.m.u32(RET + 4) as u64;
        let [dp, dl] = t.put(300, "0123456789");
        t.call("descriptor.write", &[f, dp, dl, 2, ret]).unwrap();
        assert_eq!((t.err(8), t.m.u64(RET + 8)), (None, 10));
        t.call("descriptor.append-via-stream", &[f, ret]).unwrap();
        let o = t.m.u32(RET + 4) as u64;
        t.call("output-stream.blocking-write-and-flush", &[o, dp, 3, ret]).unwrap();
        assert_eq!(t.m.0[RET as usize], 0);
        t.call("descriptor.read", &[f, 100, 2, ret]).unwrap();
        assert_eq!((t.err(4), t.m.str(RET + 4), t.m.0[RET as usize + 12]), (None, "0123456789012".into(), 0));
        t.call("descriptor.read", &[f, 100, 15, ret]).unwrap();
        assert_eq!((t.m.u32(RET + 8), t.m.0[RET as usize + 12]), (0, 1));
        // a stream from an offset outlives its descriptor
        t.call("descriptor.read-via-stream", &[f, 12, ret]).unwrap();
        let i = t.m.u32(RET + 4) as u64;
        t.call("descriptor.set-times", &[f, 2, 1000, 5, 2, 2000, 6, ret]).unwrap();
        assert_eq!(t.err(1), None);
        t.call("descriptor.stat", &[f, ret]).unwrap();
        assert_eq!((t.err(8), t.m.0[RET as usize + 8], t.m.u64(RET + 16), t.m.u64(RET + 24)), (None, 6, 1, 15));
        assert_eq!((t.m.0[RET as usize + 32], t.m.u64(RET + 40), t.m.u32(RET + 48)), (1, 1000, 5));
        assert_eq!((t.m.0[RET as usize + 56], t.m.u64(RET + 64), t.m.u32(RET + 72)), (1, 2000, 6));
        t.call("descriptor.metadata-hash", &[f, ret]).unwrap();
        let h1 = (t.m.u64(RET + 8), t.m.u64(RET + 16));
        t.call("descriptor.metadata-hash-at", &[d, 0, n, l, ret]).unwrap();
        assert_eq!(h1, (t.m.u64(RET + 8), t.m.u64(RET + 16)));
        assert_eq!(t.call("[resource-drop]descriptor", &[f]), Ok(0));
        t.call("input-stream.read", &[i, 100, ret]).unwrap();
        assert_eq!(t.m.str(RET + 4), "012");
        t.call("input-stream.read", &[i, 100, ret]).unwrap();
        assert_eq!((t.m.0[RET as usize], t.m.u32(RET + 4)), (1, CLOSED));
        // names: errors, links, listing
        t.call("descriptor.create-directory-at", &[d, n, l, ret]).unwrap();
        assert_eq!(t.err(1), Some(7)); // exist
        let [b, bl] = t.put(280, "b");
        t.call("descriptor.symlink-at", &[d, n, l, b, bl, ret]).unwrap();
        assert_eq!(t.err(1), None);
        t.call("descriptor.readlink-at", &[d, b, bl, ret]).unwrap();
        assert_eq!(t.m.str(RET + 4), "a.txt");
        t.call("descriptor.open-at", &[d, 0, b, bl, 0, 1, ret]).unwrap();
        assert_eq!(t.err(4), Some(15)); // loop: a symlink not followed
        t.call("descriptor.stat-at", &[d, 0, b, bl, ret]).unwrap();
        assert_eq!(t.m.0[RET as usize + 8], 5);
        let [u, ul] = t.put(290, "../x");
        t.call("descriptor.open-at", &[d, 1, u, ul, 0, 1, ret]).unwrap();
        assert_eq!(t.err(4), Some(31)); // not-permitted
        t.call("descriptor.read-directory", &[d, ret]).unwrap();
        let e = t.m.u32(RET + 4) as u64;
        let mut names = Vec::new();
        loop {
            t.call("read-directory-entry", &[e, ret]).unwrap();
            assert_eq!(t.err(4), None);
            if t.m.0[RET as usize + 4] == 0 {
                break;
            }
            names.push((t.m.str(RET + 12), t.m.0[RET as usize + 8]));
        }
        names.sort();
        assert_eq!(names, [("a.txt".into(), 6), ("b".into(), 5)]);
        t.call("descriptor.unlink-file-at", &[d, b, bl, ret]).unwrap();
        t.call("descriptor.unlink-file-at", &[d, n, l, ret]).unwrap();
        assert_eq!(t.err(1), None);
        t.call("descriptor.stat-at", &[d, 0, n, l, ret]).unwrap();
        assert_eq!(t.err(8), Some(20)); // no-entry
        // a file operation on a directory; a path that is not UTF-8 traps
        t.call("descriptor.read", &[d, 1, 0, ret]).unwrap();
        assert_eq!(t.err(4), Some(3)); // bad-descriptor
        t.m.write(280, &[0xFF]).unwrap();
        assert_eq!(t.call("descriptor.unlink-file-at", &[d, 280, 1, ret]), Err(trap::UNREACHABLE));
        std::fs::remove_dir(&top).unwrap();
    }
}
