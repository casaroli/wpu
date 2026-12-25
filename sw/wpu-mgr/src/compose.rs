//! Compositions (R3 step B, D-098): several programs that call each other through the
//! component model, linked by the converter (sw/wpu/compose.py) into one file, "WPUC".
//!
//! Each program has a context, a memory and a table of handles of its own. All of them
//! are one program to the scheduler (one domain, one turn), and one client process
//! serves them: a call from one to another is a host call of the caller's, and the
//! client (`serve`) lifts its arguments from the caller's memory, lowers them into
//! the callee's, asks the daemon to run the callee's export (mailbox RUN), and brings
//! the result back the same way. The daemon (`CompHost`) only runs functions the image
//! exports, in the program they belong to; it does not look at the types.
//!
//! One mailbox slot is enough: a program calls only programs instantiated before it,
//! so calls nest, and one side of the mailbox waits for the other at every level. A call
//! that waits (WASI 0.3, D-101) is left where it is, and gone on with when nothing runs
//! (wasi3.rs).

use std::cell::RefCell;
use std::sync::Mutex;

use crate::broker::{Answer, Others, Req};
use crate::canon::{Cur, Func};
use crate::daemon::ClientHost;
use crate::guest::GuestMem;
use crate::image::Image;
use crate::mbox::{self, Shared};
use crate::regs::{image::I32, trap};
use crate::wasi::Wasi;
use crate::wasi2::{Lower, ResDef, Served};
use crate::wasi3::{self, Builtin};
use crate::worker::{BrokerMem, Slice, SliceMem};
use crate::wpu::{Host, HostResult, Lends, MAX_GATE_ARGS, Mem, Outcome, Program, Results, Seed};

pub const MAGIC: &[u8; 4] = b"WPUC";
const VERSION: u32 = 5;
/// Programs in a composition, at most: each holds a memory of its own
pub const MAX_PROGS: usize = 16;

