//! The WPU and its contexts, as `sw/wpu/device.py` drives them (`Wpu`, `Device`,
//! `Program`): pools and their allocation, loading an image into a context
//! (instantiation: globals, table, memory), calls, and the host-call loop.
//!
//! Linear memory is reached directly in the DDR buffer, not word by word through
//! the host port. The WPU's cache is write-through, so the protocol is (docs/mgr.md):
//! before the first access in a host call, wait until MCACHE says the write buffer
//! has drained (the stopped context's last stores are then in DDR); after writing,
//! complete the writes and invalidate the cache, before RESUME. If the buffer does
//! not drain in time (other contexts keep storing), that call uses the host port.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::guest::{self, Fault, GuestMem};
use crate::image::{FuncType, Image, vmask};
use crate::regs::{self, *};
use crate::transport::Transport;

pub const PAGE: u64 = 65536;
const POOLS: [&str; 6] = ["CODE_MAX", "STACK_MAX", "CSTACK_MAX", "GLOBALS_MAX", "TABLE_MAX", "MEM_MAX"];
const P_CODE: usize = 0;
const P_STACK: usize = 1;
const P_GLOBALS: usize = 3;
const P_TABLE: usize = 4;
const P_MEM: usize = 5;
// pool -> (region address, bytes per unit, base register)
const POOL_REGS: [(u32, u32, u32); 6] = [
    (CODE, 1, r::CODE_BASE),
    (STACK, 8, r::STACK_BASE),
    (CSTACK, 8, r::CSTACK_BASE),
    (GLOBALS, 8, r::GLOBALS_BASE),
    (TABLE, 8, r::TABLE_BASE),
    (MEM, 1, r::MEM_BASE),
];
const POOL_CAPS: [u32; 6] = [g::CODE_MAX, g::STACK_MAX, g::CSTACK_MAX, g::GLOBALS_MAX, g::TABLE_MAX, g::MEM_MAX];

/// First-fit allocator over one pool (units: bytes or slots).
struct Pool {
    size: u32,
    align: u32,
    used: Vec<(u32, u32)>, // (base, size), sorted
}

impl Pool {
    fn alloc(&mut self, n: u32) -> Option<u32> {
        let mut pos = 0u32;
        for (i, &(b, s)) in self.used.iter().enumerate() {
            if b - pos >= n {
                if n > 0 {
                    self.used.insert(i, (pos, n));
                }
                return Some(pos);
            }
            pos = (b + s).div_ceil(self.align) * self.align;
        }
        if self.size.checked_sub(pos)? >= n {
            if n > 0 {
                self.used.push((pos, n));
            }
            return Some(pos);
        }
        None
    }
    fn free(&mut self, b: u32) {
        self.used.retain(|&(x, _)| x != b);
    }
}

struct Shared {
    pools: Vec<Pool>,
    /// code regions shared by contexts running the same code: code -> (base, users)
    code: HashMap<Arc<[u8]>, (u32, u32)>,
}

/// Scheduling quantum the manager sets (D-046; `tools/board/quantum.py`).
pub const QUANTUM: u32 = 256;

