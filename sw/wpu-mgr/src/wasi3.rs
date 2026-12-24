//! WASI 0.3 in the client (R3 step C): the async canonical ABI and the host functions,
//! as sw/wpu/wasi3.py has them.
//!
//! A WASI 0.3 program starts operations and waits for them: an import lowered `async`
//! returns at once, a stream or future is read and written through its two ends, and
//! `waitable-set.wait` blocks until one of a set has an event. The program itself runs
//! one thing at a time, so `P3` is the specification's state machine (component-model,
//! CanonicalABI.md) with one task to a program: ends, waitable sets and calls that go
//! on are handles in the program's table, and only the host makes progress while it
//! waits. The host's side of a stream or future is a `HostEnd`.
//!
//! `Client::step` moves what can be moved now; `Client::until` steps until there is an
//! event, sleeping until input comes or the next timer, and traps if nothing could ever
//! bring one. The host functions take and return component values (canon.rs), unlike
//! 0.2's, whose lowering is written out.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::canon::{self, EndTy, Func, Lift, Ty, Val};
use crate::compose::{Bad, Client};
use crate::fs;
use crate::guest::{Fault, GuestMem};
use crate::mbox;
use crate::wasi::Wasi;
use crate::wasi2::{self, Desc, File, Input, Output, Res, State, Stop, Until, code};
use crate::wpu::{HostResult, Results};

const BLOCKED: u32 = u32::MAX;
// what became of a copy
const COMPLETED: u32 = 0;
const DROPPED: u32 = 1;
const CANCELLED: u32 = 2;
/// Elements in a buffer, at most
const MAX_LENGTH: u32 = (1 << 28) - 1;
/// Bytes, or directory entries, moved at once
const CHUNK: u32 = 1 << 16;
const ENTRIES: u32 = 64;
// events
const E_SUBTASK: u32 = 1;
const E_STREAM_READ: u32 = 2;
const E_FUTURE_READ: u32 = 4;
// a call's state
const STARTED: u32 = 1;
const RETURNED: u32 = 2;
const CANCELLED_BEFORE_RETURNED: u32 = 4;

/// The 0.3 functions that are served, `interface#name`.
pub const FUNCS: &[&str] = &[
    "wasi:cli/environment#get-arguments",
    "wasi:cli/environment#get-environment",
    "wasi:cli/environment#get-initial-cwd",
    "wasi:cli/exit#exit",
    "wasi:cli/exit#exit-with-code",
    "wasi:cli/stdin#read-via-stream",
    "wasi:cli/stdout#write-via-stream",
    "wasi:cli/stderr#write-via-stream",
    "wasi:cli/terminal-stdin#get-terminal-stdin",
    "wasi:cli/terminal-stdout#get-terminal-stdout",
    "wasi:cli/terminal-stderr#get-terminal-stderr",
    "wasi:clocks/monotonic-clock#now",
    "wasi:clocks/monotonic-clock#get-resolution",
    "wasi:clocks/monotonic-clock#wait-until",
    "wasi:clocks/monotonic-clock#wait-for",
    "wasi:clocks/system-clock#now",
    "wasi:clocks/system-clock#get-resolution",
    "wasi:random/random#get-random-bytes",
    "wasi:random/random#get-random-u64",
    "wasi:random/insecure#get-insecure-random-bytes",
    "wasi:random/insecure#get-insecure-random-u64",
    "wasi:random/insecure-seed#get-insecure-seed",
    "wasi:filesystem/preopens#get-directories",
    "wasi:filesystem/types#[method]descriptor.read-via-stream",
    "wasi:filesystem/types#[method]descriptor.write-via-stream",
    "wasi:filesystem/types#[method]descriptor.append-via-stream",
    "wasi:filesystem/types#[method]descriptor.advise",
    "wasi:filesystem/types#[method]descriptor.sync-data",
    "wasi:filesystem/types#[method]descriptor.get-flags",
    "wasi:filesystem/types#[method]descriptor.get-type",
    "wasi:filesystem/types#[method]descriptor.set-size",
    "wasi:filesystem/types#[method]descriptor.set-times",
    "wasi:filesystem/types#[method]descriptor.read-directory",
    "wasi:filesystem/types#[method]descriptor.sync",
    "wasi:filesystem/types#[method]descriptor.create-directory-at",
    "wasi:filesystem/types#[method]descriptor.stat",
    "wasi:filesystem/types#[method]descriptor.stat-at",
    "wasi:filesystem/types#[method]descriptor.set-times-at",
    "wasi:filesystem/types#[method]descriptor.link-at",
    "wasi:filesystem/types#[method]descriptor.open-at",
    "wasi:filesystem/types#[method]descriptor.readlink-at",
    "wasi:filesystem/types#[method]descriptor.remove-directory-at",
    "wasi:filesystem/types#[method]descriptor.rename-at",
    "wasi:filesystem/types#[method]descriptor.symlink-at",
    "wasi:filesystem/types#[method]descriptor.unlink-file-at",
    "wasi:filesystem/types#[method]descriptor.is-same-object",
    "wasi:filesystem/types#[method]descriptor.metadata-hash",
    "wasi:filesystem/types#[method]descriptor.metadata-hash-at",
];

/// The function an import names, if it is one of a WASI 0.3 interface that is served.
pub fn func(module: &str, name: &str) -> Option<&'static str> {
    let (iface, ver) = module.split_once('@')?;
    if !ver.starts_with("0.3.") {
        return None;
    }
    FUNCS.iter().find(|f| f.split_once('#') == Some((iface, name))).copied()
}

// ------------------------------------------------------------------- the built-ins
/// A canonical built-in, by the specification's opcode for it.
pub struct Builtin {
    op: u8,
    async_: bool,
    /// a stream's or future's: its type; task.return's: the values, as one tuple
    ty: Option<Ty>,
}

impl Builtin {
    /// The built-in, and its core parameters' and results' numbers.
    pub fn parse(c: &mut canon::Cur, nres: u32) -> Result<(Builtin, (usize, usize)), String> {
        let (op, async_) = (c.u8()?, c.u8()? != 0);
        let ty = if c.u8()? != 0 { Some(Ty::parse(c, nres, 0)?) } else { None };
        let end = ty.as_ref().and_then(|t| t.end());
        let sig = match op {
            0x09 => match ty.as_ref().map_or(0, |t| t.flat.len()) {
                n if n > canon::MAX_FLAT_PARAMS => return Err("a task's result too large".into()),
                n => (n, 0),
            },
            0x0E..=0x1B if end.is_none_or(|e| e.stream != (op < 0x15)) => {
                return Err(format!("built-in {op:#x} of another type"));
            }
            0x0E | 0x15 => (0, 1),
            0x0F | 0x10 => (3, 1),
            0x16 | 0x17 => (2, 1),
            0x11 | 0x12 | 0x18 | 0x19 => (1, 1),
            0x13 | 0x14 | 0x1A | 0x1B => (1, 0),
            0x05 | 0x24 | 0x25 => (0, 0),
            0x0C | 0x1F | 0x26 | 0x29 => (0, 1),
            0x06 | 0x2A | 0x2B => (1, 1),
            0x0D | 0x22 | 0x28 => (1, 0),
            0x20 | 0x21 => (2, 1),
            0x23 => (2, 0),
            _ => return Err(format!("built-in {op:#x}")),
        };
        Ok((Builtin { op, async_, ty }, sig))
    }
}