/// What an import of a program stands for.
pub enum Target {
    /// a WASI function, `wasi2::FUNCS`'s name for it; None: not served
    Wasi(Option<&'static str>),
    /// a function of another program
    Call(Box<Callee>),
    New(u32),
    Rep(u32),
    Drop(u32),
    // WASI 0.3 (wasi3.rs):
    /// a canonical built-in, and its core parameters and results
    Builtin(Box<Builtin>, (usize, usize)),
    /// the core has it as a global: never called
    Core,
    /// a function `wasi3::FUNCS` names, lowered async or not; None: not served
    Host { f: Option<&'static str>, ty: Box<Func>, async_: bool },
}

/// Function `func` of program `prog`, lifted to type `ty`.
pub struct Callee {
    pub prog: usize,
    pub func: u32,
    pub post: Option<u32>,
    /// lifted async: its callback, and how many values of the task's storage that takes
    /// after its parameters and both give after their result
    pub callback: Option<u32>,
    pub slots: usize,
    /// the caller lowers it async
    pub async_: bool,
    /// the converter's wrapper of it, which checks the values it takes and copies the lists
    /// its caller lends (D-105, D-110): the core may call it with nobody in between, and
    /// the client hands it the arguments as they are
    pub direct: Option<Lends>,
    pub ty: Func,
}

/// Import `import` of a program: function `func` of program `prog`, called by the core
/// itself when it can, with the lists it lends.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Direct {
    pub import: u32,
    pub prog: usize,
    pub func: u32,
    pub lends: Lends,
}

pub struct Prog {
    pub img: Image,
    /// the component it belongs to
    pub owner: u32,
    pub imports: Vec<Target>,
}

pub struct Composition {
    pub progs: Vec<Prog>,
    /// the program that exports wasi:cli/run
    pub start: usize,
    /// a WASI 0.3 program: run, which the client runs as a task, and its callback if it
    /// is lifted async (None: the image names a run that is not async)
    pub task: Option<(u32, Option<u32>)>,
    pub res: Vec<ResDef>,
}

impl Composition {
    pub fn parse(b: &[u8]) -> Result<Composition, String> {
        let mut c = Cur { b, p: 0 };
        if c.take(4)? != MAGIC || c.u32()? != VERSION {
            return Err("not a composition of this version".into());
        }
        let (n, start) = (c.u32()? as usize, c.u32()? as usize);
        if n == 0 || n > MAX_PROGS || start >= n {
            return Err(format!("a composition of {n} programs (at most {MAX_PROGS})"));
        }
        let opt = |v: u32| (v != u32::MAX).then_some(v);
        let (run, callback) = (opt(c.u32()?), opt(c.u32()?));
        let mut res = Vec::new();
        for _ in 0..c.count()? {
            let (owner, name) = (opt(c.u32()?), c.str()?);
            let (p, f) = (opt(c.u32()?), c.u32()?);
            res.push(ResDef { owner, name, dtor: p.map(|p| (p, f)) });
        }
        let nres = res.len() as u32;
        let mut progs: Vec<Prog> = Vec::new();
        for i in 0..n {
            let owner = c.u32()?;
            let len = c.u32()? as usize;
            let img = Image::parse(c.take(len)?)?;
            let mut imports = Vec::new();
            for _ in 0..c.count()? {
                let rid = |c: &mut Cur| c.u32().and_then(|r| if r < nres { Ok(r) } else { Err("no such resource".into()) });
                imports.push(match c.u8()? {
                    0 => {
                        let (iface, name) = (c.str()?, c.str()?);
                        Target::Wasi(crate::wasi2::func(&iface, &name))
                    }
                    1 => {
                        let (prog, func) = (c.u32()? as usize, c.u32()?);
                        let (post, callback) = (opt(c.u32()?), opt(c.u32()?));
                        let (slots, async_, is_async) = (c.u8()? as usize, c.u8()? != 0, c.u8()? != 0);
                        let mut direct = (c.u8()? != 0).then(Lends::default);
                        for k in 0..c.u8()? as usize {
                            let l = direct.as_mut().and_then(|d| d.get_mut(k)).ok_or("a list too many")?;
                            *l = Some((c.u8()?, c.u8()?));
                        }
                        let ty = Func { async_: is_async, ..Func::parse(&mut c, nres)? };
                        if prog >= i {
                            return Err("a program calls one instantiated after it".into());
                        }
                        Target::Call(Box::new(Callee { prog, func, post, callback, slots, async_, direct, ty }))
                    }
                    2 => Target::New(rid(&mut c)?),
                    3 => Target::Rep(rid(&mut c)?),
                    4 => Target::Drop(rid(&mut c)?),
                    5 => {
                        let (b, sig) = Builtin::parse(&mut c, nres)?;
                        Target::Builtin(Box::new(b), sig)
                    }
                    6 => Target::Core,
                    7 => {
                        let (iface, name, async_) = (c.str()?, c.str()?, c.u8()? != 0);
                        let ty = Box::new(Func::parse(&mut c, nres)?);
                        Target::Host { f: wasi3::func(&iface, &name), ty, async_ }
                    }
                    k => return Err(format!("import kind {k}")),
                });
            }
            progs.push(Prog { img, owner, imports });
        }
        let c = Composition { progs, start, task: run.map(|r| (r, callback)), res };
        c.check()?;
        Ok(c)
    }