pub struct Wpu {
    pub t: Arc<dyn Transport>,
    pub nctx: u32,
    pub caps: [u32; 6],
    sh: Mutex<Shared>,
    /// the stop interrupt (D-069), when the daemon took it; else waits spin
    pub irq: std::sync::OnceLock<Arc<crate::irq::Irq>>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Outcome {
    Done(Vec<u64>),
    Trap { code: u32, pc: u32 },
    /// a host function asked to stop the program (WASI proc_exit)
    Exit(u32),
    Halted,
    Preempted,
}

/// A host function: arguments, the context's memory; results, or a stop.
pub enum HostResult {
    Ok(Vec<u64>),
    Exit(u32),
    Trap(u32),
    /// the host could not serve it (a worker died): the call fails in the manager
    Fail(String),
}

impl Wpu {
    pub fn open(t: Arc<dyn Transport>) -> Result<Wpu, String> {
        let g = |a| t.read(REG | a);
        if g(g::ID) != CORE_ID {
            return Err(format!("no WPU at the host port (ID {:#x})", g(g::ID)));
        }
        if g(g::VERSION) != VERSION {
            return Err(format!("WPU host map version {}, this manager knows {VERSION}", g(g::VERSION)));
        }
        // This manager owns the WPU from now on: stop what an earlier manager left
        // running, then point the DDR window at our buffer (an earlier manager's buffer
        // may have gone back to the kernel) and drop the cache's lines of the old one.
        let nctx = g(g::NCTX);
        for c in 0..nctx {
            let st = REG | CTX_REGS | c << 8;
            if t.read(st | r::STATE) == S_RUNNING {
                t.write(st | r::CMD, CMD_HALT);
                if !t.wait_stop(c, Duration::from_secs(1)) {
                    return Err(format!("context {c} does not stop"));
                }
            }
            t.write(st | r::STATE, S_READY);
            t.write(st | r::CAP_LO, 0);
            t.write(st | r::CAP_HI, 0);
        }
        while g(g::FILL_BUSY) != 0 {}
        let (base, size) = t.ddr_window();
        let size = size.min(g(g::MEM_WIN) as u64) & !63;
        if base & 63 != 0 || base + size > 1 << 32 {
            return Err(format!("memory buffer at {base:#x} is not usable as the DDR window"));
        }
        t.write(REG | g::DDR_BASE, base as u32);
        t.write(REG | g::DDR_SIZE, size as u32);
        t.write(REG | g::MCACHE, 1);
        // instructions per slice: 4.6 cycles per switch cost 1.3 % at 256 with 8
        // contexts (board, D-046); a context waits at most ~22 us for its turn
        t.write(REG | g::QUANTUM, QUANTUM);
        let mut caps = [0u32; 6];
        for (i, a) in POOL_CAPS.iter().enumerate() {
            caps[i] = g(*a);
        }
        caps[P_MEM] = caps[P_MEM].min(g(g::DDR_SIZE));
        let pools = caps.iter().enumerate()
            .map(|(i, &s)| Pool { size: s, align: match i { P_CODE => 4, P_MEM => PAGE as u32, _ => 1 }, used: vec![] })
            .collect();
        Ok(Wpu { nctx, caps, t, sh: Mutex::new(Shared { pools, code: HashMap::new() }), irq: Default::default() })
    }

    pub fn g(&self, a: u32) -> u32 {
        self.t.read(REG | a)
    }

    /// Wait until context `ctx` is not RUNNING (on the interrupt, if taken); false
    /// after `timeout`.
    pub fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        match self.irq.get() {
            Some(i) => i.wait_stop(ctx, timeout),
            None => self.t.wait_stop(ctx, timeout),
        }
    }
}

/// Sizes a program asks for.
#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub stack_slots: u32,
    pub call_depth: u32,
    pub max_pages: u32,
}

impl Default for Limits {
    fn default() -> Self {
        Limits { stack_slots: 2048, call_depth: 128, max_pages: 64 }
    }
}

/// A module instantiated in one hardware context.
pub struct Program {
    pub wpu: Arc<Wpu>,
    pub img: Image,
    pub ctx: u32,
    rbase: u32,
    bases: [u32; 6],
    sizes: [u32; 6],
    code_key: Option<Arc<[u8]>>,
    mem_max_pages: u32,
    generation: u32,
    granted: u64,
    /// data segments dropped by data.drop (memory.init, D-068)
    dropped: Vec<bool>,
    /// element segments dropped by elem.drop (table.init)
    edropped: Vec<bool>,
    /// host-call index -> its result types
    rtypes: HashMap<u32, Vec<u8>>,
    pub host_calls: u64,
    pub host_ns: u64,
    pub port_fallbacks: u64,
}

pub trait Host {
    /// Serve host call `idx` (an import's Wasm function index) with `args`; `mem`
    /// is the context's linear memory.
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult;
    /// The program's owner is gone (a client closed its connection): halt it.
    fn cancelled(&mut self) -> bool {
        false
    }
    /// The program's owner is stopped (SIGSTOP, Ctrl-Z, a debugger): the context
    /// is halted until it continues, then resumed where it stopped.
    fn paused(&mut self) -> bool {
        false
    }
}