// ------------------------------------------------------------------- the state
/// How an operation ended that a future tells of: an error-code's case.
type Done = Arc<Mutex<Option<Result<(), u8>>>>;

/// The first end is the one that counts.
fn end_it(d: &Done, r: Result<(), u8>) {
    d.lock().unwrap().get_or_insert(r);
}

/// The host's end of a stream or future.
pub enum HostEnd {
    // the program reads
    In(Input, Done),
    /// a directory's entries left, last first
    Entries(Vec<(u8, Vec<u8>)>, Done),
    /// a future: the operation's result
    Result(Done),
    // the program writes
    Out(Output, Done),
}

impl HostEnd {
    /// The program's end is gone.
    fn closed(self) {
        match self {
            HostEnd::In(_, d) | HostEnd::Entries(_, d) | HostEnd::Out(_, d) => end_it(&d, Ok(())),
            HostEnd::Result(_) => {}
        }
    }
}

enum Other {
    /// dropped
    None,
    End(usize),
    Host(HostEnd),
}

#[derive(Clone, Copy, PartialEq)]
enum At {
    Idle,
    Copying,
    Cancelling,
    Done,
}

/// Elements in a program's memory, to be written or read.
#[derive(Clone, Copy)]
struct Buf {
    prog: usize,
    ptr: u32,
    n: u32,
    done: u32,
}

impl Buf {
    fn remain(&self) -> u32 {
        self.n - self.done
    }
    fn at(&self, e: &Option<Arc<Ty>>) -> u32 {
        self.ptr + self.done * e.as_ref().map_or(0, |t| t.size())
    }
}

struct End {
    ty: EndTy,
    readable: bool,
    at: At,
    other: Other,
    buf: Option<Buf>,
}

enum What {
    End(End),
    /// a host function that had not returned: until when; its state; whether the
    /// program knows of its end
    Call { due: Instant, state: u32, told: bool },
}

/// Something a program waits for.
struct Wait {
    prog: usize,
    handle: u32,
    set: Option<usize>,
    /// it has an event: for an end, the elements copied
    event: Option<u32>,
    what: What,
}

/// Things by number.
struct Slab<T>(Vec<Option<T>>, Vec<usize>);

impl<T> Default for Slab<T> {
    fn default() -> Self {
        Slab(Vec::new(), Vec::new())
    }
}

impl<T> Slab<T> {
    fn add(&mut self, x: T) -> usize {
        match self.1.pop() {
            Some(i) => {
                self.0[i] = Some(x);
                i
            }
            None => {
                self.0.push(Some(x));
                self.0.len() - 1
            }
        }
    }
    fn get(&mut self, i: usize) -> Result<&mut T, Fault> {
        self.0.get_mut(i).and_then(Option::as_mut).ok_or(Fault)
    }
    fn take(&mut self, i: usize) -> Option<T> {
        let x = self.0.get_mut(i)?.take()?;
        self.1.push(i);
        Some(x)
    }
}

/// The async state of a composition's programs.
#[derive(Default)]
pub struct P3 {
    waits: Slab<Wait>,
    sets: Slab<Vec<usize>>,
    /// a stream of the host's given to the host: from, to
    pipes: Vec<(HostEnd, HostEnd)>,
    /// what each program's task returned
    returned: Vec<(usize, Option<Val>)>,
    /// backpressure, by program
    pressure: Vec<(usize, u32)>,
}

impl P3 {
    fn end(&mut self, i: usize) -> Result<&mut End, Fault> {
        match &mut self.waits.get(i)?.what {
            What::End(e) => Ok(e),
            _ => Err(Fault),
        }
    }

    fn add_end(&mut self, ty: EndTy, readable: bool, other: Other) -> usize {
        self.waits.add(Wait { prog: 0, handle: 0, set: None, event: None,
                              what: What::End(End { ty, readable, at: At::Idle, other, buf: None }) })
    }

    /// The readable end of a stream or future the host writes; its type comes with the
    /// function's result (`lower_end`).
    fn host_end(&mut self, h: HostEnd) -> Val {
        let ty = EndTy { stream: !matches!(h, HostEnd::Result(_)), elem: None };
        Val::End(self.add_end(ty, true, Other::Host(h)))
    }

    /// The copy got `n` elements far: an event, whose value is settled when taken.
    fn notify(&mut self, i: usize, n: u32) -> Result<(), Fault> {
        self.waits.get(i)?.event = Some(n);
        Ok(())
    }

    fn has_event(&mut self, i: usize) -> bool {
        self.waits.get(i).is_ok_and(|w| w.event.is_some())
    }

    /// Take `i`'s event: its code, handle and value.
    fn take(&mut self, i: usize) -> Result<[u32; 3], Fault> {
        let w = self.waits.get(i)?;
        let n = w.event.take().ok_or(Fault)?;
        let (code, value) = match &mut w.what {
            What::Call { state, told, .. } => {
                *told = true;
                (E_SUBTASK, *state)
            }
            What::End(e) => {
                e.buf = None;
                let gone = matches!(e.other, Other::None);
                let (r, at) = if e.ty.stream {
                    let was = e.at;
                    match gone {
                        true => (DROPPED | n << 4, At::Done),
                        false => (if was == At::Cancelling { CANCELLED } else { COMPLETED } | n << 4, At::Idle),
                    }
                } else if n > 0 {
                    (COMPLETED, At::Done)
                } else if gone {
                    (DROPPED, At::Done)
                } else {
                    (CANCELLED, At::Idle)
                };
                e.at = at;
                (if e.ty.stream { E_STREAM_READ } else { E_FUTURE_READ } + !e.readable as u32, r)
            }
        };
        Ok([code, w.handle, value])
    }

    /// The next event of set `s`.
    fn take_of(&mut self, s: usize) -> Result<Option<[u32; 3]>, Fault> {
        let elems = std::mem::take(self.sets.get(s)?);
        let k = elems.iter().position(|&i| self.has_event(i));
        let mut elems = elems;
        let got = k.map(|k| {
            let i = elems.remove(k); // (the next one first, next time)
            elems.push(i);
            i
        });
        *self.sets.get(s)? = elems;
        got.map(|i| self.take(i)).transpose()
    }