    /// The core types are those the component types say: the client trusts them when
    /// it lifts and lowers.
    fn check(&self) -> Result<(), String> {
        let exported = |p: &Prog, f: u32| p.img.exports.iter().any(|e| e.kind == 0 && e.index == f);
        for (i, p) in self.progs.iter().enumerate() {
            for (k, t) in p.imports.iter().enumerate() {
                let im = p.img.imports.iter().find(|m| m.wasm_index == k as u32).ok_or("an import too many")?;
                let ft = p.img.types.get(im.type_id as usize).ok_or("bad type")?;
                let is = |np: usize, nr: usize| ft.params.len() == np && ft.results.len() == nr;
                let ok = match t {
                    Target::Wasi(_) | Target::Core => true,
                    Target::Builtin(_, (np, nr)) => is(*np, *nr),
                    Target::Host { ty, async_, .. } => {
                        let (np, nr) = if *async_ { ty.core_async() } else { ty.core(true) };
                        is(np, nr) && np <= mbox::MAX_ARGS
                    }
                    Target::Call(t) => {
                        let (q, ty) = (&self.progs[t.prog], &t.ty);
                        let (np, nr) = if t.async_ { ty.core_async() } else { ty.core(true) };
                        let has = |f: u32, np: usize, nr: usize| {
                            exported(q, f) && np <= mbox::MAX_ARGS && nr <= mbox::MAX_RESULTS
                                && q.img.func(f).is_some_and(|f| (f.1.params.len(), f.1.results.len()) == (np, nr))
                        };
                        let (ep, er) = ty.core(false);
                        // (its storage, for its post-return)
                        let kept = if t.post.is_some() { t.slots } else { 0 };
                        let lifted = match t.callback {
                            None => has(t.func, ep, er + kept),
                            Some(c) => ty.async_ && t.post.is_none() && has(t.func, ep, 1 + t.slots)
                                && has(c, 3 + t.slots, 1 + t.slots),
                        };
                        // the client passes a direct call's arguments on: one type on both
                        // sides, lists that are parameters, nothing that waits or returns late
                        let plain = t.direct.is_none_or(|l| {
                            !t.async_ && !ty.async_ && t.callback.is_none() && t.post.is_none() && nr <= 1 && np <= MAX_GATE_ARGS
                                && q.img.func(t.func).is_some_and(|f| f.1.params == ft.params && f.1.results == ft.results)
                                && l.iter().flatten().all(|&(at, unit)| unit < 8
                                    && ft.params.get(at as usize..at as usize + 2) == Some(&[I32, I32]))
                        });
                        is(np, nr) && np <= mbox::MAX_ARGS && lifted && plain && (ty.async_ || !t.async_)
                            && t.post.is_none_or(|f| has(f, er + kept, 0))
                    }
                    Target::New(r) | Target::Rep(r) => {
                        is(1, 1) && self.res[*r as usize].owner == Some(p.owner)
                    }
                    Target::Drop(r) => is(1, 0) && self.res[*r as usize].dtor.is_none_or(|(q, f)| {
                        self.progs.get(q as usize).is_some_and(|q| exported(q, f)
                            && q.img.func(f).is_some_and(|f| f.1.params == [I32] && f.1.results.is_empty()))
                    }),
                };
                if !ok {
                    return Err(format!("program {i}: import {k} does not fit what it stands for"));
                }
            }
        }
        if let Some((run, callback)) = self.task {
            let q = &self.progs[self.start];
            for (f, n) in [(Some(run), 0), (callback, 3)] {
                let Some(f) = f else { continue };
                if !exported(q, f) || !q.img.func(f).is_some_and(|f| f.1.params == vec![I32; n] && f.1.results == [I32]) {
                    return Err("the composition's task is not a run and its callback".into());
                }
            }
        } else if self.progs[self.start].img.component.as_ref().is_none_or(|c| c.run.is_empty()) {
            return Err("the composition does not say what to run".into());
        }
        Ok(())
    }

    /// The host-call indexes of program `i` that are served.
    pub fn grants(&self, i: usize) -> Vec<u32> {
        self.progs[i].imports.iter().enumerate()
            .filter(|(_, t)| !matches!(t, Target::Wasi(None) | Target::Core | Target::Host { f: None, .. })).map(|(k, _)| k as u32).collect()
    }

    /// Program `i`'s calls of the converter's wrappers (`Callee::direct`).
    pub fn direct(&self, i: usize) -> Vec<Direct> {
        self.progs[i].imports.iter().enumerate().filter_map(|(k, t)| match t {
            Target::Call(c) => c.direct.map(|lends| Direct { import: k as u32, prog: c.prog, func: c.func, lends }),
            _ => None,
        }).collect()
    }

    /// The WASI imports, as `Wasi::bind_names` takes them: index | program << 16.
    pub fn wasi_names(&self) -> Vec<(u32, String)> {
        self.progs.iter().enumerate().flat_map(|(i, p)| p.imports.iter().enumerate().filter_map(move |(k, t)| match t {
            Target::Wasi(Some(f)) => Some(((i << 16 | k) as u32, f.to_string())),
            _ => None,
        })).collect()
    }
}

// --------------------------------------------------------------------- the daemon
/// The programs of a running composition that are not running now.
struct Rest {
    /// None: in a call (`up`, or the one that runs)
    progs: Vec<Option<Box<Program>>>,
    /// the callers, stopped in the host calls that wait for the running one
    up: Vec<(usize, *mut Mem<'static>)>,
}

impl Rest {
    /// Every context a program that does not run still has, given back.
    fn give_all(&mut self, give: &mut dyn FnMut(u32)) -> Result<(), String> {
        for p in self.progs.iter_mut().flatten() {
            if !p.is_parked() {
                give(p.park()?);
            }
        }
        for &(_, m) in &self.up {
            // (the host call that owns it is suspended in `CompHost::go`, below us)
            let m = unsafe { &mut *m };
            if !m.is_parked() {
                give(m.park()?);
            }
        }
        Ok(())
    }