impl Program {
    /// Allocate a context's regions for `img`, load it and run its start function.
    /// `grants`: the host-call indexes (import function indexes) the host serves.
    pub fn new(wpu: Arc<Wpu>, img: Image, ctx: u32, grants: &[u32], lim: Limits)
               -> Result<Program, String> {
        if uses_internal(&img, regs::image::FLOAT_NAME) {
            return Err("image computes floats in the host (converted with host_float); \
                        the native manager runs floats on the core only".into());
        }
        let (min_pages, max_pages) = match img.memory {
            Some((mn, mx)) => {
                let pages = lim.max_pages.max(mn);
                (mn, mx.unwrap_or(65536).min(pages))
            }
            None => (0, 0),
        };
        if min_pages > max_pages {
            return Err(format!("module needs {min_pages} pages; the manager allows {max_pages}"));
        }
        let region_pages = if img.memory.is_some() { lim.max_pages.max(min_pages) } else { 0 };
        let code_len = (img.code.len() as u32).div_ceil(4) * 4;
        let sizes = [code_len, lim.stack_slots, lim.call_depth, img.globals.len() as u32,
                     table_reserve(&img),
                     u32::try_from(region_pages as u64 * PAGE).map_err(|_| "memory too large")?];
        let rbase = REG | CTX_REGS | ctx << 8;
        let mut p = Program { wpu: wpu.clone(), img, ctx, rbase, bases: [0; 6], sizes, code_key: None,
                              mem_max_pages: max_pages, generation: 0, granted: 0, dropped: Vec::new(), edropped: Vec::new(), rtypes: HashMap::new(),
                              host_calls: 0, host_ns: 0, port_fallbacks: 0 };
        if ctx >= wpu.nctx {
            return Err(format!("no context {ctx} (the WPU has {})", wpu.nctx));
        }
        let code: Arc<[u8]> = {
            let mut c = p.img.code.clone();
            c.resize(code_len as usize, 0);
            c.into()
        };
        let write_code = p.allocate(code.clone())?;
        p.stop_and_ready();
        for (i, &(_, _, breg)) in POOL_REGS.iter().enumerate() {
            p.set(breg, p.bases[i]); // also clears the region's limit
        }
        let t = &wpu.t;
        if write_code {
            let words: Vec<u32> = code.chunks(4).map(|c| u32::from_le_bytes(c.try_into().unwrap())).collect();
            t.write_block(p.region(P_CODE), &words);
        }
        p.set(r::CODE_LEN, p.img.code.len() as u32);
        // instantiation (Wasm 2.0 order: elements, data, start)
        let globals: Vec<u64> = p.img.globals.iter().map(|g| g.init).collect();
        p.wr64_block(p.region(P_GLOBALS), &globals);
        p.set(r::N_GLOBALS, globals.len() as u32);
        // the region may be larger, for table.grow up to the table's maximum (D-068)
        let mut table = vec![(regs::image::NULL_PC, regs::image::NULL_TYPE);
                             p.img.table_size.unwrap_or(0) as usize];
        for (off, es) in &p.img.elems {
            let o = *off as usize;
            if o + es.len() > table.len() {
                return Err("instantiation: element segment out of the table".into());
            }
            table[o..o + es.len()].copy_from_slice(es);
        }
        let tw: Vec<u64> = table.iter().map(|&(pc, tid)| pc as u64 | (tid as u64) << 32).collect();
        p.wr64_block(p.region(P_TABLE), &tw);
        p.set(r::TABLE_LEN, table.len() as u32);
        let n = min_pages as u64 * PAGE;
        p.set(r::MEM, n as u32);
        p.fill_zero(0, n as u32); // the region may hold an earlier tenant's data
        for (off, d) in &p.img.data {
            if *off as u64 + d.len() as u64 > n {
                return Err("instantiation: data segment out of memory".into());
            }
        }
        {
            let segs = p.img.data.clone();
            let mut m = Mem::begin(&mut p);
            for (off, d) in &segs {
                m.write(*off, d).map_err(|_| "instantiation: data")?;
            }
            m.end();
        }
        p.set(r::STACK_LIM, lim.stack_slots);
        p.set(r::CSTACK_LIM, lim.call_depth);
        for &idx in grants {
            if idx < 64 {
                p.granted |= 1 << idx;
            }
        }
        if uses_internal(&p.img, regs::image::BULK_NAME) {
            p.granted |= 1 << regs::image::BULK_IMPORT;      // the manager's own (D-068)
            p.dropped = vec![false; p.img.segs.len()];
            p.edropped = vec![false; p.img.esegs.len()];
        }
        p.set(r::CAP_LO, p.granted as u32);
        p.set(r::CAP_HI, (p.granted >> 32) as u32);
        p.set(r::DEBUG, 0);
        p.set(r::RET_LO, 0);
        p.set(r::RET_HI, 0);
        p.rtypes = p.img.imports.iter()
            .map(|im| (im.wasm_index, p.img.types[im.type_id as usize].results.clone())).collect();
        Ok(p)
    }