    fn join(&mut self, i: usize, s: Option<usize>) -> Result<(), Fault> {
        if let Some(old) = std::mem::replace(&mut self.waits.get(i)?.set, s) {
            self.sets.get(old)?.retain(|&x| x != i);
        }
        if let Some(s) = s {
            self.sets.get(s)?.push(i);
        }
        Ok(())
    }

    /// An end is gone: its other side learns of it.
    fn drop_end(&mut self, i: usize) -> Result<(), Fault> {
        self.join(i, None)?;
        let w = self.waits.take(i).ok_or(Fault)?;
        let What::End(e) = w.what else { return Err(Fault) };
        match e.other {
            Other::End(o) => {
                let e = self.end(o)?;
                e.other = Other::None;
                if e.at != At::Done && !self.has_event(o) {
                    self.notify(o, 0)?;
                }
            }
            Other::Host(h) => h.closed(),
            Other::None => {}
        }
        Ok(())
    }

    /// A stream the program gave the host to write to `to`; `d` tells how it went.
    fn sink(&mut self, i: usize, to: Output, d: &Done) -> Result<(), Fault> {
        let w = self.waits.take(i).ok_or(Fault)?;
        let What::End(e) = w.what else { return Err(Fault) };
        match e.other {
            Other::End(o) => self.end(o)?.other = Other::Host(HostEnd::Out(to, d.clone())),
            Other::Host(h) => self.pipes.push((h, HostEnd::Out(to, d.clone()))),
            Other::None => end_it(d, Ok(())),
        }
        Ok(())
    }

    /// The ends of program `p` the host has something to do for.
    fn busy(&mut self, p: usize) -> Vec<usize> {
        self.waits.0.iter().enumerate().filter_map(|(i, w)| match w {
            Some(Wait { prog, event: None, what: What::End(End { buf: Some(_), other: Other::Host(_), .. }), .. })
                if *prog == p => Some(i),
            _ => None,
        }).collect()
    }

    /// The host functions of program `p` whose time has come have returned.
    fn returns(&mut self, p: usize) {
        let mut now = None;
        for w in self.waits.0.iter_mut().flatten() {
            if let What::Call { due, state, .. } = &mut w.what
                && w.prog == p && *state == STARTED && *due <= *now.get_or_insert_with(Instant::now) {
                *state = RETURNED;
                w.event = Some(0);
            }
        }
    }
}

impl State {
    /// The type `i` has: the end's.
    fn wait_of(&self, p: usize, h: u32) -> Result<usize, Fault> {
        match self.entry(p, h) {
            Some(Res::Wait(i)) => Ok(*i),
            _ => Err(Fault),
        }
    }

    fn set_of(&self, p: usize, h: u32) -> Result<usize, Fault> {
        match self.entry(p, h) {
            Some(Res::Set(i)) => Ok(*i),
            _ => Err(Fault),
        }
    }

    fn end_of(&mut self, p: usize, h: u32, t: &EndTy, readable: bool) -> Result<usize, Fault> {
        let i = self.wait_of(p, h)?;
        let e = self.p3.end(i)?;
        if e.readable == readable && e.ty == *t { Ok(i) } else { Err(Fault) }
    }

    /// A handle of program `p` for `i`.
    fn handle(&mut self, p: usize, i: usize) -> Result<u32, Fault> {
        let h = self.new_in(p, Res::Wait(i))?;
        let w = self.p3.waits.get(i)?;
        (w.prog, w.handle) = (p, h);
        Ok(h)
    }

    /// Program `p` gives its readable end away.
    pub fn lift_end(&mut self, p: usize, h: u32, t: &EndTy) -> Result<usize, Fault> {
        let i = self.end_of(p, h, t, true)?;
        if self.p3.end(i)?.at != At::Idle || self.p3.waits.get(i)?.set.is_some() {
            return Err(Fault);
        }
        self.take(p, h);
        Ok(i)
    }

    pub fn lower_end(&mut self, p: usize, i: usize, t: &EndTy) -> Result<u32, Fault> {
        let e = self.p3.end(i)?;
        if matches!(e.other, Other::Host(_)) && e.ty.stream == t.stream {
            e.ty = t.clone();
        }
        if e.ty != *t {
            return Err(Fault);
        }
        self.handle(p, i)
    }
}

// ------------------------------------------------------------------- the client
/// What is next for an end the host works on.
enum Next {
    /// nothing now, or it is done
    Over,
    /// these go into the program's buffer, so many elements
    Give(Val, u32),
}

