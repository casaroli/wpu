//! The canonical ABI (R3 step B, D-098), as sw/wpu/canon.py has it: values of component
//! types lifted from one program's memory and stack, and lowered into another's.
//!
//! Types come from the converter, resolved (`Ty::parse`). Lifting reads memory
//! (`GuestMem`) and copies the values out (`Val`); lowering gives core values and the
//! blocks its `cabi_realloc` is to allocate, in the ABI's order (`wasi2::Lower`), so
//! the caller asks for them a batch at a time. A pointer out of the memory or
//! misaligned, a discriminant or a char out of range and a string that is not UTF-8
//! are faults: the call traps.

use std::sync::Arc;

use crate::guest::{Fault, GuestMem, check};
use crate::regs::image::{F32, F64, I32, I64};
use crate::wasi2::{Lower, Res, State};

pub const MAX_FLAT_PARAMS: usize = 16;
/// Of an import lowered `async`
const MAX_FLAT_ASYNC_PARAMS: usize = 4;
/// Types nest at most this deep (the converter's own limit is Python's stack)
const MAX_DEPTH: usize = 64;

#[derive(PartialEq)]
pub struct Ty {
    kind: Kind,
    size: u32,
    align: u32,
    /// the core values it takes on the stack
    pub flat: Vec<u8>,
}

#[derive(PartialEq)]
enum Kind {
    Bool,
    /// an integer; signed and narrower than its i32: sign-extended on the stack
    Int { signed: bool },
    F32,
    F64,
    Char,
    Str,
    List(Box<Ty>),
    /// a record or a tuple: the fields at their offsets
    Rec(Vec<(u32, Ty)>),
    /// a variant, option, result or enum: the cases' payloads, at one offset
    Case(Vec<Option<Ty>>, u32),
    Flags(u32),
    /// a resource, by its number in the composition
    Own(u32),
    Borrow(u32),
    /// the readable end of a stream or future
    End(EndTy),
}

/// A stream's or (not `stream`) a future's type; `elem` None: it carries no data.
#[derive(PartialEq, Clone)]
pub struct EndTy {
    pub stream: bool,
    pub elem: Option<Arc<Ty>>,
}

/// A lifted value.
pub enum Val {
    /// an integer, bool, char, flags or a float's bits
    N(u64),
    /// a string, or a list whose elements are copied as they are
    Bytes(Vec<u8>, u32),
    Seq(Vec<Val>),
    Case(u32, Option<Box<Val>>),
    /// a handle's resource
    Res(Res),
    /// the end of a stream or future, by its number (wasi3.rs)
    End(usize),
}

pub struct Func {
    /// the parameters as one tuple
    pub params: Ty,
    pub result: Option<Ty>,
    /// an async function: it may wait
    pub async_: bool,
}

fn up(a: u32, n: u32) -> u32 {
    a.next_multiple_of(n)
}

fn join(a: u8, b: u8) -> u8 {
    match (a, b) {
        _ if a == b => a,
        (I32, F32) | (F32, I32) => I32,
        _ => I64,
    }
}

/// Reads the converter's encoding of types.
pub struct Cur<'a> {
    pub b: &'a [u8],
    pub p: usize,
}

impl<'a> Cur<'a> {
    pub fn take(&mut self, n: usize) -> Result<&'a [u8], String> {
        let e = self.p.checked_add(n).filter(|&e| e <= self.b.len()).ok_or("truncated composition")?;
        let v = &self.b[self.p..e];
        self.p = e;
        Ok(v)
    }
    pub fn u8(&mut self) -> Result<u8, String> {
        Ok(self.take(1)?[0])
    }
    pub fn u32(&mut self) -> Result<u32, String> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
    pub fn str(&mut self) -> Result<String, String> {
        let n = self.u32()? as usize;
        String::from_utf8(self.take(n)?.to_vec()).map_err(|_| "bad string in the composition".into())
    }
    /// A count of things of a byte at least.
    pub fn count(&mut self) -> Result<usize, String> {
        let n = self.u32()? as usize;
        if n > self.b.len() - self.p { Err("bad count in the composition".into()) } else { Ok(n) }
    }
}