    /// Run the module's start function, if it has one (after `new`, once the host
    /// that serves its imports is ready).
    pub fn run_start(&mut self, host: &mut dyn Host) -> Result<(), String> {
        if let Some(s) = self.img.start {
            match self.call_index(s, &[], None, host)? {
                Outcome::Done(_) => {}
                o => return Err(format!("start function: {o:?}")),
            }
        }
        Ok(())
    }

    /// Physical address and size of this context's linear-memory region (its slice of
    /// the DDR buffer; a worker maps exactly this).
    pub fn mem_slice(&self) -> (u64, u64) {
        (self.wpu.t.ddr_window().0 + self.bases[P_MEM] as u64, self.sizes[P_MEM] as u64)
    }

    /// Take a region of every pool; true if the code must be written.
    fn allocate(&mut self, code: Arc<[u8]>) -> Result<bool, String> {
        let mut sh = self.wpu.sh.lock().unwrap();
        let shared = sh.code.get(&code).map(|e| e.0);
        let mut got = [0u32; 6];
        for i in 0..6 {
            if i == P_CODE {
                if let Some(b) = shared {
                    got[i] = b;
                    continue;
                }
            }
            match sh.pools[i].alloc(self.sizes[i]) {
                Some(b) => got[i] = b,
                None => {
                    for k in 0..i {
                        if !(k == P_CODE && shared.is_some()) {
                            sh.pools[k].free(got[k]);
                        }
                    }
                    return Err(format!("context {}: no room for {} in {}", self.ctx, self.sizes[i], POOLS[i]));
                }
            }
        }
        sh.code.entry(code.clone()).or_insert((got[P_CODE], 0)).1 += 1;
        self.code_key = Some(code);
        self.bases = got;
        Ok(shared.is_none())
    }

    /// Clear the context and return its regions (memory zeroed first).
    pub fn close(mut self) {
        self.release();
    }

    fn release(&mut self) {
        let Some(key) = self.code_key.take() else { return };
        self.stop_and_ready();
        self.set(r::MEM, self.sizes[P_MEM]);
        self.fill_zero(0, self.sizes[P_MEM]);
        let mut sh = self.wpu.sh.lock().unwrap();
        for (i, &(_, _, breg)) in POOL_REGS.iter().enumerate() {
            self.set(breg, self.bases[i]);
            if i == P_CODE {
                let e = sh.code.get_mut(&key).unwrap();
                e.1 -= 1;
                if e.1 == 0 {
                    sh.code.remove(&key);
                    sh.pools[i].free(self.bases[i]);
                }
                continue;
            }
            sh.pools[i].free(self.bases[i]);
        }
        drop(sh);
        self.set(r::CAP_LO, 0);
        self.set(r::CAP_HI, 0);
        self.set(r::DEBUG, 0);
    }

    fn stop_and_ready(&self) {
        if self.reg(r::STATE) == S_RUNNING {
            self.set(r::CMD, CMD_HALT);
            self.wpu.wait_stop(self.ctx, Duration::from_secs(1));
        }
        self.set(r::STATE, S_READY);
    }

    // ------------------------------------------------------------ registers
    pub fn reg(&self, off: u32) -> u32 {
        self.wpu.t.read(self.rbase | off)
    }
    pub fn set(&self, off: u32, v: u32) {
        self.wpu.t.write(self.rbase | off, v)
    }
    pub fn reg64(&self, lo: u32) -> u64 {
        self.reg(lo) as u64 | (self.reg(lo + 4) as u64) << 32
    }
    pub fn retired(&self) -> u64 {
        self.reg64(r::RET_LO)
    }
    pub fn cycles(&self) -> u64 {
        self.reg64(r::CYC_LO)
    }
    /// Host-port address of this context's region of pool `i`.
    fn region(&self, i: usize) -> u32 {
        let (addr, unit, _) = POOL_REGS[i];
        addr + unit * self.bases[i]
    }
    fn wr64_block(&self, base: u32, vals: &[u64]) {
        let w: Vec<u32> = vals.iter().flat_map(|v| [*v as u32, (*v >> 32) as u32]).collect();
        self.wpu.t.write_block(base, &w);
    }
    fn rd64_block(&self, base: u32, n: usize) -> Vec<u64> {
        let mut w = vec![0u32; 2 * n];
        self.wpu.t.read_block(base, &mut w);
        (0..n).map(|i| w[2 * i] as u64 | (w[2 * i + 1] as u64) << 32).collect()
    }
    fn fill_zero(&self, addr: u32, n: u32) {
        if n > 0 {
            self.set(r::FILL_ADDR, addr);
            self.set(r::FILL_LEN, n);
            self.set(r::CMD, CMD_FILL);
        }
    }