impl Client<'_> {
    fn st<T>(&self, f: impl FnOnce(&mut State) -> Result<T, Fault>) -> Result<T, Bad> {
        Ok(f(&mut self.wasi.lock().unwrap().p2)?)
    }

    /// `v`, `n` values of type `e`, into buffer `b`.
    fn put(&mut self, b: Buf, e: &Option<Arc<Ty>>, v: Val) -> Result<(), Bad> {
        let Some(t) = e else { return Ok(()) };
        let to = canon::Into { tab: b.prog, owner: self.comp.progs[b.prog].owner };
        let mut l = self.st(|s| canon::lower_elems(t, v, b.at(e), s, to))?;
        self.give(b.prog, &mut l)?;
        let mut l = Some(l);
        Ok(self.mem(b.prog, &mut |m, _| l.take().unwrap().finish(m))?)
    }

    /// The host's part of what program `p` waits for, as far as it goes now.
    fn step(&mut self, p: usize) -> Result<(), Bad> {
        let busy = {
            let mut w = self.wasi.lock().unwrap();
            w.p2.p3.returns(p);
            if !w.p2.p3.pipes.is_empty() {
                w.pipes();
            }
            w.p2.p3.busy(p)
        };
        for i in busy {
            mbox::pass();
            if let Next::Give(v, n) = self.mem(p, &mut |m, w| w.step_end(i, m))? {
                let (b, e) = self.st(|s| s.p3.end(i).and_then(|e| Ok((e.buf.ok_or(Fault)?, e.ty.elem.clone()))))?;
                self.put(b, &e, v)?;
                self.st(|s| s.p3.notify(i, n))?;
            }
        }
        Ok(())
    }

    /// Step until `got` gives something; `due`: a time it may, besides the calls'.
    fn until<T>(&mut self, p: usize, due: Option<Instant>,
                got: &mut dyn FnMut(&mut P3) -> Result<Option<T>, Fault>) -> Result<T, Bad> {
        loop {
            self.step(p)?;
            let u = {
                let mut w = self.wasi.lock().unwrap();
                if let Some(x) = got(&mut w.p2.p3)? {
                    return Ok(x);
                }
                w.next(p, due)
            };
            // (a wait that nothing can end)
            wasi2::wait(u.ok_or(Bad::Trap)?);
            if !(self.alive)() {
                return Err(Bad::Over);
            }
            mbox::pass();
        }
    }

    /// The end of `i`'s copy: its value, or BLOCKED.
    fn settled(&mut self, p: usize, i: usize, async_: bool) -> Result<u32, Bad> {
        if !self.st(|s| Ok(s.p3.has_event(i)))? {
            if async_ {
                return Ok(BLOCKED);
            }
            self.until(p, None, &mut |a| Ok(a.has_event(i).then_some(())))?;
        }
        Ok(self.st(|s| s.p3.take(i))?[2])
    }

    /// Read or write `n` elements at `ptr` through the end with handle `h`.
    fn copy(&mut self, p: usize, t: &EndTy, readable: bool, async_: bool, h: u32, ptr: u32, n: u32)
            -> Result<u32, Bad> {
        let i = self.st(|s| s.end_of(p, h, t, readable))?;
        let size = self.size_of(p);
        let b = Buf { prog: p, ptr, n, done: 0 };
        /// what the other side makes of it
        enum Do {
            Nothing,
            Step,
            Move(usize, Buf, u32),
        }
        let to_do = self.st(|s| {
            let a = &mut s.p3;
            let busy = a.waits.get(i)?.set.is_some() && !async_;
            if a.end(i)?.at != At::Idle || busy || n > MAX_LENGTH {
                return Err(Fault);
            }
            if let Some(e) = &t.elem {
                if ptr % e.align() != 0 {
                    return Err(Fault);
                }
                crate::guest::check(size, ptr, (n as usize).checked_mul(e.size() as usize).ok_or(Fault)?)?;
            }
            let event = a.has_event(i);
            let e = a.end(i)?;
            e.at = At::Copying;
            let o = match e.other {
                // (the event came when it was dropped)
                Other::None if event => return Ok(Do::Nothing),
                Other::None => return a.notify(i, 0).map(|_| Do::Nothing),
                Other::Host(_) => {
                    e.buf = Some(b);
                    return Ok(Do::Step);
                }
                Other::End(o) => o,
            };
            let Some(ob) = a.end(o)?.buf else {
                a.end(i)?.buf = Some(b);
                return Ok(Do::Nothing);
            };
            let k = b.remain().min(ob.remain());
            if k > 0 {
                return Ok(Do::Move(o, ob, k));
            }
            if b.remain() > 0 || readable && ob.remain() == 0 {
                a.notify(o, 0)?;
                a.end(o)?.buf = None;
                a.end(i)?.buf = Some(b);
            } else {
                a.notify(i, 0)?;
            }
            Ok(Do::Nothing)
        })?;
        match to_do {
            Do::Nothing => {}
            Do::Step => self.step(p)?,
            Do::Move(o, mut ob, k) => {
                // (between two ends of one component only numbers may go: the specification)
                let owner = |i: usize| self.comp.progs[i].owner;
                if owner(p) == owner(ob.prog) && t.elem.as_ref().is_some_and(|e| !e.number()) {
                    return Err(Bad::Trap);
                }
                let (from, to) = if readable { (ob, b) } else { (b, ob) };
                if let Some(e) = &t.elem {
                    let v = self.mem(from.prog, &mut |m, w| {
                        Lift { m, st: &mut w.p2, tab: from.prog }.elems(e, from.at(&t.elem), k)
                    })?;
                    self.put(to, &t.elem, v)?;
                }
                ob.done += k;
                self.st(|s| {
                    s.p3.notify(i, k)?;
                    s.p3.notify(o, ob.done)?;
                    s.p3.end(o)?.buf = (ob.remain() > 0).then_some(ob);
                    Ok(())
                })?;
            }
        }
        self.settled(p, i, async_)
    }

    /// A canonical built-in, called by program `p`.
    pub(crate) fn builtin(&mut self, p: usize, f: &Builtin, a: &[u64]) -> Result<HostResult, Bad> {
        mbox::pass();
        let x = |i: usize| a.get(i).copied().unwrap_or(0) as u32;
        let end = || f.ty.as_ref().and_then(|t| t.end()).ok_or(Bad::Trap);
        let one = |v: u64| Ok(HostResult::Ok(Results::from_slice(&[v])));
        let none = Ok(HostResult::Ok(Results::from_slice(&[])));
        match f.op {
            // stream.new, future.new: both ends' handles
            0x0E | 0x15 => {
                let t = end()?;
                one(self.st(|s| {
                    let r = s.p3.add_end(t.clone(), true, Other::None);
                    let w = s.p3.add_end(t.clone(), false, Other::End(r));
                    s.p3.end(r)?.other = Other::End(w);
                    Ok(s.handle(p, r)? as u64 | (s.handle(p, w)? as u64) << 32)
                })?)
            }
            0x0F | 0x10 => one(self.copy(p, end()?, f.op == 0x0F, f.async_, x(0), x(1), x(2))? as u64),
            0x16 | 0x17 => one(self.copy(p, end()?, f.op == 0x16, f.async_, x(0), x(1), 1)? as u64),
            // cancel-read, cancel-write
            0x11 | 0x12 | 0x18 | 0x19 => {
                let t = end()?;
                let i = self.st(|s| {
                    let i = s.end_of(p, x(0), t, matches!(f.op, 0x11 | 0x18))?;
                    let busy = s.p3.waits.get(i)?.set.is_some() && !f.async_;
                    if s.p3.end(i)?.at != At::Copying || busy {
                        return Err(Fault);
                    }
                    s.p3.end(i)?.at = At::Cancelling;
                    if !s.p3.has_event(i) {
                        s.p3.notify(i, 0)?;
                    }
                    Ok(i)
                })?;
                one(self.settled(p, i, f.async_)? as u64)
            }
            // drop-readable, drop-writable
            0x13 | 0x14 | 0x1A | 0x1B => {
                let (t, readable) = (end()?, matches!(f.op, 0x13 | 0x1A));
                self.st(|s| {
                    let i = s.end_of(p, x(0), t, readable)?;
                    let at = s.p3.end(i)?.at;
                    if matches!(at, At::Copying | At::Cancelling) || !t.stream && !readable && at != At::Done {
                        return Err(Fault);
                    }
                    s.take(p, x(0));
                    s.p3.drop_end(i)
                })?;
                none
            }
            // waitable-set.new, wait, poll, drop; waitable.join
            0x1F => one(self.st(|s| {
                let k = s.p3.sets.add(Vec::new());
                s.new_in(p, Res::Set(k))
            })? as u64),
            0x20 | 0x21 => {
                let s = self.st(|s| s.set_of(p, x(0)))?;
                let e = if f.op == 0x20 {
                    self.until(p, None, &mut |a| a.take_of(s))?
                } else {
                    self.step(p)?;
                    self.st(|st| st.p3.take_of(s))?.unwrap_or_default()
                };
                if x(1) % 4 != 0 {
                    return Err(Bad::Trap);
                }
                let v = (e[1] as u64 | (e[2] as u64) << 32).to_le_bytes();
                self.mem(p, &mut |m, _| crate::guest::check(m.size(), x(1), 8).and_then(|_| m.write(x(1), &v)))?;
                one(e[0] as u64)
            }
            0x22 => {
                self.st(|s| {
                    let k = s.set_of(p, x(0))?;
                    if !s.p3.sets.get(k)?.is_empty() {
                        return Err(Fault);
                    }
                    s.take(p, x(0));
                    s.p3.sets.take(k);
                    Ok(())
                })?;
                none
            }
            0x23 => {
                self.st(|s| {
                    let i = s.wait_of(p, x(0))?;
                    let k = if x(1) == 0 { None } else { Some(s.set_of(p, x(1))?) };
                    s.p3.join(i, k)
                })?;
                none
            }
            // subtask.cancel, subtask.drop
            0x06 => {
                self.st(|s| {
                    let i = s.wait_of(p, x(0))?;
                    let w = s.p3.waits.get(i)?;
                    match w.what {
                        What::Call { told: false, .. } if w.set.is_none() => Ok(()),
                        _ => Err(Fault),
                    }
                })?;
                self.step(p)?;
                one(self.st(|s| {
                    let i = s.wait_of(p, x(0))?;
                    let w = s.p3.waits.get(i)?;
                    // (the host's calls stop at once)
                    if let (What::Call { state, .. }, None) = (&mut w.what, w.event) {
                        *state = CANCELLED_BEFORE_RETURNED;
                        w.event = Some(0);
                    }
                    s.p3.take(i)
                })?[2] as u64)
            }
            0x0D => {
                self.st(|s| {
                    let i = s.wait_of(p, x(0))?;
                    if !matches!(s.p3.waits.get(i)?.what, What::Call { told: true, .. }) {
                        return Err(Fault);
                    }
                    s.p3.join(i, None)?;
                    s.take(p, x(0));
                    s.p3.waits.take(i);
                    Ok(())
                })?;
                none
            }
            0x09 => {
                let v = match &f.ty {
                    Some(t) if a.len() == t.flat.len() => {
                        Some(self.mem(p, &mut |m, w| Lift { m, st: &mut w.p2, tab: p }.flat(t, a))?)
                    }
                    Some(_) => return Err(Bad::Trap),
                    None => None,
                };
                self.st(|s| {
                    if s.p3.returned.iter().any(|r| r.0 == p) {
                        return Err(Fault);
                    }
                    s.p3.returned.push((p, v));
                    Ok(())
                })?;
                none
            }
            // thread.yield, thread.index: the program has one thread
            0x0C => {
                self.step(p)?;
                one(0)
            }
            0x26 => one(1),
            // (nobody calls into the program: nothing to hold back)
            0x24 | 0x25 => {
                self.st(|s| {
                    let a = &mut s.p3.pressure;
                    let k = a.iter().position(|x| x.0 == p).unwrap_or_else(|| {
                        a.push((p, 0));
                        a.len() - 1
                    });
                    let n = if f.op == 0x24 { a[k].1.checked_add(1) } else { a[k].1.checked_sub(1) };
                    a[k].1 = n.ok_or(Fault)?;
                    Ok(())
                })?;
                none
            }
            // task.cancel, which nobody asked for; threads that resume another, or wait
            // for one to resume them
            _ => Err(Bad::Trap),
        }
    }

    /// Program `p` calls the host's function `f`, of type `ty`.
    pub(crate) fn host3(&mut self, p: usize, f: &'static str, ty: &Func, async_: bool, a: &[u64])
                        -> Result<HostResult, Bad> {
        mbox::pass();
        let (spills, out) = ty.in_memory(async_);
        let np = if async_ { ty.core_async().0 } else { ty.core(true).0 };
        if a.len() != np {
            return Err(Bad::Trap);
        }
        let v = self.mem(p, &mut |m, w| {
            let mut l = Lift { m, st: &mut w.p2, tab: p };
            if spills { l.at(&ty.params, a[0] as u32) } else { l.flat(&ty.params, &a[..ty.params.flat.len()]) }
        })?;
        let size = self.size_of(p);
        let ret = out.then(|| a[np - 1] as u32);
        if let (Some(t), Some(r)) = (&ty.result, ret) {
            t.fits(r, size)?;
        }
        let r = {
            let mut w = self.wasi.lock().unwrap();
            w.p2.select(p);
            *w.calls.entry(f).or_insert(0) += 1;
            let r = w.call3(f, v, size);
            w.p2.host_over(p);
            r?
        };
        let v = match r {
            Ret::Exit(c) => return Ok(HostResult::Exit(c)),
            Ret::Val(v) => Some(v),
            Ret::At(due) if ty.result.is_some() || due.is_none() => return Err(Bad::Trap),
            Ret::At(Some(due)) if due <= Instant::now() => None,
            Ret::At(Some(due)) if async_ => {
                let h = self.st(|s| {
                    let i = s.p3.waits.add(Wait { prog: p, handle: 0, set: None, event: None,
                                                  what: What::Call { due, state: STARTED, told: false } });
                    s.handle(p, i)
                })?;
                return Ok(HostResult::Ok(Results::from_slice(&[(STARTED | h << 4) as u64])));
            }
            Ret::At(due) => {
                self.until(p, due, &mut |_| Ok((due <= Some(Instant::now())).then_some(())))?;
                None
            }
        };
        let mut res = Vec::new();
        match (&ty.result, v) {
            (Some(t), Some(v)) => {
                let to = canon::Into { tab: p, owner: self.comp.progs[p].owner };
                let (fl, mut l) = canon::lower_result(t, v, ret, &mut self.wasi.lock().unwrap().p2, to)?;
                self.give(p, &mut l)?;
                res = fl.done(&l);
                if ret.is_some() || !l.is_empty() {
                    let mut l = Some(l);
                    self.mem(p, &mut |m, _| l.take().unwrap().finish(m))?;
                }
            }
            (None, None) => {}
            _ => return Err(Bad::Trap),
        }
        if async_ {
            res = vec![RETURNED as u64];
        }
        // (a stream the program gave may have been waiting to be read)
        self.step(p)?;
        Ok(HostResult::Ok(Results::from_slice(&res)))
    }

    /// Run program `p`'s `run`, lifted async with a callback: its status.
    pub(crate) fn task(&mut self, p: usize, run: u32, callback: u32) -> Result<HostResult, Bad> {
        let mut r = self.run(p, run, &[])?;
        loop {
            let v = *r.first().ok_or(Bad::Trap)? as u32;
            let e = match v & 0xF {
                0 => break,
                1 => {
                    self.step(p)?;
                    [0; 3]
                }
                2 => {
                    let s = self.st(|s| s.set_of(p, v >> 4))?;
                    self.until(p, None, &mut |a| a.take_of(s))?
                }
                _ => return Err(Bad::Trap),
            };
            mbox::pass();
            r = self.run(p, callback, &e.map(|x| x as u64))?;
        }
        self.st(|s| {
            let k = s.p3.returned.iter().position(|r| r.0 == p).ok_or(Fault)?;
            match s.p3.returned.swap_remove(k).1 {
                // (result, alone or as the tuple of what the task returned)
                Some(Val::Case(c, _)) => Ok(HostResult::Exit(c)),
                Some(Val::Seq(v)) => match v[..] {
                    [Val::Case(c, _)] => Ok(HostResult::Exit(c)),
                    _ => Err(Fault),
                },
                _ => Err(Fault),
            }
        })
    }
}