impl Ty {
    fn prim(kind: Kind, size: u32, flat: &[u8]) -> Ty {
        Ty { kind, size, align: size, flat: flat.to_vec() }
    }

    fn rec(fields: Vec<Ty>) -> Result<Ty, String> {
        let (mut at, mut align, mut flat, mut fs) = (0u32, 1, Vec::new(), Vec::new());
        for f in fields {
            at = up(at, f.align);
            align = align.max(f.align);
            flat.extend(&f.flat);
            let o = at;
            at = at.checked_add(f.size).filter(|&n| n < 1 << 28).ok_or("a type too large")?;
            fs.push((o, f));
        }
        if flat.len() > 1 << 16 {
            return Err("a type too large".into());
        }
        Ok(Ty { kind: Kind::Rec(fs), size: up(at, align), align, flat })
    }

    fn cases(cs: Vec<Option<Ty>>) -> Result<Ty, String> {
        if cs.is_empty() {
            return Err("a variant without cases".into());
        }
        let disc = if cs.len() <= 1 << 8 { 1 } else if cs.len() <= 1 << 16 { 2 } else { 4 };
        let (mut al, mut size, mut flat) = (1, 0, vec![I32]);
        for t in cs.iter().flatten() {
            al = al.max(t.align);
            size = size.max(t.size);
            for (i, &f) in t.flat.iter().enumerate() {
                match flat.get_mut(i + 1) {
                    Some(x) => *x = join(*x, f),
                    None => flat.push(f),
                }
            }
        }
        let at = up(disc, al);
        Ok(Ty { kind: Kind::Case(cs, at), size: up(at + size, al.max(disc)), align: al.max(disc), flat })
    }

    pub fn parse(c: &mut Cur, nres: u32, depth: usize) -> Result<Ty, String> {
        if depth > MAX_DEPTH {
            return Err("types nested too deep".into());
        }
        let int = |size, signed| {
            Ty::prim(Kind::Int { signed }, size, &[if size == 8 { I64 } else { I32 }])
        };
        let res = |c: &mut Cur| c.u32().and_then(|r| if r < nres { Ok(r) } else { Err("no such resource".into()) });
        Ok(match c.u8()? {
            0 => Ty::prim(Kind::Bool, 1, &[I32]),
            k @ 1..=8 => int(1 << ((k - 1) / 2), k % 2 == 1),
            9 => Ty::prim(Kind::F32, 4, &[F32]),
            10 => Ty::prim(Kind::F64, 8, &[F64]),
            11 => Ty::prim(Kind::Char, 4, &[I32]),
            12 => Ty { kind: Kind::Str, size: 8, align: 4, flat: vec![I32; 2] },
            13 => {
                let t = Ty::parse(c, nres, depth + 1)?;
                Ty { kind: Kind::List(Box::new(t)), size: 8, align: 4, flat: vec![I32; 2] }
            }
            14 => {
                let n = c.count()?;
                Ty::rec((0..n).map(|_| Ty::parse(c, nres, depth + 1)).collect::<Result<_, _>>()?)?
            }
            15 => {
                let n = c.count()?;
                Ty::cases((0..n).map(|_| match c.u8()? {
                    0 => Ok(None),
                    _ => Ty::parse(c, nres, depth + 1).map(Some),
                }).collect::<Result<_, String>>()?)?
            }
            16 => match c.u32()? {
                n @ 1..=32 => Ty::prim(Kind::Flags(n), if n <= 8 { 1 } else if n <= 16 { 2 } else { 4 }, &[I32]),
                n => return Err(format!("flags of {n} labels")),
            },
            17 => Ty::prim(Kind::Own(res(c)?), 4, &[I32]),
            18 => Ty::prim(Kind::Borrow(res(c)?), 4, &[I32]),
            k @ (19 | 20) => {
                let elem = if c.u8()? != 0 { Some(Arc::new(Ty::parse(c, nres, depth + 1)?)) } else { None };
                Ty::prim(Kind::End(EndTy { stream: k == 19, elem }), 4, &[I32])
            }
            k => return Err(format!("type {k}")),
        })
    }