    // ------------------------------------------------------------ calls
    pub fn func(&self, idx: u32) -> Result<(u32, FuncType), String> {
        self.img.func(idx).map(|(pc, t)| (pc, t.clone())).ok_or_else(|| format!("no function {idx}"))
    }

    pub fn call_export(&mut self, name: &str, args: &[u64], fuel: Option<u64>,
                       host: &mut dyn Host) -> Result<Outcome, String> {
        let idx = self.img.export_func(name).ok_or_else(|| format!("no export {name}"))?;
        self.call_index(idx, args, fuel, host)
    }

    pub fn call_index(&mut self, idx: u32, args: &[u64], fuel: Option<u64>,
                      host: &mut dyn Host) -> Result<Outcome, String> {
        let (entry, ft) = self.func(idx)?;
        if args.len() != ft.params.len() {
            return Err(format!("function {idx} takes {} arguments", ft.params.len()));
        }
        let a: Vec<u64> = args.iter().zip(&ft.params).map(|(v, t)| v & vmask(*t)).collect();
        self.wr64_block(self.region(P_STACK), &a);
        self.set(r::SP, a.len() as u32);
        self.set(r::FP, 0);
        self.set(r::NLOC, 0);
        self.set(r::CSP, 0);
        self.set(r::SIG_LO, 0);
        self.set(r::SIG_HI, 0);
        self.set(r::CTRL, if fuel.is_some() { CTRL_FUEL } else { 0 });
        if let Some(f) = fuel {
            self.set(r::FUEL_LO, f as u32);
            self.set(r::FUEL_HI, (f >> 32) as u32);
        }
        self.set(r::ENTRY, entry);
        self.set(r::CMD, CMD_INVOKE);
        self.generation = self.reg(r::GEN);
        loop {
            // a HALT is sent once; `pausing` tells a pause from a cancel when the
            // context stops HALTED. A HALT that loses to a host call (or the end) is
            // dropped by the core when it stops; the pause is retried after it.
            let (mut halting, mut pausing) = (false, false);
            while !self.wpu.wait_stop(self.ctx, Duration::from_millis(100)) {
                if halting {
                    continue;
                }
                if host.cancelled() {
                    if !pausing {
                        self.set(r::CMD, CMD_HALT);
                    }
                    halting = true;
                } else if !pausing && host.paused() {
                    self.set(r::CMD, CMD_HALT);
                    pausing = true;
                }
            }
            let st = self.reg(r::STATE);
            match st {
                S_HALTED if pausing && !halting => {
                    // gone first: a dead owner is no longer stopped either
                    loop {
                        if host.cancelled() {
                            return Ok(Outcome::Halted);
                        }
                        if !host.paused() {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(100));
                    }
                    self.set(r::CMD, CMD_RESUME | self.generation << 16);
                }
                S_HOSTCALL => match self.hostcall(host)? {
                    None => self.set(r::CMD, CMD_RESUME | self.generation << 16),
                    Some(o) => return Ok(o),
                },
                S_DONE => {
                    let v = self.rd64_block(self.region(P_STACK), ft.results.len());
                    return Ok(Outcome::Done(v.iter().zip(&ft.results).map(|(v, t)| v & vmask(*t)).collect()));
                }
                S_TRAPPED => return Ok(Outcome::Trap { code: self.reg(r::TRAP), pc: self.reg(r::TRAP_PC) }),
                S_HALTED => return Ok(Outcome::Halted),
                S_PREEMPTED => return Ok(Outcome::Preempted),
                _ => return Err(format!("context {}: unexpected state {st}", self.ctx)),
            }
        }
    }