// ------------------------------------------------------------------- the host's side
/// What a host function gives.
enum Ret {
    Val(Val),
    /// nothing, at that time (None: beyond the clock)
    At(Option<Instant>),
    Exit(u32),
}

/// An errno as the file system's error-code, 0.3's: 0.2's without would-block.
fn code3(errno: u64) -> u8 {
    match code(errno) {
        0 => 0,
        1 => 12, // io
        c => c - 1,
    }
}

fn some(v: Val) -> Val {
    Val::Case(1, Some(Box::new(v)))
}
fn none() -> Val {
    Val::Case(0, None)
}
fn bytes(b: Vec<u8>) -> Val {
    let n = b.len() as u32;
    Val::Bytes(b, n)
}
fn nums(v: &[u64]) -> Val {
    Val::Seq(v.iter().map(|&x| Val::N(x)).collect())
}
fn error(c: u8) -> Val {
    Val::Case(1, Some(Box::new(Val::Case(c as u32, None))))
}
/// result<T, error-code>
fn result(r: Result<Val, u64>) -> Ret {
    Ret::Val(match r {
        Ok(v) => Val::Case(0, Some(Box::new(v))),
        Err(e) => error(code3(e)),
    })
}
/// result<_, error-code>
fn unit(r: Result<(), u64>) -> Ret {
    Ret::Val(r.map_or_else(|e| error(code3(e)), |_| none()))
}