    /// The stream or future this is the type of.
    pub fn end(&self) -> Option<&EndTy> {
        if let Kind::End(e) = &self.kind { Some(e) } else { None }
    }

    /// Numbers (with bool and char): what one component may pass to itself in a stream.
    pub fn number(&self) -> bool {
        matches!(self.kind, Kind::Bool | Kind::Int { .. } | Kind::F32 | Kind::F64 | Kind::Char)
    }

    pub fn size(&self) -> u32 {
        self.size
    }
    pub fn align(&self) -> u32 {
        self.align
    }

    /// Elements any bits of which are a value: copied as they are.
    fn plain(&self) -> bool {
        matches!(self.kind, Kind::Int { .. })
    }
}

impl Func {
    pub fn parse(c: &mut Cur, nres: u32) -> Result<Func, String> {
        let n = c.count()?;
        let ps = (0..n).map(|_| Ty::parse(c, nres, 0)).collect::<Result<_, _>>()?;
        let params = Ty::rec(ps)?;
        let result = if c.u8()? != 0 { Some(Ty::parse(c, nres, 0)?) } else { None };
        Ok(Func { params, result, async_: false })
    }
    pub fn spills_params(&self) -> bool {
        self.params.flat.len() > MAX_FLAT_PARAMS
    }
    pub fn spills_result(&self) -> bool {
        self.result.as_ref().is_some_and(|t| t.flat.len() > 1)
    }
    /// The import's core parameters and results (`lowered`), or the export's.
    pub fn core(&self, lowered: bool) -> (usize, usize) {
        let n = if self.spills_params() { 1 } else { self.params.flat.len() };
        let r = self.result.as_ref().map_or(0, |t| t.flat.len());
        if r <= 1 { (n, r) } else if lowered { (n + 1, 0) } else { (n, 1) }
    }
    /// An import lowered `async` or not: whether its parameters come in memory, and
    /// whether its result goes there.
    pub fn in_memory(&self, async_: bool) -> (bool, bool) {
        if !async_ {
            return (self.spills_params(), self.spills_result());
        }
        (self.params.flat.len() > MAX_FLAT_ASYNC_PARAMS, self.result.as_ref().is_some_and(|t| !t.flat.is_empty()))
    }
    /// The core parameters and results of an import lowered `async`: it returns the
    /// call's state.
    pub fn core_async(&self) -> (usize, usize) {
        let (ps, r) = self.in_memory(true);
        (if ps { 1 } else { self.params.flat.len() } + r as usize, 1)
    }
}

// ------------------------------------------------------------------- lifting
/// The value a primitive's bits are.
fn prim(k: &Kind, v: u64) -> Result<u64, Fault> {
    Ok(match k {
        Kind::Bool => (v != 0) as u64,
        Kind::Char if v >= 0x11_0000 || (0xD800..0xE000).contains(&v) => return Err(Fault),
        Kind::Flags(n) => v & ((1u64 << n) - 1),
        // a NaN is lifted as the canonical one
        Kind::F32 if v & 0x7FFF_FFFF > 0x7F80_0000 => 0x7FC0_0000,
        Kind::F64 if v & (u64::MAX >> 1) > 0x7FF0 << 48 => 0x7FF8 << 48,
        _ => v,
    })
}

fn le(b: &[u8]) -> u64 {
    let mut x = [0; 8];
    x[..b.len()].copy_from_slice(b);
    u64::from_le_bytes(x)
}

/// Lifts from a program: its memory, and its handles (`tab` of the state).
pub struct Lift<'a> {
    pub m: &'a mut dyn GuestMem,
    pub st: &'a mut State,
    pub tab: usize,
}