    /// Serve the host call the context stopped in. Some(outcome): the program ends.
    /// The internal bulk import (D-068): memory.init (d, s, n, op, x), data.drop and
    /// elem.drop (op, x), and table 0 (`table_op`), from the image's segments,
    /// bounds-checked before any write. Ok: the result, if the op has one;
    /// Err: the trap code.
    fn bulk(&mut self, args: &[u64]) -> Result<Option<u64>, u32> {
        use regs::image::*;
        let k = args.len();
        if k < 2 {
            return Err(trap::ILLEGAL_OP);
        }
        let (op, x) = (args[k - 2] as u32, args[k - 1] as usize);
        match (op, k) {
            (BULK_MEMORY_INIT, 5) => {
                let (d, s, n) = (args[0] as u32 as u64, args[1] as u32 as u64, args[2] as u32 as u64);
                let seg = match self.img.segs.get(x) {
                    Some(sg) if !self.dropped[x] => sg.clone(),
                    _ => Vec::new(),
                };
                let mut m = Mem::begin(self);
                if s + n > seg.len() as u64 || d + n > m.size() as u64 {
                    m.end();
                    return Err(trap::OOB_MEMORY);
                }
                let r = if n > 0 { m.write(d as u32, &seg[s as usize..(s + n) as usize]) } else { Ok(()) };
                m.end();
                r.map(|_| None).map_err(|_| trap::OOB_MEMORY)
            }
            (BULK_DATA_DROP, 2) => {
                if let Some(d) = self.dropped.get_mut(x) {
                    *d = true;
                }
                Ok(None)
            }
            (BULK_ELEM_DROP, 2) => {
                if let Some(d) = self.edropped.get_mut(x) {
                    *d = true;
                }
                Ok(None)
            }
            _ => self.table_op(op, x, &args[..k - 2]),
        }
    }

    /// Table 0 for the bulk import: its region (64-bit entries, a funcref each) and
    /// TABLE_LEN, which table.grow raises inside the region. Out of bounds traps
    /// INDIRECT_OOB ("out of bounds table access").
    fn table_op(&mut self, op: u32, x: usize, a: &[u64]) -> Result<Option<u64>, u32> {
        use regs::image::*;
        const OOB: u32 = trap::INDIRECT_OOB;
        let size = self.reg(r::TABLE_LEN) as u64;
        let base = self.region(P_TABLE);
        let at = |i: u64| base + 8 * i as u32;
        let u = |i: usize| a[i] as u32 as u64;
        match (op, a.len()) {
            (BULK_TABLE_GET, 1) => {
                if u(0) >= size {
                    return Err(OOB);
                }
                Ok(Some(self.rd64_block(at(u(0)), 1)[0]))
            }
            (BULK_TABLE_SET, 2) => {
                if u(0) >= size {
                    return Err(OOB);
                }
                self.wr64_block(at(u(0)), &[a[1]]);
                Ok(None)
            }
            (BULK_TABLE_SIZE, 0) => Ok(Some(size)),
            (BULK_TABLE_GROW, 2) => {
                let n = u(1);
                if size + n > self.sizes[P_TABLE] as u64 {
                    return Ok(Some(u32::MAX as u64)); // -1: it cannot grow
                }
                if n > 0 {
                    self.set(r::TABLE_LEN, (size + n) as u32);
                    self.wr64_block(at(size), &vec![a[0]; n as usize]);
                }
                Ok(Some(size))
            }
            (BULK_TABLE_FILL, 3) => {
                let (i, n) = (u(0), u(2));
                if i + n > size {
                    return Err(OOB);
                }
                if n > 0 {
                    self.wr64_block(at(i), &vec![a[1]; n as usize]);
                }
                Ok(None)
            }
            (BULK_TABLE_INIT, 3) => {
                let (d, s, n) = (u(0), u(1), u(2));
                let seg: &[(u32, u16)] = match self.img.esegs.get(x) {
                    Some(es) if !self.edropped[x] => es,
                    _ => &[],
                };
                if s + n > seg.len() as u64 || d + n > size {
                    return Err(OOB);
                }
                let v: Vec<u64> = seg[s as usize..(s + n) as usize].iter()
                    .map(|&(pc, tid)| pc as u64 | (tid as u64) << 32).collect();
                if n > 0 {
                    self.wr64_block(at(d), &v);
                }
                Ok(None)
            }
            (BULK_TABLE_COPY, 3) => {
                let (d, s, n) = (u(0), u(1), u(2));
                if s + n > size || d + n > size {
                    return Err(OOB);
                }
                if n > 0 {
                    let v = self.rd64_block(at(s), n as usize);
                    self.wr64_block(at(d), &v);
                }
                Ok(None)
            }
            _ => Err(trap::ILLEGAL_OP),
        }
    }