/// descriptor-type, from 0.2's.
fn dtype(k: u8) -> Val {
    match k {
        0 => Val::Case(7, Some(Box::new(none()))), // other
        k => Val::Case(k as u32 - 1, None),
    }
}

fn stat(st: &libc::stat) -> Val {
    let mut v = vec![dtype(wasi2::mode_kind(st.st_mode)), Val::N(st.st_nlink as u64), Val::N(st.st_size as u64)];
    for (s, n) in [(st.st_atime, st.st_atime_nsec), (st.st_mtime, st.st_mtime_nsec), (st.st_ctime, st.st_ctime_nsec)] {
        v.push(some(nums(&[s as u64, n as u64])));
    }
    Val::Seq(v)
}

fn hash(st: &libc::stat) -> Val {
    let h = wasi2::hash(st);
    nums(&[0, 8].map(|i| u64::from_le_bytes(h[i..i + 8].try_into().unwrap())))
}

fn num(v: Option<Val>) -> Result<u64, Fault> {
    match v {
        Some(Val::N(x)) => Ok(x),
        _ => Err(Fault),
    }
}

/// new-timestamp
fn time(v: Option<Val>) -> Result<libc::timespec, Fault> {
    Ok(match v {
        Some(Val::Case(0, _)) => libc::timespec { tv_sec: 0, tv_nsec: libc::UTIME_OMIT },
        Some(Val::Case(1, _)) => libc::timespec { tv_sec: 0, tv_nsec: libc::UTIME_NOW },
        Some(Val::Case(_, Some(v))) => match *v {
            Val::Seq(v) => match v[..] {
                // (a value the kernel refuses, not one of its special ones)
                [Val::N(s), Val::N(n)] => libc::timespec { tv_sec: s as _, tv_nsec: n.min(1_000_000_000) as _ },
                _ => return Err(Fault),
            },
            _ => return Err(Fault),
        },
        _ => return Err(Fault),
    })
}

fn path(v: Option<Val>) -> Result<Result<Vec<u8>, u64>, Fault> {
    match v {
        Some(Val::Bytes(b, _)) if b.len() > fs::MAX_PATH => Ok(Err(fs::ENAMETOOLONG)),
        Some(Val::Bytes(b, _)) if b.contains(&0) => Ok(Err(fs::EINVAL)),
        Some(Val::Bytes(b, _)) => Ok(Ok(b)),
        _ => Err(Fault),
    }
}

impl Wasi {
    /// What to wait for on behalf of program `p`; None: nothing will ever come.
    fn next(&mut self, p: usize, due: Option<Instant>) -> Option<Until> {
        let mut u = Until { input: None, at: due };
        let stdin = |h: &HostEnd| matches!(h, HostEnd::In(Input::Stdin, _));
        for w in self.p2.p3.waits.0.iter().flatten().filter(|w| w.prog == p) {
            match &w.what {
                What::Call { due, state: STARTED, .. } => u.at = Some(u.at.map_or(*due, |a| a.min(*due))),
                What::End(End { buf: Some(_), other: Other::Host(h), .. }) if stdin(h) => u.input = self.stdin_fd,
                _ => {}
            }
        }
        if self.p2.p3.pipes.iter().any(|(from, _)| stdin(from)) {
            u.input = self.stdin_fd;
        }
        // (a pipe between files goes on at once)
        if self.p2.p3.pipes.iter().any(|(from, _)| !stdin(from)) {
            u.at = Some(Instant::now());
        }
        (u.input.is_some() || u.at.is_some()).then_some(u)
    }

    /// Streams of the host's own given to the host: a piece of each.
    fn pipes(&mut self) {
        let mut left = Vec::new();
        for (mut from, mut to) in std::mem::take(&mut self.p2.p3.pipes) {
            if let (HostEnd::In(i, d), HostEnd::Out(o, e)) = (&mut from, &mut to) {
                let r = match self.read_from(i, CHUNK as u64) {
                    Err(Stop::Wait(_)) => Ok(()),
                    Err(Stop::Closed) => Err(Ok(())),
                    Err(Stop::Failed(x)) => Err(Err(x)),
                    Ok(b) => wasi2::write_to(o, &mut self.stdout, &mut self.stderr, &b).map_err(|x| {
                        end_it(e, Err(code3(x)));
                        Ok(())
                    }),
                };
                match r {
                    Ok(()) => left.push((from, to)),
                    Err(r) => {
                        end_it(d, r.map_err(code3));
                        end_it(e, Ok(()));
                    }
                }
            } else {
                from.closed();
                to.closed();
            }
        }
        self.p2.p3.pipes = left;
    }