    fn holds(&self) -> bool {
        self.progs.iter().flatten().any(|p| !p.is_parked())
            || self.up.iter().any(|&(_, m)| !unsafe { &*m }.is_parked())
    }
}

/// The host of a composition's programs in the daemon: their host calls go to the
/// client, which has other programs' functions run in between.
pub struct CompHost {
    pub base: ClientHost,
    rest: RefCell<Rest>,
    /// the program that runs
    cur: usize,
    /// how a callee ended, if not by returning: the end of them all
    end: Option<Outcome>,
    /// calls between programs, but those the core made itself
    pub calls: u64,
    /// each program's calls that the core makes when it can (D-105)
    direct: Vec<Vec<Direct>>,
    /// of those that run now as host calls: the caller, the callee, and the lists the one
    /// lends the other (D-110; start and end in the caller's memory)
    lending: Vec<(usize, usize, [(u64, u64); 2])>,
}

impl CompHost {
    pub fn new(base: ClientHost, progs: Vec<Program>, direct: Vec<Vec<Direct>>) -> CompHost {
        CompHost { base, rest: RefCell::new(Rest { progs: progs.into_iter().map(|p| Some(Box::new(p))).collect(),
                                                   up: Vec::new() }),
                   cur: 0, end: None, calls: 0, direct, lending: Vec::new() }
    }

    /// Run `f` on program `i`, which does not run, in a context.
    fn with(&mut self, i: usize, f: &mut dyn FnMut(&mut Program, &mut CompHost) -> Result<Outcome, String>)
            -> Result<Outcome, String> {
        let Some(mut p) = self.rest.borrow_mut().progs.get_mut(i).and_then(Option::take) else {
            return Err(format!("program {i} is in a call"));
        };
        let was = std::mem::replace(&mut self.cur, i);
        let r = match p.resident(self) {
            Ok(true) => {
                let r = f(&mut p, self);
                p.returned();
                if let Ok(Outcome::Done(_)) = r {
                    p.open();
                }
                r
            }
            Ok(false) => Ok(Outcome::Halted),
            Err(e) => Err(e),
        };
        self.cur = was;
        self.rest.borrow_mut().progs[i] = Some(p);
        r
    }

    /// The start functions, then program `start`'s wasi:cli/run; a `task` (WASI 0.3) is
    /// the client's to run (wasi3.rs `Client::main`).
    pub fn run(&mut self, start: usize, task: bool) -> Result<Outcome, String> {
        let n = self.rest.borrow().progs.len();
        for i in 0..n {
            let r = self.with(i, &mut |p, h| p.run_start(h).map(|_| Outcome::Done(Vec::new())));
            if let Some(o) = self.end.take() {
                return Ok(o);
            }
            r?;
        }
        let r = if task {
            self.cur = start;
            match self.go(Req::Call(mbox::TASK, &[]), None) {
                HostResult::Exit(c) => Ok(Outcome::Exit(c)),
                HostResult::Trap(code) => Ok(Outcome::Trap { code, pc: 0 }),
                HostResult::Fail(e) => Err(e),
                _ => Err("the client ended a task otherwise".into()),
            }
        } else {
            self.with(start, &mut |p, h| p.run_main(None, h))
        };
        match self.end.take() {
            Some(o) => Ok(o),
            None => r,
        }
    }

    /// The programs, and the contexts they still have.
    pub fn finish(self) -> (Vec<Program>, u64) {
        let mut r = self.rest.into_inner();
        r.progs.iter_mut().flatten().for_each(|p| p.abandon());
        (r.progs.into_iter().flatten().map(|p| *p).collect(), self.calls)
    }