    fn hostcall(&mut self, host: &mut dyn Host) -> Result<Option<Outcome>, String> {
        let t0 = Instant::now();
        self.host_calls += 1;
        let sp = self.reg(r::SP);
        let slots = self.region(P_STACK) + 8 * sp;
        if self.reg(r::HC_KIND) == 1 {
            // memory.grow: the manager's policy is the program's page limit
            let delta = self.wpu.t.read(slots);
            let mem = self.reg(r::MEM);
            let pages = mem / PAGE as u32;
            let res = if pages as u64 + delta as u64 <= self.mem_max_pages as u64 {
                let new = mem + delta * PAGE as u32;
                self.set(r::MEM, new);
                self.fill_zero(mem, new - mem);
                pages
            } else {
                u32::MAX
            };
            self.wr64_block(slots, &[res as u64]);
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return Ok(None);
        }
        let idx = self.reg(r::HC_IDX);
        let (nargs, nres) = (self.reg(r::HC_NARGS) as usize, self.reg(r::HC_NRES) as usize);
        if idx >= 64 || self.granted >> idx & 1 == 0 {
            return Err(format!("context {}: host call {idx}, which the manager did not grant", self.ctx));
        }
        let args = self.rd64_block(slots, nargs);
        if idx == regs::image::BULK_IMPORT {
            let r = self.bulk(&args);
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return match r {
                Ok(v) => {
                    if v.is_some() as usize != nres {
                        return Err(format!("context {}: bulk op {:?} with {nres} results", self.ctx, args.last()));
                    }
                    if let Some(v) = v {
                        self.wr64_block(slots, &[v]);
                    }
                    Ok(None)
                }
                Err(code) => {
                    self.set(r::TRAP, code);
                    self.set(r::STATE, S_TRAPPED);
                    Ok(Some(Outcome::Trap { code, pc: self.reg(r::PC) }))
                }
            };
        }
        let rt = self.rtypes.get(&idx).cloned().unwrap_or_default();
        let r = {
            let mut m = Mem::begin(self);
            let r = host.call(idx, &args, &mut m);
            m.end();
            r
        };
        self.host_ns += t0.elapsed().as_nanos() as u64;
        if std::env::var_os("WPU_MGR_TRACE").is_some() {
            let name = self.img.imports.iter().find(|i| i.wasm_index == idx).map(|i| i.name.as_str()).unwrap_or("?");
            let res = match &r {
                HostResult::Ok(v) => format!("{v:?}"),
                HostResult::Exit(c) => format!("exit {c}"),
                HostResult::Trap(c) => format!("trap {c}"),
                HostResult::Fail(e) => format!("fail {e}"),
            };
            eprintln!("[trace ctx {}] {name}{args:?} -> {res}", self.ctx);
        }
        match r {
            HostResult::Ok(v) => {
                if v.len() != nres || nres != rt.len() {
                    return Err(format!("host function {idx} returned {} values, expected {nres}", v.len()));
                }
                let v: Vec<u64> = v.iter().zip(&rt).map(|(x, t)| x & vmask(*t)).collect();
                self.wr64_block(slots, &v);
                Ok(None)
            }
            HostResult::Exit(code) => {
                self.set(r::STATE, S_READY); // it stopped in the host call: end it
                Ok(Some(Outcome::Exit(code)))
            }
            HostResult::Fail(e) => {
                self.set(r::STATE, S_READY);
                Err(format!("context {}: host call {idx}: {e}", self.ctx))
            }
            HostResult::Trap(code) => {
                self.set(r::TRAP, code);
                self.set(r::STATE, S_TRAPPED);
                Ok(Some(Outcome::Trap { code, pc: self.reg(r::PC) }))
            }
        }
    }
}

impl Drop for Program {
    fn drop(&mut self) {
        self.release();
    }
}

/// Table entries to reserve: the table's size, or its declared maximum when it may
/// grow (table.grow, D-068), up to TABLE_GROW_MAX (the table is on chip). An
/// unbounded table cannot grow: table.grow answers -1, which Wasm allows.
const TABLE_GROW_MAX: u32 = 1024;

fn table_reserve(img: &Image) -> u32 {
    let n = img.table_size.unwrap_or(0);
    match img.table_max {
        Some(mx) if uses_internal(img, regs::image::BULK_NAME) => n.max(mx.min(TABLE_GROW_MAX)),
        _ => n,
    }
}

/// The image calls the manager's internal import `name` ("float" or "bulk").
fn uses_internal(img: &Image, name: &str) -> bool {
    img.imports.iter().any(|i| i.module == regs::image::FLOAT_MODULE && i.name == name)
}

/// One context's linear memory, while the context is stopped (a host call, loading).
pub struct Mem<'a> {
    p: &'a mut Program,
    size: u32,
    direct: Option<bool>, // None: not decided yet
    dirty: bool,
}