impl Lift<'_> {
    fn list(&mut self, t: &Ty, p: u32, n: u32) -> Result<Val, Fault> {
        let e = match &t.kind {
            Kind::List(e) => e,
            _ => {
                check(self.m.size(), p, n as usize)?;
                let b = self.m.read(p, n as usize)?;
                return if std::str::from_utf8(&b).is_ok() { Ok(Val::Bytes(b, n)) } else { Err(Fault) };
            }
        };
        self.elems(e, p, n)
    }

    /// `n` values of type `e`, one after the other from `p`.
    pub fn elems(&mut self, e: &Ty, p: u32, n: u32) -> Result<Val, Fault> {
        let bytes = n as usize * e.size as usize;
        if p % e.align != 0 {
            return Err(Fault);
        }
        check(self.m.size(), p, bytes)?;
        let b = self.m.read(p, bytes)?;
        if e.plain() {
            return Ok(Val::Bytes(b, n));
        }
        let z = e.size as usize;
        (0..n as usize).map(|i| self.load(e, &b[i * z..(i + 1) * z])).collect::<Result<_, _>>().map(Val::Seq)
    }

    /// The value whose bytes in memory are `b`.
    fn load(&mut self, t: &Ty, b: &[u8]) -> Result<Val, Fault> {
        Ok(match &t.kind {
            Kind::Str | Kind::List(_) => return self.list(t, le(&b[..4]) as u32, le(&b[4..8]) as u32),
            Kind::Rec(fs) => Val::Seq(fs.iter().map(|(o, f)| self.load(f, &b[*o as usize..][..f.size as usize]))
                                      .collect::<Result<_, _>>()?),
            Kind::Case(cs, at) => {
                let disc = if cs.len() <= 1 << 8 { 1 } else if cs.len() <= 1 << 16 { 2 } else { 4 };
                let i = le(&b[..disc]) as usize;
                match cs.get(i).ok_or(Fault)? {
                    None => Val::Case(i as u32, None),
                    Some(c) => Val::Case(i as u32,
                                         Some(Box::new(self.load(c, &b[*at as usize..][..c.size as usize])?))),
                }
            }
            Kind::Own(r) => Val::Res(self.st.lift_own(self.tab, le(b) as u32, *r)?),
            Kind::Borrow(r) => Val::Res(self.st.lift_borrow(self.tab, le(b) as u32, *r)?),
            Kind::End(e) => Val::End(self.st.lift_end(self.tab, le(b) as u32, e)?),
            k => Val::N(prim(k, le(b))?),
        })
    }

    /// The value of type `t` at `p`.
    pub fn at(&mut self, t: &Ty, p: u32) -> Result<Val, Fault> {
        if p % t.align != 0 {
            return Err(Fault);
        }
        check(self.m.size(), p, t.size as usize)?;
        let b = self.m.read(p, t.size as usize)?;
        self.load(t, &b)
    }

    /// The value whose core values are `v`.
    pub fn flat(&mut self, t: &Ty, v: &[u64]) -> Result<Val, Fault> {
        let lo = |i: usize| v[i] as u32;
        Ok(match &t.kind {
            Kind::Str | Kind::List(_) => return self.list(t, lo(0), lo(1)),
            Kind::Rec(fs) => {
                let mut o = 0;
                let mut out = Vec::with_capacity(fs.len());
                for (_, f) in fs {
                    out.push(self.flat(f, &v[o..o + f.flat.len()])?);
                    o += f.flat.len();
                }
                Val::Seq(out)
            }
            Kind::Case(cs, _) => match cs.get(lo(0) as usize).ok_or(Fault)? {
                None => Val::Case(lo(0), None),
                // (a joined value holds the case's own in its low bits)
                Some(c) => Val::Case(lo(0), Some(Box::new(self.flat(c, &v[1..1 + c.flat.len()])?))),
            },
            Kind::Own(r) => Val::Res(self.st.lift_own(self.tab, lo(0), *r)?),
            Kind::Borrow(r) => Val::Res(self.st.lift_borrow(self.tab, lo(0), *r)?),
            Kind::End(e) => Val::End(self.st.lift_end(self.tab, lo(0), e)?),
            Kind::Bool => Val::N((lo(0) != 0) as u64),
            k => Val::N(prim(k, if t.size == 8 { v[0] } else { v[0] & ((1 << (8 * t.size)) - 1) })?),
        })
    }
}