    /// The host's part of the copy end `i` waits for.
    fn step_end(&mut self, i: usize, m: &mut dyn GuestMem) -> Result<Next, Fault> {
        let e = self.p2.p3.end(i)?;
        let b = e.buf.ok_or(Fault)?;
        let ty = e.ty.clone();
        let Other::Host(mut h) = std::mem::replace(&mut e.other, Other::None) else { return Err(Fault) };
        // the elements moved and that is it; or the stream is over
        let mut over = false;
        let mut give = Next::Over;
        let mut moved = None;
        match &mut h {
            // (a copy of nothing: is it ready?)
            _ if b.remain() == 0 => moved = Some(0),
            HostEnd::In(from, d) => match self.read_from(from, b.remain().min(CHUNK) as u64) {
                Ok(v) => {
                    let n = v.len() as u32;
                    give = Next::Give(Val::Bytes(v, n), n);
                }
                Err(Stop::Wait(_)) => {}
                Err(s) => {
                    end_it(d, if let Stop::Failed(x) = s { Err(code3(x)) } else { Ok(()) });
                    over = true;
                }
            },
            HostEnd::Entries(es, d) => {
                let mut v = Vec::new();
                while v.len() < b.remain().min(ENTRIES) as usize
                    && let Some((t, n)) = es.last() {
                    if std::str::from_utf8(n).is_err() {
                        end_it(d, Err(code3(25))); // illegal-byte-sequence
                        es.clear();
                        break;
                    }
                    v.push(Val::Seq(vec![dtype(*t), bytes(n.clone())]));
                    es.pop();
                }
                if v.is_empty() {
                    end_it(d, Ok(()));
                    over = true;
                } else {
                    let n = v.len() as u32;
                    give = Next::Give(Val::Seq(v), n);
                }
            }
            HostEnd::Result(d) => {
                if let Some(r) = *d.lock().unwrap() {
                    give = Next::Give(Val::Seq(vec![r.map_or_else(error, |_| none())]), 1);
                }
            }
            HostEnd::Out(to, d) => {
                let mut k = 0;
                while k < b.remain() && !over {
                    let n = (b.remain() - k).min(CHUNK);
                    let v = m.read(b.ptr + k, n as usize)?;
                    match wasi2::write_to(to, &mut self.stdout, &mut self.stderr, &v) {
                        Ok(()) => k += n,
                        Err(x) => {
                            end_it(d, Err(code3(x)));
                            over = true;
                        }
                    }
                }
                moved = Some(k);
            }
        }
        // what comes from the host must fit the stream's type
        let bytes = |t: &EndTy| t.elem.as_ref().is_some_and(|e| e.size() == 1 && e.number());
        if matches!(h, HostEnd::In(..) | HostEnd::Out(..)) && !bytes(&ty) {
            return Err(Fault);
        }
        if !over {
            self.p2.p3.end(i)?.other = Other::Host(h);
        }
        if let Some(n) = moved.or(over.then_some(0)) {
            self.p2.p3.notify(i, n)?;
        }
        Ok(give)
    }

    fn desc3(&self, v: Option<Val>) -> Result<&Desc, Fault> {
        let r = match &v {
            Some(Val::Res(Res::Lent(i, h))) => self.p2.entry(*i, *h),
            _ => None,
        };
        match r {
            Some(Res::Desc(d)) => Ok(d),
            _ => Err(Fault),
        }
    }

    /// A stream and the future that tells how it went.
    fn source(&mut self, r: Result<HostEnd, u64>, d: Done) -> Ret {
        let h = r.unwrap_or_else(|e| {
            // (over before it began)
            end_it(&d, Err(code3(e)));
            HostEnd::Entries(Vec::new(), d.clone())
        });
        let a = &mut self.p2.p3;
        Ret::Val(Val::Seq(vec![a.host_end(h), a.host_end(HostEnd::Result(d))]))
    }

    /// The program's stream `v` to `to`: the future that tells how it went.
    fn sink(&mut self, v: Option<Val>, to: Result<Output, u64>) -> Result<Ret, Fault> {
        let Some(Val::End(i)) = v else { return Err(Fault) };
        let d = Done::default();
        match to {
            Ok(to) => self.p2.p3.sink(i, to, &d)?,
            Err(e) => {
                end_it(&d, Err(code3(e)));
                self.p2.p3.drop_end(i)?;
            }
        }
        Ok(Ret::Val(self.p2.p3.host_end(HostEnd::Result(d))))
    }

    /// WASI 0.3 function `f` with the parameters `v`, for the program selected, whose
    /// memory is `size` bytes; a fault traps it.
    fn call3(&mut self, f: &'static str, v: Val, size: u32) -> Result<Ret, Fault> {
        let Val::Seq(v) = v else { return Err(Fault) };
        let mut a = v.into_iter();
        let (iface, name) = f.split_once('#').ok_or(Fault)?;
        let term = |w: &mut Wasi, i: usize, r: Res| {
            Ret::Val(if w.p2.tty[i] { some(Val::Res(r)) } else { none() })
        };
        Ok(match iface {
            "wasi:cli/environment" => Ret::Val(match name {
                "get-arguments" => Val::Seq(self.args.iter().cloned().map(bytes).collect()),
                "get-environment" => Val::Seq(self.env.iter().map(|kv| {
                    let eq = kv.iter().position(|&c| c == b'=').unwrap_or(kv.len());
                    Val::Seq(vec![bytes(kv[..eq].to_vec()), bytes(kv[(eq + 1).min(kv.len())..].to_vec())])
                }).collect()),
                _ => none(),
            }),
            "wasi:cli/exit" => Ret::Exit(match a.next() {
                Some(Val::Case(c, _)) => (c != 0) as u32,
                v => num(v)? as u32 & 0xFF,
            }),
            "wasi:cli/stdin" => {
                let d = Done::default();
                self.source(Ok(HostEnd::In(Input::Stdin, d.clone())), d)
            }
            "wasi:cli/stdout" => return self.sink(a.next(), Ok(Output::Stdout)),
            "wasi:cli/stderr" => return self.sink(a.next(), Ok(Output::Stderr)),
            "wasi:cli/terminal-stdin" => term(self, 0, Res::TermIn),
            "wasi:cli/terminal-stdout" => term(self, 1, Res::TermOut),
            "wasi:cli/terminal-stderr" => term(self, 2, Res::TermOut),
            "wasi:clocks/monotonic-clock" => match name {
                "now" => Ret::Val(Val::N(self.now(1))),
                "get-resolution" => Ret::Val(Val::N(1)),
                _ => {
                    let t = num(a.next())?;
                    let d = if name == "wait-for" { t } else { t.saturating_sub(self.now(1)) };
                    Ret::At(Instant::now().checked_add(Duration::from_nanos(d)))
                }
            },
            "wasi:clocks/system-clock" => Ret::Val(match name {
                "now" => {
                    let t = self.now(0);
                    nums(&[t / 1_000_000_000, t % 1_000_000_000])
                }
                _ => Val::N(1),
            }),
            "wasi:random/random" | "wasi:random/insecure" if name.ends_with("-bytes") => {
                let n = num(a.next())?;
                if n > size as u64 {
                    return Err(Fault);
                }
                Ret::Val(bytes(self.random_bytes(n as usize)))
            }
            "wasi:random/random" | "wasi:random/insecure" | "wasi:random/insecure-seed" => {
                let mut r = || u64::from_le_bytes(self.random_bytes(8).try_into().unwrap());
                Ret::Val(if name == "get-insecure-seed" { nums(&[r(), r()]) } else { Val::N(r()) })
            }
            "wasi:filesystem/preopens" => {
                let dirs: Vec<(i32, Vec<u8>)> =
                    self.fs.iter().flat_map(|f| f.preopens().map(|(d, n)| (d, n.to_vec()))).collect();
                let mut v = Vec::new();
                for (d, n) in dirs {
                    let f = wasi2::dup(d).map_err(|_| Fault)?;
                    let d = Desc { f, dir: true, flags: wasi2::DF_READ | wasi2::DF_MUTATE };
                    v.push(Val::Seq(vec![Val::Res(Res::Desc(d)), bytes(n)]));
                }
                Ret::Val(Val::Seq(v))
            }
            "wasi:filesystem/types" => return self.files3(name, a),
            _ => return Err(Fault),
        })
    }