    /// Serve a host call of the program that runs: the client's answer, after what it
    /// asks for in between. `mem` None: no program runs; the client runs a task of
    /// program `cur`'s.
    fn go(&mut self, req: Req, mut mem: Option<&mut Mem>) -> HostResult {
        let mut first = Some(req);
        // what the function run last returned (None: it was left in a host call), and
        // its program's memory
        let mut ran: (Option<Vec<u64>>, u32, bool) = Default::default();
        loop {
            let ask = {
                let req = first.take().unwrap_or(Req::Ran { out: ran.0.as_deref(), size: ran.1, direct: ran.2 });
                let (rest, me) = (&self.rest, self.cur);
                let mut others = Others {
                    me: me as u32,
                    with: &mut |i, f| {
                        let mut rest = rest.borrow_mut();
                        if let Some(p) = rest.progs.get_mut(i as usize).and_then(Option::as_mut) {
                            p.with_mem(f);
                            return true;
                        }
                        // a caller's, stopped in the host call that waits for this one
                        // (suspended in `go`, below us, like in `give_all`)
                        match rest.up.iter().find(|u| u.0 == i as usize) {
                            Some(&(_, m)) => {
                                f(unsafe { &mut *m });
                                true
                            }
                            None => false,
                        }
                    },
                };
                let base = &mut self.base;
                let mut req = Some(req);
                let mut ask = |m: &mut Mem| {
                    base.ask_with(req.take().unwrap(), m, &mut others, &mut |give| {
                        let _ = rest.borrow_mut().give_all(give);
                    })
                };
                match &mut mem {
                    Some(m) => ask(m),
                    None => {
                        let mut p = rest.borrow_mut().progs[me].take().unwrap();
                        let mut r = None;
                        p.with_mem(&mut |m| r = Some(ask(m)));
                        rest.borrow_mut().progs[me] = Some(p);
                        match r.unwrap() {
                            // (for the task: nobody's host call)
                            Answer::Host(HostResult::Guest(r)) => Answer::Alloc { prog: me as u32, reqs: r.to_vec() },
                            r => r,
                        }
                    }
                }
            };
            let (prog, r) = match ask {
                Answer::Host(r) => return r,
                Answer::Run { prog, func, args } => {
                    self.calls += 1;
                    (prog, self.callee(mem.as_deref_mut(), prog, &mut |p, h| match p.exported(func) {
                        _ if func == mbox::LEFT => p.go_on(&args, h),
                        true if p.is_left() => p.call_above(func, &args, h),
                        true => p.call_index(func, &args, None, h),
                        false => Err(format!("function {func} is not an export")),
                    }))
                }
                Answer::Alloc { prog, reqs } => {
                    (prog, self.callee(mem.as_deref_mut(), prog, &mut |p, h| p.realloc_each(&reqs, h)))
                }
            };
            let out = match r {
                _ if self.end.is_some() => return HostResult::Exit(0), // (`run` has the end)
                Ok(Outcome::Done(v)) => Some(v),
                Ok(Outcome::Left) => None,
                Ok(o) => {
                    self.end = Some(o);
                    return HostResult::Exit(0);
                }
                Err(e) => return HostResult::Fail(e),
            };
            // (what the callee ran in: its memory's size, and whether DDR has it)
            let (mut size, mut direct) = (0, false);
            let mapped = self.base.mapped();
            if let Some(p) = self.rest.borrow_mut().progs[prog as usize].as_mut() {
                p.with_mem(&mut |m| {
                    size = m.size();
                    direct = mapped && m.direct();
                });
            }
            ran = (out, size, direct);
        }
    }

    fn callee(&mut self, mem: Option<&mut Mem>, prog: u32,
              f: &mut dyn FnMut(&mut Program, &mut CompHost) -> Result<Outcome, String>) -> Result<Outcome, String> {
        let me = self.cur;
        let Some(mem) = mem else { return self.with(prog as usize, f) };
        self.rest.borrow_mut().up.push((me, mem as *mut Mem<'_> as *mut Mem<'static>));
        let r = self.with(prog as usize, f);
        self.rest.borrow_mut().up.pop();
        r
    }