// ------------------------------------------------------------------- lowering
/// Core values, some of them the addresses of blocks not allocated yet.
#[derive(Default)]
pub struct Flat {
    pub vals: Vec<u64>,
    /// (which value, which block)
    ptrs: Vec<(usize, usize)>,
}

impl Flat {
    /// The values, once `l`'s blocks have addresses.
    pub fn done(mut self, l: &Lower) -> Vec<u64> {
        for (i, k) in self.ptrs {
            self.vals[i] = l.address(k) as u64;
        }
        self.vals
    }
}

/// The program values are lowered into: its handles are `tab` of the state, its
/// component `owner`.
#[derive(Clone, Copy)]
pub struct Into {
    pub tab: usize,
    pub owner: u32,
}

struct Down<'a> {
    st: &'a mut State,
    to: Into,
    l: Lower,
}

impl Down<'_> {
    /// `v` at `off` of block `of` (None: the return area).
    fn store(&mut self, t: &Ty, v: Val, of: Option<usize>, off: usize) -> Result<(), Fault> {
        let n = t.size as usize;
        match (&t.kind, v) {
            (Kind::Str, Val::Bytes(b, k)) => {
                self.l.list(of, off, 1, b, k as usize);
            }
            (Kind::List(e), Val::Bytes(b, k)) => {
                self.l.list(of, off, e.align, b, k as usize);
            }
            (Kind::List(e), Val::Seq(vs)) => {
                let z = e.size as usize;
                let k = self.l.list(of, off, e.align, vec![0; z * vs.len()], vs.len());
                for (i, v) in vs.into_iter().enumerate() {
                    self.store(e, v, Some(k), i * z)?;
                }
            }
            (Kind::Rec(fs), Val::Seq(vs)) => {
                for ((o, f), v) in fs.iter().zip(vs) {
                    self.store(f, v, of, off + *o as usize)?;
                }
            }
            (Kind::Case(cs, at), Val::Case(i, v)) => {
                let disc = if cs.len() <= 1 << 8 { 1 } else if cs.len() <= 1 << 16 { 2 } else { 4 };
                self.l.data(of)[off..off + disc].copy_from_slice(&i.to_le_bytes()[..disc]);
                if let (Some(c), Some(v)) = (&cs[i as usize], v) {
                    self.store(c, *v, of, off + *at as usize)?;
                }
            }
            (_, v @ (Val::Res(_) | Val::End(_))) => {
                let h = self.handle(t, v)?;
                self.l.data(of)[off..off + 4].copy_from_slice(&h.to_le_bytes());
            }
            (_, Val::N(x)) => self.l.data(of)[off..off + n].copy_from_slice(&x.to_le_bytes()[..n]),
            _ => return Err(Fault),
        }
        Ok(())
    }

    fn handle(&mut self, t: &Ty, v: Val) -> Result<u32, Fault> {
        match (&t.kind, v) {
            (Kind::Own(_), Val::Res(v)) => self.st.lower_own(self.to.tab, v),
            (Kind::End(e), Val::End(i)) => self.st.lower_end(self.to.tab, i, e),
            (Kind::Borrow(r), Val::Res(v)) => {
                let own = self.st.defs.get(*r as usize).is_some_and(|d| d.owner == Some(self.to.owner));
                self.st.lower_borrow(self.to.tab, v, own)
            }
            _ => Err(Fault),
        }
    }

    fn push(&mut self, t: &Ty, v: Val, f: &mut Flat) -> Result<(), Fault> {
        match (&t.kind, v) {
            (Kind::Str | Kind::List(_), v) => {
                let (al, e) = match &t.kind {
                    Kind::List(e) => (e.align, Some(e)),
                    _ => (1, None),
                };
                let (k, n) = match v {
                    Val::Bytes(b, n) => (self.l.block(al, b), n as usize),
                    Val::Seq(vs) => {
                        let e = e.ok_or(Fault)?;
                        let (z, n) = (e.size as usize, vs.len());
                        let k = self.l.block(al, vec![0; z * n]);
                        for (i, v) in vs.into_iter().enumerate() {
                            self.store(e, v, Some(k), i * z)?;
                        }
                        (k, n)
                    }
                    _ => return Err(Fault),
                };
                f.ptrs.push((f.vals.len(), k));
                f.vals.extend([0, n as u64]);
            }
            (Kind::Rec(fs), Val::Seq(vs)) => {
                for ((_, t), v) in fs.iter().zip(vs) {
                    self.push(t, v, f)?;
                }
            }
            (Kind::Case(cs, _), Val::Case(i, v)) => {
                let end = f.vals.len() + t.flat.len();
                f.vals.push(i as u64);
                if let (Some(c), Some(v)) = (&cs[i as usize], v) {
                    self.push(c, *v, f)?;
                }
                f.vals.resize(end, 0);
            }
            (_, v @ (Val::Res(_) | Val::End(_))) => {
                let h = self.handle(t, v)?;
                f.vals.push(h as u64);
            }
            (Kind::Int { signed: true }, Val::N(x)) if t.size < 4 => {
                let s = 64 - 8 * t.size;
                f.vals.push(((x << s) as i64 >> s) as u32 as u64);
            }
            (_, Val::N(x)) => f.vals.push(x),
            _ => return Err(Fault),
        }
        Ok(())
    }
}