    fn files3(&mut self, name: &str, mut a: std::vec::IntoIter<Val>) -> Result<Ret, Fault> {
        let name = name.strip_prefix("[method]descriptor.").ok_or(Fault)?;
        let me = a.next();
        let (fd, is_dir, flags) = {
            let d = self.desc3(me)?;
            (d.f.clone(), d.dir, d.flags)
        };
        // the descriptor, for the operations on files, and on paths
        let file = || if is_dir { Err(fs::EBADF) } else { Ok(fd.clone()) };
        let dir = || if is_dir { Ok(fd.0) } else { Err(fs::ENOTDIR) };
        Ok(match name {
            "read-via-stream" => {
                let (d, off) = (Done::default(), num(a.next())?);
                let r = file().map(|f| HostEnd::In(Input::File(f, off), d.clone()));
                self.source(r, d)
            }
            "read-directory" => {
                let d = Done::default();
                let r = dir().and_then(fs::read_dir).map(|e| {
                    let e = e.into_iter().rev().filter(|(_, _, n)| n != b"." && n != b"..");
                    HostEnd::Entries(e.map(|(_, t, n)| (wasi2::kind(t), n)).collect(), d.clone())
                });
                self.source(r, d)
            }
            "write-via-stream" => {
                let (v, off) = (a.next(), num(a.next())?);
                return self.sink(v, file().map(|f| Output::File(f, Some(off))));
            }
            "append-via-stream" => return self.sink(a.next(), file().map(|f| Output::File(f, None))),
            "advise" => unit(file().map(|_| ())),
            "sync-data" => unit(wasi2::sys(unsafe { libc::fdatasync(fd.0) })),
            "sync" => unit(wasi2::sys(unsafe { libc::fsync(fd.0) })),
            "get-flags" => result(Ok(Val::N(flags as u64))),
            "get-type" => result(fs::fstat(fd.0).map(|s| dtype(wasi2::mode_kind(s.st_mode)))),
            "set-size" => {
                let n = num(a.next())?;
                unit(file().and_then(|f| wasi2::sys(unsafe { libc::ftruncate(f.0, n as i64) })))
            }
            "set-times" => {
                let ts = [time(a.next())?, time(a.next())?];
                unit(wasi2::sys(unsafe { libc::futimens(fd.0, ts.as_ptr()) }))
            }
            "create-directory-at" | "remove-directory-at" | "unlink-file-at" => {
                let p = path(a.next())?;
                let op = match name {
                    "create-directory-at" => fs::mkdir_at,
                    "remove-directory-at" => fs::rmdir_at,
                    _ => fs::unlink_at,
                };
                unit(dir().and_then(|d| op(d, &p?)))
            }
            "stat" => result(fs::fstat(fd.0).map(|s| stat(&s))),
            "metadata-hash" => result(fs::fstat(fd.0).map(|s| hash(&s))),
            "stat-at" | "metadata-hash-at" => {
                let (fl, p) = (num(a.next())?, path(a.next())?);
                let r = dir().and_then(|d| fs::stat_at(d, &p?, fl & 1 != 0));
                result(r.map(|s| if name == "stat-at" { stat(&s) } else { hash(&s) }))
            }
            "set-times-at" => {
                let (fl, p) = (num(a.next())?, path(a.next())?);
                let ts = [time(a.next())?, time(a.next())?];
                unit(dir().and_then(|d| fs::set_times_at(d, &p?, fl & 1 != 0, &ts)))
            }
            "link-at" | "rename-at" => {
                let fl = if name == "link-at" { num(a.next())? } else { 0 };
                let old = path(a.next())?;
                let to = self.desc3(a.next())?;
                let to = if to.dir { Ok(to.f.clone()) } else { Err(fs::ENOTDIR) };
                let new = path(a.next())?;
                unit(if fl & 1 != 0 {
                    Err(fs::EINVAL) // following a symlink there
                } else {
                    let op = if name == "link-at" { fs::link_at } else { fs::rename_at };
                    dir().and_then(|d| op(d, &old?, to?.0, &new?))
                })
            }
            "symlink-at" => {
                let (old, new) = (path(a.next())?, path(a.next())?);
                unit(dir().and_then(|d| fs::symlink_at(&old?, d, &new?)))
            }
            "readlink-at" => {
                let p = path(a.next())?;
                result(dir().and_then(|d| fs::readlink_at(d, &p?, fs::MAX_PATH)).and_then(|t| {
                    // (else illegal-byte-sequence)
                    if std::str::from_utf8(&t).is_ok() { Ok(bytes(t)) } else { Err(25) }
                }))
            }
            "open-at" => {
                let (pf, p) = (num(a.next())? as u32, path(a.next())?);
                let (oflags, fl) = (num(a.next())? as u32, num(a.next())? as u32);
                let o = wasi2::open_flags(pf, oflags, fl);
                result(dir().and_then(|d| fs::open_at(d, &p?, o)).map(|(fd, dir)| {
                    Val::Res(Res::Desc(Desc { f: Arc::new(File(fd)), dir, flags: fl & 63 }))
                }))
            }
            "is-same-object" => {
                let other = self.desc3(a.next())?.f.0;
                let id = |fd| fs::fstat(fd).map(|s| (s.st_dev, s.st_ino)).ok();
                Ret::Val(Val::N((id(fd.0).is_some() && id(fd.0) == id(other)) as u64))
            }
            _ => return Err(Fault),
        })
    }
}