    /// The contexts of the programs that do not run, given back; false: one could not
    /// be (it is still held).
    pub fn give_rest(&mut self) -> bool {
        let (rest, base) = (&self.rest, &mut self.base);
        let r = rest.borrow_mut().give_all(&mut |c| base.give_back(c, false));
        if let Err(e) = &r {
            eprintln!("wpu-mgrd: a composition's program not swapped out: {e}");
        }
        r.is_ok()
    }
}

impl Host for CompHost {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        let direct = self.direct.get(self.cur).and_then(|d| d.iter().find(|d| d.import == idx)).copied();
        if let Some(d) = direct {
            // the core may have made the call, and one of the two stopped since: the
            // callee stands still while the client is asked, as in any call
            if let Some(p) = self.rest.borrow_mut().progs[d.prog].as_mut()
                && let Err(e) = p.settle() {
                return HostResult::Fail(e);
            }
            let w = d.lends.map(|l| l.map_or((0, 0), |(at, unit)| {
                let a = |k: usize| args.get(at as usize + k).map_or(0, |v| v & 0xFFFF_FFFF);
                (a(0), a(0) + (a(1) << unit))
            }));
            if w.iter().any(|w| w.1 > GuestMem::size(mem) as u64) {
                self.calls += 1;
                return HostResult::Trap(trap::UNREACHABLE); // (the core does not make such a call)
            }
            self.lending.push((self.cur, d.prog, w));
        }
        let r = self.go(Req::Call(idx, args), Some(mem));
        if direct.is_some() {
            self.lending.pop();
        }
        r
    }
    /// Out of the memory of its caller, which waits in the host call below.
    fn lent(&mut self, k: u32, off: u32, n: u32) -> Option<Vec<u8>> {
        let (caller, (start, end)) = match self.lending.last() {
            Some(l) if l.1 == self.cur => (l.0, *l.2.get(k as usize)?),
            _ => (self.cur, (0, 0)),
        };
        let at = start + off as u64;
        if at + n as u64 > end {
            return None;
        }
        if n == 0 {
            return Some(Vec::new());
        }
        let up = self.rest.borrow().up.iter().rev().find(|u| u.0 == caller)?.1;
        // (suspended in `go`, below us, like in `give_all`)
        GuestMem::read(unsafe { &mut *up }, u32::try_from(at).ok()?, n as usize).ok()
    }
    fn resume(&mut self, at: &[u64], mem: &mut Mem) -> HostResult {
        self.go(Req::Memory(at), Some(mem))
    }
    fn cancelled(&mut self) -> bool {
        self.base.cancelled()
    }
    fn contended(&mut self) -> bool {
        self.base.contended()
    }
    /// The running program gives its context up: so do the others.
    fn give_back(&mut self, ctx: u32, idle: bool) {
        self.give_rest();
        self.base.give_back(ctx, idle);
    }
    /// A context, one more than the others of the composition have, if one is free;
    /// else theirs go back first (it never waits while it holds one).
    fn take(&mut self) -> Option<u32> {
        if self.rest.borrow().holds() {
            if let Some(c) = self.base.take_now() {
                return Some(c);
            }
            if !self.give_rest() {
                return None; // (waiting with a context held could be for ever: the end)
            }
        }
        self.base.take()
    }
    fn releasing(&mut self) -> bool {
        self.base.releasing()
    }
    fn turns_ended(&mut self) -> Option<u64> {
        self.base.turns_ended()
    }
    fn went_idle(&mut self) {
        self.base.went_idle()
    }
    fn paused(&mut self) -> bool {
        self.base.paused()
    }
    fn spawn(&mut self, _seed: Seed, _arg: u32) -> i32 {
        -1
    }
}

// --------------------------------------------------------------------- the client
/// The programs' memories as mapped here, the daemon, and the composition's WASI.
pub struct Client<'a> {
    pub mb: &'a Shared,
    pub comp: &'a Composition,
    pub slices: Vec<Option<Slice>>,
    pub wasi: &'a Mutex<Wasi>,
    pub alive: &'a dyn Fn() -> bool,
    /// each program's memory size, and whether its mapping may be used
    mem: Vec<(u32, bool)>,
    pub(crate) tasks: wasi3::Tasks<'a>,
}

/// The program ended (or the daemon is gone): nothing more to serve.
pub(crate) struct Over;

/// How a call ends that does not return: a trap, or the end of it all.
pub(crate) enum Bad {
    Trap,
    Over,
}

impl From<crate::guest::Fault> for Bad {
    fn from(_: crate::guest::Fault) -> Bad {
        Bad::Trap
    }
}
impl From<Over> for Bad {
    fn from(_: Over) -> Bad {
        Bad::Over
    }
}