/// How long to wait for the write buffer, in WPU cycles (2 ms at 100 MHz). Counted
/// in cycles, not wall time, so it means the same on the board and in simulation.
const DRAIN_CYCLES: u32 = 200_000;

impl<'a> Mem<'a> {
    fn begin(p: &'a mut Program) -> Mem<'a> {
        let size = p.reg(r::MEM);
        Mem { p, size, direct: None, dirty: false }
    }

    /// Someone else (a worker, in its mapping of the slice) wrote DDR directly.
    pub fn mark_dirty(&mut self) {
        self.dirty = true;
    }

    fn check(&self, addr: u32, n: usize) -> Result<(), Fault> {
        guest::check(self.size, addr, n)
    }

    /// Direct access needs the write buffer drained once per stop. True: DDR is
    /// current and may be accessed in place until `end`.
    pub fn direct(&mut self) -> bool {
        if let Some(d) = self.direct {
            return d;
        }
        if std::env::var_os("WPU_MGR_PORT_ONLY").is_some() {
            // tests: every access through the host port
            self.direct = Some(false);
            return false;
        }
        let t = &self.p.wpu.t;
        // a zero fill (loading, memory.grow) still running would overwrite what we
        // write; it goes through the cache, so wait for it first
        while t.read(REG | g::FILL_BUSY) != 0 {}
        let c0 = t.read(REG | g::CYC_LO);
        let mut d = false;
        loop {
            if t.read(REG | g::MCACHE) & 1 == 1 {
                d = true;
                break;
            }
            if t.read(REG | g::CYC_LO).wrapping_sub(c0) > DRAIN_CYCLES {
                break;
            }
        }
        if !d {
            self.p.port_fallbacks += 1;
        }
        self.direct = Some(d);
        d
    }

    fn read_(&mut self, addr: u32, n: usize) -> Result<Vec<u8>, Fault> {
        self.check(addr, n)?;
        let mut buf = vec![0u8; n];
        if n == 0 {
            return Ok(buf);
        }
        if self.direct() {
            self.p.wpu.t.ddr_read(self.p.bases[P_MEM] as u64 + addr as u64, &mut buf);
        } else {
            let (lo, hi) = (addr & !3, (addr as u64 + n as u64 + 3) as u32 & !3);
            let mut w = vec![0u32; ((hi - lo) / 4) as usize];
            self.p.wpu.t.read_block(self.p.region(P_MEM) + lo, &mut w);
            let raw: Vec<u8> = w.iter().flat_map(|x| x.to_le_bytes()).collect();
            buf.copy_from_slice(&raw[(addr - lo) as usize..(addr - lo) as usize + n]);
        }
        Ok(buf)
    }

    fn write_(&mut self, addr: u32, data: &[u8]) -> Result<(), Fault> {
        self.check(addr, data.len())?;
        if data.is_empty() {
            return Ok(());
        }
        if self.direct() {
            self.p.wpu.t.ddr_write(self.p.bases[P_MEM] as u64 + addr as u64, data);
            self.dirty = true;
        } else {
            let n = data.len() as u32;
            let (lo, hi) = (addr & !3, (addr + n + 3) & !3);
            let t = &self.p.wpu.t;
            let base = self.p.region(P_MEM);
            let mut buf = vec![0u8; (hi - lo) as usize];
            if addr != lo {
                buf[..4].copy_from_slice(&t.read(base + lo).to_le_bytes());
            }
            if (addr + n) & 3 != 0 {
                let l = buf.len();
                buf[l - 4..].copy_from_slice(&t.read(base + hi - 4).to_le_bytes());
            }
            buf[(addr - lo) as usize..(addr - lo + n) as usize].copy_from_slice(data);
            let w: Vec<u32> = buf.chunks(4).map(|c| u32::from_le_bytes(c.try_into().unwrap())).collect();
            t.write_block(base + lo, &w);
        }
        Ok(())
    }

    /// Make direct writes visible to the core: complete them, then invalidate the
    /// cache (it blocks new requests until it has started, so RESUME is safe).
    fn end(self) {
        if self.dirty {
            let t = &self.p.wpu.t;
            t.barrier();
            t.write(REG | g::MCACHE, 1);
        }
    }
}

impl GuestMem for Mem<'_> {
    fn size(&self) -> u32 {
        self.size
    }
    fn read(&mut self, addr: u32, n: usize) -> Result<Vec<u8>, Fault> {
        self.read_(addr, n)
    }
    fn write(&mut self, addr: u32, data: &[u8]) -> Result<(), Fault> {
        self.write_(addr, data)
    }
}