/// The export's core arguments for the parameters `v`, and the blocks of the callee's
/// memory they need.
pub fn lower_params(f: &Func, v: Val, st: &mut State, to: Into) -> Result<(Flat, Lower), Fault> {
    let mut d = Down { st, to, l: Lower::new(0, 1, Vec::new()) };
    let mut a = Flat::default();
    if f.spills_params() {
        let k = d.l.block(f.params.align, vec![0; f.params.size as usize]);
        d.store(&f.params, v, Some(k), 0)?;
        a.ptrs.push((0, k));
        a.vals.push(0);
    } else {
        d.push(&f.params, v, &mut a)?;
    }
    Ok((a, d.l))
}

/// The import's result `v`: a core value, or (no value) what goes to the caller's
/// return area at `ret`.
pub fn lower_result(t: &Ty, v: Val, ret: Option<u32>, st: &mut State, to: Into)
                    -> Result<(Flat, Lower), Fault> {
    let mut a = Flat::default();
    let area = ret.map_or(0, |_| t.size as usize);
    let mut d = Down { st, to, l: Lower::new(ret.unwrap_or(0), t.align, vec![0; area]) };
    match ret {
        Some(_) => d.store(t, v, None, 0)?,
        None => d.push(t, v, &mut a)?,
    }
    Ok((a, d.l))
}

/// Values of type `e` (`Lift::elems` gave them, or the host) for the buffer at `p`.
pub fn lower_elems(e: &Ty, v: Val, p: u32, st: &mut State, to: Into) -> Result<Lower, Fault> {
    let vs = match v {
        Val::Bytes(b, _) => return Ok(Lower::new(p, e.align, b)),
        Val::Seq(vs) => vs,
        _ => return Err(Fault),
    };
    let z = e.size as usize;
    let mut d = Down { st, to, l: Lower::new(p, e.align, vec![0; z * vs.len()]) };
    for (i, v) in vs.into_iter().enumerate() {
        d.store(e, v, None, i * z)?;
    }
    Ok(d.l)
}

impl Ty {
    /// Whether a value of the type may be at `p`: aligned, in a memory of `size`.
    pub fn fits(&self, p: u32, size: u32) -> Result<(), Fault> {
        if p % self.align != 0 { Err(Fault) } else { check(size, p, self.size as usize) }
    }
}