impl<'a> Client<'a> {
    pub fn new(mb: &'a Shared, comp: &'a Composition, slices: Vec<Option<Slice>>, wasi: &'a Mutex<Wasi>,
               alive: &'a dyn Fn() -> bool) -> Client<'a> {
        let mem = vec![(0, false); comp.progs.len()];
        let tasks = wasi3::Tasks::new(comp.progs.len());
        Client { mb, comp, slices, wasi, alive, mem, tasks }
    }

    /// Serve the composition's host calls until it ends.
    pub fn serve(&mut self) {
        while self.mb.wait_tick(&[mbox::CALL, mbox::QUIT], self.alive, 50, &mut || {}) == Some(mbox::CALL) {
            if self.one().is_err() {
                return;
            }
        }
    }

    /// `f` on program `p`'s memory; what it wrote is told to the daemon with the next
    /// message.
    pub(crate) fn mem<T>(&mut self, p: usize, f: &mut dyn FnMut(&mut dyn GuestMem, &mut Wasi) -> T) -> T {
        let mut w = self.wasi.lock().unwrap();
        w.p2.select(p);
        let (size, direct) = self.mem[p];
        if let (Some(Slice(base, len)), true) = (self.slices[p], direct)
            && size as u64 <= len {
            let mut m = SliceMem::new(base, size);
            let r = f(&mut m, &mut w);
            m.report(self.mb, p as u32);
            return r;
        }
        f(&mut BrokerMem { mb: self.mb, size, prog: p as u32 }, &mut w)
    }

    /// Ask the daemon to run something in program `p`, serving the calls it makes.
    /// None: the program was left in one that waits.
    fn ask(&mut self, p: usize, state: u32) -> Result<Option<Vec<u64>>, Over> {
        self.mb.m().prog = p as u32;
        self.mb.post(state);
        loop {
            match self.mb.wait_tick(&[mbox::CALL, mbox::RAN, mbox::ALLOCATED, mbox::QUIT], self.alive, 50, &mut || {}) {
                Some(mbox::CALL) => self.one()?,
                Some(mbox::RAN | mbox::ALLOCATED) => {
                    let m = self.mb.m();
                    self.mem[p] = (m.mem_size, m.direct != 0);
                    return Ok((m.nres != mbox::LEFT)
                        .then(|| m.results[..(m.nres as usize).min(mbox::MAX_RESULTS)].to_vec()));
                }
                _ => return Err(Over),
            }
        }
    }

    /// Program `p`'s memory size.
    pub(crate) fn size_of(&self, p: usize) -> u32 {
        self.mem[p].0
    }

    /// Run function `func` of program `p`, or (LEFT) go on with the call it was left in.
    pub(crate) fn run(&mut self, p: usize, func: u32, args: &[u64]) -> Result<Option<Vec<u64>>, Over> {
        let m = self.mb.m();
        m.idx = func;
        m.nargs = args.len() as u32;
        m.args[..args.len()].copy_from_slice(args);
        self.ask(p, mbox::RUN)
    }

    /// `l`'s blocks allocated in program `p` and written.
    pub(crate) fn give(&mut self, p: usize, l: &mut Lower) -> Result<(), Over> {
        loop {
            let req = l.requests();
            if req.is_empty() {
                return Ok(());
            }
            let m = self.mb.m();
            m.nres = req.len() as u32;
            m.results[..req.len()].copy_from_slice(&req);
            let at = self.ask(p, mbox::ALLOC)?.ok_or(Over)?;
            if at.len() != req.len() {
                return Err(Over);
            }
            l.given(&at);
        }
    }

    /// One host call, from the mailbox to its answer.
    fn one(&mut self) -> Result<(), Over> {
        let (p, idx, args) = {
            let m = self.mb.m();
            let p = (m.prog as usize).min(self.comp.progs.len() - 1);
            self.mem[p] = (m.mem_size, m.direct != 0);
            (p, m.idx, m.args[..(m.nargs as usize).min(mbox::MAX_ARGS)].to_vec())
        };
        let comp = self.comp;
        let one = |x: u32| Ok(HostResult::Ok(Results::from_slice(&[x as u64])));
        let (a0, st) = (args.first().copied().unwrap_or(0) as u32, self.wasi);
        if idx != mbox::TASK {
            self.tasks.stack.push(p);
        }
        let r = match comp.progs[p].imports.get(idx as usize) {
            _ if idx == mbox::TASK => match comp.task {
                Some((run, callback)) => self.main(p, run, callback),
                None => Err(Bad::Trap),
            },
            Some(Target::Builtin(f, _)) => self.builtin(p, f, &args),
            Some(Target::Host { f: Some(f), ty, async_ }) => self.host3(p, f, ty, *async_, &args),
            Some(Target::Wasi(Some(_))) => self.wasi_call(p, (p << 16) as u32 | idx, &args),
            Some(Target::Call(t)) => self.cross(p, t, &args),
            Some(Target::New(r)) => st.lock().unwrap().p2.res_new(p, *r, a0).map_err(Bad::from).and_then(one),
            Some(Target::Rep(r)) => st.lock().unwrap().p2.res_rep(p, *r, a0).map_err(Bad::from).and_then(one),
            Some(Target::Drop(r)) => {
                let (rep, dtor) = {
                    let mut w = st.lock().unwrap();
                    (w.p2.res_drop(p, *r, a0).map_err(Bad::from), w.p2.defs[*r as usize].dtor)
                };
                rep.and_then(|rep| {
                    if let (Some(rep), Some((q, f))) = (rep, dtor) {
                        self.run_in(None, q as usize, f, &[rep as u64])?;
                    }
                    Ok(HostResult::Ok(Results::from_slice(&[])))
                })
            }
            _ => Ok(HostResult::Trap(trap::IMPORT_DENIED)),
        };
        if idx != mbox::TASK {
            self.tasks.stack.pop();
        }
        let r = match r {
            Ok(r) => r,
            Err(Bad::Trap) => HostResult::Trap(trap::UNREACHABLE),
            Err(Bad::Over) => return Err(Over),
        };
        self.mb.answer(r);
        self.mb.post(mbox::DONE);
        Ok(())
    }

    fn wasi_call(&mut self, p: usize, idx: u32, args: &[u64]) -> Result<HostResult, Bad> {
        loop {
            mbox::pass();
            match self.mem(p, &mut |m, w| w.serve(idx, args, m)) {
                Served::Done(r) => return Ok(r),
                Served::Wait(u) => {
                    crate::wasi2::wait(u);
                    if !(self.alive)() {
                        return Err(Bad::Over);
                    }
                }
                Served::Guest(mut l) => {
                    self.give(p, &mut l)?;
                    let mut l = Some(l);
                    return Ok(self.mem(p, &mut |m, _| crate::wasi2::lowered(l.take().unwrap(), m)));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // (made by the converter: tests/sw/test_compose.py keeps them up to date)
    const FILES: [&[u8]; 4] = [include_bytes!("../testdata/resource.wpu"), include_bytes!("../testdata/variant.wpu"),
                               include_bytes!("../testdata/task.wpu"), include_bytes!("../testdata/lists.wpu")];

    #[test]
    fn parses_the_converters_files() {
        let c = Composition::parse(FILES[0]).unwrap();
        assert_eq!((c.progs.len(), c.start, c.res.len()), (3, 2, 1));
        assert!(c.res[0].owner == Some(c.progs[1].owner) && c.res[0].dtor.is_some());
        assert_eq!(c.progs[0].owner, c.progs[1].owner);
        assert_eq!(Composition::parse(FILES[1]).unwrap().progs.len(), 2);
        let c = Composition::parse(FILES[3]).unwrap();
        assert!(c.direct(1).iter().any(|d| d.lends.iter().flatten().count() == 2));
    }

    /// The daemon parses what any client sends: a damaged file is refused or parsed,
    /// never a panic.
    #[test]
    fn damaged_files() {
        let mut x = 0x9E37_79B9_7F4A_7C15u64;
        let mut rnd = |n: usize| {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            (x % n as u64) as usize
        };
        let (mut ok, mut no) = (0, 0);
        for f in FILES {
            for n in 0..f.len() {
                assert!(Composition::parse(&f[..n]).is_err());
            }
            for _ in 0..70_000 {
                let mut b = f.to_vec();
                for _ in 0..1 + rnd(4) {
                    let i = rnd(b.len());
                    b[i] = [rnd(256) as u8, 0, 0xFF, b[i] ^ 1 << rnd(8)][rnd(4)];
                }
                if Composition::parse(&b).is_ok() { ok += 1 } else { no += 1 }
            }
        }
        assert!(ok > 1000 && no > 1000, "{ok} parsed, {no} refused");
    }
}
