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

use std::collections::{BTreeSet, HashMap};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use crate::guest::{self, Fault, GuestMem};
use crate::image::{FuncType, Image, vmask};
use crate::regs::{self, *};
use crate::threads::Group;
use crate::transport::Transport;

pub const PAGE: u64 = 65536;
/// Window bytes set aside per live program for its save-engine image when images come
/// from the window (`Wpu::reserve_images`): the default limits' stack and call stack
/// (D-088) and 4,096 slots for globals and the table, 8 bytes a slot, in whole
/// pages. A larger image does not fit there and goes through the port.
pub const IMAGE_RESERVE: u64 = (8 * (4096 + 512 + 4096) as u64).div_ceil(PAGE) * PAGE;
const POOLS: [&str; 6] = ["CODE_MAX", "STACK_MAX", "CSTACK_MAX", "GLOBALS_MAX", "TABLE_MAX", "MEM_MAX"];
const P_CODE: usize = 0;
const P_STACK: usize = 1;
const P_CSTACK: usize = 2;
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
    /// Free the region of `n` entries at `b`. A region of none was never recorded:
    /// its base may be another region's, which stays.
    fn free(&mut self, b: u32, n: u32) {
        if n > 0 {
            self.used.retain(|&r| r != (b, n));
        }
    }
}

struct Shared {
    pools: Vec<Pool>,
    /// the save engine's images when they come from the window (no buffers of their
    /// own): an area at the top of the memory pool, set aside by `reserve_images`, so
    /// an image never takes a program's memory nor splits a hole a program left
    images: Pool,
    /// the images area's offset in the window
    images_at: u32,
    /// code regions shared by contexts running the same code: code -> (base, users)
    code: HashMap<Arc<[u8]>, (u32, u32)>,
}

/// Context swapping (D-072, D-087): a program gives its contexts to waiting ones when
/// its turn of SLICE is over; a thread gives its context to another of its program
/// after it has had it for SLICE, or when it has waited in a host call for BLOCKED.
pub const SLICE: Duration = Duration::from_millis(100);
pub const BLOCKED: Duration = Duration::from_millis(10);
/// How often a running context's owner is checked (cancel, pause, a slice used up),
/// unless it is poked (`Wpu::poke`); also how long a wait lasts before it is idle.
pub const TICK: Duration = Duration::from_millis(100);
/// How often a context asked to stop (HALT) is checked: a HALT that loses to a wait
/// leaves it WAITING, which is not a stop.
const HALT_WAIT: Duration = Duration::from_millis(1);
/// A wait's timeout at most (a year): the deadline must fit an Instant.
const MAX_WAIT_NS: i64 = 365 * 86_400 * 1_000_000_000;
/// In the error of a program whose memory buffer (D-070) the kernel could not give
/// now: the daemon waits for other programs to end rather than fail it.
pub const NO_BUFFER: &str = "no memory buffer now";

/// DBG's low nibble after a HALT (`core.md` §3)
const DBG_HALT: u32 = 4;

/// Registers a parked program keeps (D-072), written back in this order after the
/// region bases (a base clears its limit, so limits come after).
const PARK_REGS: [u32; 31] = [
    r::CODE_LEN, r::STACK_LIM, r::CSTACK_LIM, r::N_GLOBALS, r::TABLE_LEN, r::GATES, r::MEM,
    r::CTRL, r::ENTRY, r::PC, r::FP, r::NLOC, r::SP, r::CSP, r::RET_LO, r::RET_HI,
    r::FUEL_LO, r::FUEL_HI, r::CYC_LO, r::CYC_HI, r::SIG_LO, r::SIG_HI, r::STOP_LO, r::STOP_HI,
    r::HC_KIND, r::HC_IDX, r::HC_NARGS, r::HC_NRES, r::CAP_LO, r::CAP_HI, r::DEBUG,
];

/// A program's context, saved in the manager's memory while another program uses the
/// hardware context (D-072). Code and linear memory stay in DDR.
#[derive(Default)]
struct Parked {
    state: u32,
    regs: Vec<(u32, u32)>,
    /// the regions are in the program's image (the save engine, VERSION 12), not below
    in_image: bool,
    stack: Vec<u64>,
    cstack: Vec<u64>,
    globals: Vec<u64>,
    table: Vec<u64>,
    /// tests (`swap_check`): the regions as the port read them before the save
    seen: Option<[Vec<u64>; 4]>,
}

/// WPU_SWAP_CHECK is set: every park and unpark is checked and logged (read once).
fn swap_check() -> bool {
    static T: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *T.get_or_init(|| std::env::var_os("WPU_SWAP_CHECK").is_some())
}

/// WPU_MGR_TRACE is set: every host call is logged (read once, not per call).
pub(crate) fn trace() -> bool {
    static T: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *T.get_or_init(|| std::env::var_os("WPU_MGR_TRACE").is_some())
}

/// WPU_MGR_PORT_ONLY is set (tests: every memory access through the host port).
fn port_only() -> bool {
    static T: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *T.get_or_init(|| std::env::var_os("WPU_MGR_PORT_ONLY").is_some())
}

/// Host-call stages measured with WPU_PROFILE set (`Program::prof_report`).
pub const PROF_STAGES: [&str; PROF_N] = [
    "run: RESUME written -> stop seen (core + wakeup)",
    "regs: stop seen -> arguments read",
    "drain: wait for the write buffer (direct access)",
    "mailbox: CALL posted -> DONE seen, less the service",
    "service: the worker serving the call",
    "results: DONE seen -> results written",
    "resume: results written -> RESUME written",
    "memops: memory requests through the mailbox",
    "  of run: the context in the core (its CYC)",
];
pub const PROF_N: usize = 9;

/// Scheduling quantum the manager sets (D-046; `tools/board/quantum.py`): 1,024 since
/// 17 Dec 2026 (D-081, `r2.md` §10: threaded programs 9 to 43 % faster than at 256; a
/// host call beside seven busy contexts waits 147 us instead of 37 us).
pub const QUANTUM: u32 = 1024;

pub struct Wpu {
    pub t: Arc<dyn Transport>,
    /// which core of the build this is (R4 step C)
    pub core: u32,
    pub nctx: u32,
    /// the core has the float unit (D-107)
    pub float_unit: bool,
    pub caps: [u32; 6],
    sh: Mutex<Shared>,
    /// the stop interrupt (D-069), when the daemon took it; else waits spin
    pub irq: std::sync::OnceLock<Arc<crate::irq::Irq>>,
    /// PORT_BASE is one register for every context: held while using it (D-072)
    port: Mutex<()>,
    /// SWAIT, one bit per context (threads, D-076): held while changing it
    pub swait: Mutex<u32>,
    /// the notify filter (VERSION 10)
    kw: Mutex<Kw>,
    /// contexts whose driving thread is asked to look again now (D-087: its program's
    /// turn is over, or another of its threads wants a context): `wait_stop` returns
    pokes: std::sync::atomic::AtomicU32,
    /// per context: the futex its driving thread waits on in a host call (the
    /// mailbox's state word), which a poke wakes too; 0: none
    wakers: Mutex<Vec<usize>>,
    /// the save engine (VERSION 12, D-093): one copy at a time
    engine: Mutex<()>,
    /// the tags of the programs that others may call through gates (D-105); of all
    /// cores, as a program keeps its tag when it moves
    tags: Arc<Mutex<BTreeSet<u16>>>,
}

/// The notify filter, kept by the manager: the addresses where it keeps waits, and
/// which of them are in the KW registers.
struct Kw {
    /// (address, waits kept on it, program)
    waits: Vec<(u32, u32, u64)>,
    /// per KW register: the address in it, and its program
    regs: Vec<Option<(u32, u64)>>,
    /// the program whose addresses are in the registers (0: every program's, without
    /// isolation; KW_ALL: every program's, each up to `quota`, in the core's slots)
    shown: u64,
    /// addresses one program may keep in the filter
    quota: usize,
}

/// `Kw::shown` in the core's slots (VERSION 11): every live program's addresses are in
/// the registers at once (a handover at each switch cannot be timed to the core's),
/// each program up to a fixed share, so how many one keeps never changes how many
/// another may.
const KW_ALL: u64 = u64::MAX;

/// What a program's host calls need from the scheduler with isolation (D-089): a
/// call that blocked went on without the program's contexts, and it may end while
/// another program has the core.
pub trait Turn: Send + Sync {
    /// Another program has the core now.
    fn elsewhere(&self) -> bool;
    /// The program's memory changed in DDR, not through the caches: true if both are
    /// emptied before its next turn (it does not have the core now); false if it
    /// has it (invalidate now).
    fn defer_flush(&self) -> bool;
    /// The core's slots (VERSION 11): the program's domain (None in the other modes).
    /// Its host calls then never use the host port for its memory (that would fill
    /// the cache with its lines in another domain's slot), and end with an
    /// invalidate that acts only in its own slot (`Mem::end`).
    fn dom(&self) -> Option<u8> {
        None
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum Outcome {
    Done(Vec<u64>),
    Trap { code: u32, pc: u32 },
    /// a host function asked to stop the program (WASI proc_exit)
    Exit(u32),
    Halted,
    Preempted,
    /// it is left in a host call that waits (`HostResult::Leave`): `Program::go_on`
    Left,
}

/// The host call a program was left in: its operand stack pointer, its results' masks.
struct LeftIn {
    sp: u32,
    nres: usize,
    masks: [u64; 16],
}

/// The registers of a context stopped in a host call that a call above it changes.
const KEEP: [u32; 9] = [r::PC, r::SP, r::FP, r::NLOC, r::CSP, r::HC_KIND, r::HC_IDX, r::HC_NARGS, r::HC_NRES];

/// How a waiting thread's park went (`park_waiter`).
enum Waited {
    /// a notify woke it before the PARK: it runs on in its context
    NotParked,
    /// parked, woken, and running again (in another context, maybe)
    On,
    /// the program ended meanwhile
    Ended(Outcome),
}

/// Up to N values in place, more on the heap: a host call's arguments and results.
/// A host call allocates nothing on its way through the manager: the daemon's heap is
/// every program's, and the state other programs' allocations leave in it (musl's
/// groups of slots, its one lock) set the time of a program's calls by 4 % (D-089).
#[derive(Clone)]
pub struct Vals<const N: usize> {
    n: usize,
    inl: [u64; N],
    more: Vec<u64>,
}

/// A host call's results: at most 15 (HC[11:8]).
pub type Results = Vals<16>;

impl<const N: usize> Vals<N> {
    /// `n` zeros
    pub fn zeros(n: usize) -> Self {
        Vals { n, inl: [0; N], more: if n > N { vec![0; n] } else { Vec::new() } }
    }
    pub fn from_slice(v: &[u64]) -> Self {
        let mut s = Self::zeros(v.len());
        s.copy_from_slice(v);
        s
    }
    /// Take the last value off; 0 if there is none.
    pub fn pop(&mut self) -> u64 {
        let Some(&x) = self.last() else { return 0 };
        self.n -= 1;
        self.more.truncate(self.n);
        if self.n == N {
            self.inl.copy_from_slice(&self.more);
        }
        x
    }
}

impl<const N: usize> std::ops::Deref for Vals<N> {
    type Target = [u64];
    fn deref(&self) -> &[u64] {
        if self.n > N { &self.more } else { &self.inl[..self.n] }
    }
}

impl<const N: usize> std::ops::DerefMut for Vals<N> {
    fn deref_mut(&mut self) -> &mut [u64] {
        if self.n > N { &mut self.more } else { &mut self.inl[..self.n] }
    }
}

impl<const N: usize> std::fmt::Debug for Vals<N> {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        (**self).fmt(f)
    }
}

// 64-bit slots as the WPU's 32-bit words, the low word first: this byte order's
const _: () = assert!(cfg!(target_endian = "little"), "the manager runs on little-endian hosts");

fn as_words(v: &[u64]) -> &[u32] {
    // SAFETY: two u32 fill a u64, with an alignment no larger; any bits are a u32
    unsafe { std::slice::from_raw_parts(v.as_ptr().cast(), 2 * v.len()) }
}

fn as_words_mut(v: &mut [u64]) -> &mut [u32] {
    // SAFETY: as `as_words`
    unsafe { std::slice::from_raw_parts_mut(v.as_mut_ptr().cast(), 2 * v.len()) }
}

/// `n` words in `st` when they fit (a host call's few), else on the heap
fn words<'a>(st: &'a mut [u32], heap: &'a mut Vec<u32>, n: usize) -> &'a mut [u32] {
    if n <= st.len() {
        &mut st[..n]
    } else {
        heap.resize(n, 0);
        heap
    }
}

/// A host function: arguments, the context's memory; results, or a stop.
pub enum HostResult {
    Ok(Results),
    Exit(u32),
    Trap(u32),
    /// the results need memory of the program's (WASI 0.2, D-095): blocks its
    /// cabi_realloc is to allocate, align << 32 | size each; then `Host::resume`
    Guest(Results),
    /// the call waits: leave the program in it; its results come with `Program::go_on`
    /// (a composition's program, D-101)
    Leave,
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
        let nkw = g(g::NKW);
        for i in 0..nkw {
            t.write(REG | (g::KW + 4 * i), 0);
        }
        // the core's slots off (VERSION 11): every context may run until the daemon
        // sets them up again
        t.write(REG | g::SLOTS, 0);
        // every SWAIT bit while stopping: the core parks a waiter only then (VERSION 10)
        t.write(REG | g::SWAIT, ((1u64 << nctx) - 1) as u32);
        for c in 0..nctx {
            let st = REG | CTX_REGS | c << 8;
            if !stop_ctx(&*t, c) {
                return Err(format!("context {c} does not stop"));
            }
            t.write(st | r::CAP_LO, 0);
            t.write(st | r::CAP_HI, 0);
        }
        t.write(REG | g::SWAIT, 0);
        while g(g::FILL_BUSY) != 0 {}
        let (base, size) = t.ddr_window();
        let size = size.min(g(g::MEM_WIN) as u64) & !63;
        if base & 63 != 0 || base + size > 1 << 32 {
            return Err(format!("memory buffer at {base:#x} is not usable as the DDR window"));
        }
        t.write(REG | g::DDR_BASE, base as u32);
        t.write(REG | g::DDR_SIZE, size as u32);
        // a buffer of its own for the code (D-070): the core keeps every memory region
        // out of it, as it does at the window's top
        if let Some(off) = t.code_area() {
            t.write(REG | g::CODE_OFF, off as u32);
            if g(g::CODE_OFF) as u64 != off {
                return Err(format!("the code area cannot be at {off:#x} in the window"));
            }
        }
        t.write(REG | g::MCACHE, 1);
        // instructions per slice: 4.6 cycles per switch cost 1.3 % at 256 with 8
        // contexts (board, D-046), a quarter of that at 1,024
        t.write(REG | g::QUANTUM, QUANTUM);
        let mut caps = [0u32; 6];
        for (i, a) in POOL_CAPS.iter().enumerate() {
            caps[i] = g(*a);
        }
        caps[P_MEM] = caps[P_MEM].min(g(g::DDR_SIZE));
        let pools = caps.iter().enumerate()
            .map(|(i, &s)| Pool { size: s, align: match i { P_CODE => 4, P_MEM => PAGE as u32, _ => 1 }, used: vec![] })
            .collect();
        let float_unit = g(g::FEATURES) & 1 != 0;
        Ok(Wpu { core: 0, nctx, caps, float_unit, t, sh: Mutex::new(Shared { pools, images: Pool { size: 0, align: PAGE as u32, used: vec![] },
                                                     images_at: 0, code: HashMap::new() }), irq: Default::default(),
                 port: Mutex::new(()), swait: Mutex::new(0),
                 kw: Mutex::new(Kw { waits: Vec::new(), regs: vec![None; nkw as usize], shown: 0,
                                     quota: nkw as usize }),
                 pokes: Default::default(), wakers: Mutex::new(vec![0; nctx as usize]),
                 engine: Mutex::new(()), tags: Default::default() })
    }

    /// This is core `k` of the build, `first` the first one (R4 step C).
    pub fn beside(&mut self, k: u32, first: Option<&Arc<Wpu>>) {
        self.core = k;
        if let Some(f) = first {
            self.tags = f.tags.clone();
        }
    }

    /// The link to the other core (XLINK, D-114) on or off, as far as this core says.
    pub fn link(&self, on: bool) {
        self.t.write(REG | g::XLINK, on as u32);
        self.t.read(REG | g::XLINK);
    }

    /// The link is on: every write of either core goes over it from now on.
    pub fn linked(&self) -> bool {
        // (on in both a few cycles after the first register says so; a read takes longer)
        (0..3).all(|_| self.t.read(REG | g::XLINK) & 2 != 0)
    }

    /// Can it be linked to another core?
    pub fn has_link(&self) -> bool {
        self.t.read(REG | g::FEATURES) & 2 != 0
    }

    /// One user more of code `key` (`n` bytes of the code area) on this core: its base there.
    /// Loaded unless it is there already.
    pub fn hold_code(&self, key: &Arc<[u8]>, n: u32) -> Result<u32, String> {
        let mut sh = self.sh.lock().unwrap();
        if let Some(e) = sh.code.get_mut(key) {
            e.1 += 1;
            return Ok(e.0);
        }
        let b = sh.pools[P_CODE].alloc(n).ok_or(format!("no room for {n} in {} on core {}", POOLS[P_CODE], self.core))?;
        // (under the lock: another thread of the program finds the code complete)
        let words: Vec<u32> = key.chunks(4).map(|c| u32::from_le_bytes(c.try_into().unwrap())).collect();
        self.t.write_block(POOL_REGS[P_CODE].0 + POOL_REGS[P_CODE].1 * b, &words);
        sh.code.insert(key.clone(), (b, 1));
        Ok(b)
    }

    /// One user fewer of it.
    pub fn drop_code(&self, key: &Arc<[u8]>, n: u32) {
        let mut sh = self.sh.lock().unwrap();
        let e = sh.code.get_mut(key).unwrap();
        e.1 -= 1;
        if e.1 == 0 {
            let b = e.0;
            sh.code.remove(key);
            sh.pools[P_CODE].free(b, n);
        }
    }

    /// The core has written everything to DDR that its programs stored so far.
    pub fn drain(&self) {
        let c0 = self.t.read(REG | g::CYC_LO);
        while self.t.read(REG | g::MCACHE) & 1 == 0 {
            if self.t.read(REG | g::CYC_LO).wrapping_sub(c0) > DRAIN_CYCLES {
                eprintln!("wpu-mgrd: core {}: the write buffer did not drain", self.core);
                break;
            }
        }
    }

    /// Set aside `n` images of `IMAGE_RESERVE` bytes at the top of the memory pool,
    /// for programs whose images come from the window (no buffers of their own). The
    /// daemon calls it before it divides the pool into its programs' shares; without
    /// it, images go through the port. Returns the bytes taken.
    pub fn reserve_images(&self, n: u32) -> u64 {
        let mut sh = self.sh.lock().unwrap();
        let want = (n as u64 * IMAGE_RESERVE).min(sh.pools[P_MEM].size as u64 / 2) as u32 & !(PAGE as u32 - 1);
        let top = sh.pools[P_MEM].size - want;
        sh.pools[P_MEM].size = top;
        sh.images = Pool { size: want, align: PAGE as u32, used: vec![] };
        sh.images_at = top;
        want as u64
    }

    /// The save engine (VERSION 12, D-093): copy context `ctx`'s pool regions into the
    /// image at window offset `img` (CMD_SAVE) or back (CMD_LOAD), as many slots as its
    /// registers say, and return when done; false if the core refused the copy (the
    /// image would not fit in the window out of the code area). With the core's slots
    /// the engine moves words only in a pad once the switch is done, or in the run
    /// window of the context's domain `dom`: the copy starts only then (it waits
    /// without the engine), so one that must wait never holds up another that may go.
    pub fn engine_copy(&self, ctx: u32, img: u64, cmd: u32, dom: u8) -> bool {
        let may = || {
            let s = self.t.read(REG | g::SLOTS);
            s & 1 == 0 || s & 4 != 0 || (s & 2 != 0 && (s >> 4 & 15) as u8 == dom)
        };
        let t0 = Instant::now();
        let _e = loop {
            if may() {
                let e = self.engine.lock().unwrap();
                if may() {
                    break e;
                }
            }
            if t0.elapsed() > Duration::from_micros(200) {
                std::thread::sleep(Duration::from_micros(50));
            }
        };
        let rb = REG | CTX_REGS | ctx << 8;
        let c0 = self.t.read(REG | g::ENGINE) >> 16;
        self.t.write(rb | r::IMG, img as u32);
        self.t.write(rb | r::CMD, cmd);
        let t0 = Instant::now();
        loop {
            let e = self.t.read(REG | g::ENGINE);
            if e & 1 == 0 {
                return e >> 16 != c0;
            }
            if t0.elapsed() > Duration::from_micros(200) {
                std::thread::sleep(Duration::from_micros(50));
            }
        }
    }

    /// A kept wait's address into the notify filter (VERSION 10), shared by every wait
    /// kept on it; `tag`: the program (0 for every program without isolation), whose
    /// addresses take up to NKW entries. In the filter now if its program's are shown
    /// (`kw_show`). False: the program's entries are all taken (the caller falls back
    /// to SWAIT).
    pub fn kw_add(&self, pa: u32, tag: u64) -> bool {
        let mut k = self.kw.lock().unwrap();
        if let Some(e) = k.waits.iter_mut().find(|e| e.0 == pa && e.2 == tag) {
            e.1 += 1;
            return true;
        }
        if k.waits.iter().filter(|e| e.2 == tag).count() >= k.quota {
            return false;
        }
        if k.shown == KW_ALL {
            // every program's in the registers: in it now, or not at all (a quota
            // smaller since programs joined; the entries above it are still taken)
            let Some(i) = k.regs.iter().position(|r| r.is_none()) else { return false };
            k.waits.push((pa, 1, tag));
            k.regs[i] = Some((pa, tag));
            self.t.write(REG | (g::KW + 4 * i as u32), pa | 1);
            return true;
        }
        k.waits.push((pa, 1, tag));
        if k.shown == tag {
            let i = k.regs.iter().position(|r| r.is_none()).expect("a register for each shown address");
            k.regs[i] = Some((pa, tag));
            self.t.write(REG | (g::KW + 4 * i as u32), pa | 1);
        }
        true
    }

    /// Addresses in the notify filter with this tag: a program's (0: every one, without isolation).
    pub fn kw_of(&self, tag: u64) -> usize {
        self.kw.lock().unwrap().waits.iter().filter(|e| e.2 == tag).count()
    }

    /// One wait fewer kept on `pa`; the filter drops the address with the last.
    pub fn kw_remove(&self, pa: u32, tag: u64) {
        let mut k = self.kw.lock().unwrap();
        let Some(j) = k.waits.iter().position(|e| e.0 == pa && e.2 == tag) else { return };
        k.waits[j].1 -= 1;
        if k.waits[j].1 > 0 {
            return;
        }
        k.waits.swap_remove(j);
        if let Some(i) = k.regs.iter().position(|r| *r == Some((pa, tag))) {
            k.regs[i] = None;
            self.t.write(REG | (g::KW + 4 * i as u32), 0);
        }
    }

    /// With isolation (D-089): the filter holds program `tag`'s addresses alone from
    /// now on (its turn starts; none of the others' contexts runs, so no notify of
    /// theirs can need theirs), so how many the others keep does not change how many
    /// it may.
    pub fn kw_show(&self, tag: u64) {
        let mut k = self.kw.lock().unwrap();
        if k.shown == tag {
            return;
        }
        k.shown = tag;
        for i in 0..k.regs.len() {
            if k.regs[i].is_some_and(|r| r.1 != tag) {
                k.regs[i] = None;
                self.t.write(REG | (g::KW + 4 * i as u32), 0);
            }
        }
        let mine: Vec<u32> = k.waits.iter().filter(|e| e.2 == tag).map(|e| e.0).collect();
        for pa in mine {
            if k.regs.contains(&Some((pa, tag))) {
                continue;
            }
            let i = k.regs.iter().position(|r| r.is_none()).expect("a register for each shown address");
            k.regs[i] = Some((pa, tag));
            self.t.write(REG | (g::KW + 4 * i as u32), pa | 1);
        }
    }

    /// The core's slots (VERSION 11, D-089): each live program (`live` at most) keeps
    /// up to NKW / `live` addresses in the notify filter, all in it at once.
    pub fn kw_share(&self, live: usize) {
        let mut k = self.kw.lock().unwrap();
        k.quota = (k.regs.len() / live.max(1)).max(1);
        k.shown = KW_ALL;
    }

    /// The core's slots (VERSION 11, D-089): slots of `len` cycles, the last `pad` of
    /// each the switch; the schedule `doms` (one slot each, in order; empty: domain 0,
    /// nobody's). Then on.
    pub fn slots_on(&self, len: u32, pad: u32, doms: &[u8]) {
        let t = &self.t;
        t.write(REG | g::SLOT_LEN, len);
        t.write(REG | g::SLOT_PAD, pad);
        self.slots_sched(doms);
        t.write(REG | g::SLOT_LATE, 0);
        t.write(REG | g::SW_MAX, 0);
        t.write(REG | g::SLOTS, 1);
    }

    /// The first slot of the schedule at once, after a switch (the hardware empties the caches),
    /// rather than on the grid: for a core on which no program is live.
    pub fn slots_restart(&self) {
        self.t.write(REG | g::SLOTS, 0);
        self.t.write(REG | g::SLOTS, 1);
    }

    /// The schedule from the next slot on: `doms` in order, a slot each (at most 16).
    pub fn slots_sched(&self, doms: &[u8]) {
        let mut d = [0u8; 16];
        let n = doms.len().min(16);
        d[..n].copy_from_slice(&doms[..n]);
        self.slots_table(&d);
        self.slots_n(n.max(1) as u32);
    }

    /// The schedule's table alone, and the slots in a round alone.
    pub fn slots_table(&self, doms: &[u8; 16]) {
        let half = |d: &[u8]| d.iter().rev().fold(0u32, |a, &x| a << 4 | (x as u32 & 15));
        self.t.write(REG | g::SCHED0, half(&doms[..8]));
        self.t.write(REG | g::SCHED1, half(&doms[8..]));
    }
    pub fn slots_n(&self, n: u32) {
        self.t.write(REG | g::SCHED_N, n);
    }

    /// Slots of `len` cycles from the next one on.
    pub fn slots_len(&self, len: u32) {
        self.t.write(REG | g::SLOT_LEN, len);
    }

    /// The core's slot now: its domain, whether that domain runs (its run window,
    /// switch done), the CYCLES its grid started at, and CYCLES now.
    pub fn slot_now(&self) -> (u8, bool, u64, u64) {
        let x = self.slot_look();
        (x.dom, x.runs, x.at, x.now)
    }

    /// The same with the slot's index in the schedule.
    pub fn slot_look(&self) -> crate::step::Look {
        let t = &self.t;
        let s = t.read(REG | g::SLOTS);
        let at = loop {
            let hi = t.read(REG | g::SLOT_AT_HI);
            let lo = t.read(REG | g::SLOT_AT_LO);
            if t.read(REG | g::SLOT_AT_HI) == hi {
                break (hi as u64) << 32 | lo as u64;
            }
        };
        let now = loop {
            let hi = t.read(REG | g::CYC_HI);
            let lo = t.read(REG | g::CYC_LO);
            if t.read(REG | g::CYC_HI) == hi {
                break (hi as u64) << 32 | lo as u64;
            }
        };
        crate::step::Look { runs: s & 3 == 3, idx: (s >> 8 & 15) as usize, dom: (s >> 4 & 15) as u8, at, now }
    }

    /// Empty both caches (isolation, D-089): the write buffer drains, every line of
    /// both is invalidated, and this returns once both are idle again, so the next
    /// program starts with none of the last one's lines. About 10 us (1,024 lines).
    pub fn flush_caches(&self) {
        let t = &self.t;
        t.barrier();
        t.write(REG | g::MCACHE, 1);
        let c0 = t.read(REG | g::CYC_LO);
        while t.read(REG | g::MCACHE) & 1 == 0 || t.read(REG | g::ICACHE) & 1 == 0 {
            if t.read(REG | g::CYC_LO).wrapping_sub(c0) > DRAIN_CYCLES {
                // Another program keeps this core's caches busy, so they are not seen idle. The walk is over
                // long ago: it begins once the request under way ends and takes a cycle a line. (For the
                // next RTL change, r4.md §9: say when it is over.)
                break;
            }
        }
    }

    /// Run `f` with context `ctx`'s SWAIT bit set: the core parks a wait only while a
    /// notify on it reaches the host (VERSION 10), and a waiter whose program ends is
    /// taken out with PARK.
    pub fn with_swait<R>(&self, ctx: u32, f: impl FnOnce() -> R) -> R {
        let s = self.swait.lock().unwrap();
        let v = *s | 1 << ctx;
        if v != *s {
            self.t.write(REG | g::SWAIT, v);
        }
        let r = f();
        if v != *s {
            self.t.write(REG | g::SWAIT, *s);
        }
        r
    }

    /// How many cores the build has.
    pub fn cores(&self) -> u32 {
        1 + (self.g(g::FEATURES) >> 4 & 15)
    }

    /// Context `ctx` as a client is told it: the core in the bits above.
    pub fn place(&self, ctx: u32) -> u32 {
        self.core << 8 | ctx
    }

    pub fn g(&self, a: u32) -> u32 {
        self.t.read(REG | a)
    }

    /// Wait until context `ctx` is not live (`transport::live`; on the interrupt, if
    /// taken); false after `timeout`, or at once while it is poked (`poke`) and live.
    pub fn wait_stop(&self, ctx: u32, timeout: Duration) -> bool {
        match self.irq.get() {
            Some(i) => i.wait_stop(ctx, timeout, &self.pokes),
            None => {
                if self.pokes.load(std::sync::atomic::Ordering::SeqCst) >> ctx & 1 != 0 {
                    return !crate::transport::live(&*self.t, ctx);
                }
                self.t.wait_stop(ctx, timeout)
            }
        }
    }

    /// Wake the thread that waits for context `ctx` to stop (`wait_stop`); it looks
    /// again, and the poke stays until it does (`unpoke`). Without the interrupt, the
    /// thread sees it when its wait ends.
    pub fn poke(&self, ctx: u32) {
        crate::mark::mark(crate::mark::M::Poke, ctx as u64, 0);
        self.pokes.fetch_or(1 << ctx, std::sync::atomic::Ordering::SeqCst);
        if let Some(i) = self.irq.get() {
            i.wake();
        }
        // in a host call: woken where it waits (under the lock, so the word is still
        // there: the thread clears it before its call returns)
        let w = self.wakers.lock().unwrap();
        if let Some(&a) = w.get(ctx as usize) && a != 0 {
            unsafe {
                libc::syscall(libc::SYS_futex, a as *const std::sync::atomic::AtomicU32, libc::FUTEX_WAKE, i32::MAX,
                              0, 0, 0);
            }
        }
    }

    /// The thread driving `ctx` waits in a host call on the futex at `word` (0: no
    /// longer).
    fn set_waker(&self, ctx: u32, word: usize) {
        if let Some(w) = self.wakers.lock().unwrap().get_mut(ctx as usize) {
            *w = word;
        }
    }

    /// The thread driving `ctx` looks: the poke is seen.
    pub fn unpoke(&self, ctx: u32) {
        self.pokes.fetch_and(!(1 << ctx), std::sync::atomic::Ordering::SeqCst);
    }
}

/// Sizes a program asks for.
#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub stack_slots: u32,
    pub call_depth: u32,
    pub max_pages: u32,
    /// the program's domain in the core's slots (VERSION 11; 0 without them): every
    /// context it takes gets it before anything else (its fills run in its slots)
    pub dom: u8,
    /// room for the gates of its imports 0 to `gates` - 1, after its table (VERSION 13,
    /// D-105); `Program::set_gates` writes them
    pub gates: u32,
}

/// A gate: the function of another program that import `import` stands for, which the
/// core calls itself while that program is resident and idle (docs/core.md).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Gate {
    pub import: u32,
    pub entry: u32,
    pub tag: u16,
    pub nargs: u32,
    pub lends: Lends,
}

/// The lists the caller of a function lends it (D-110), at most two: (the parameter with
/// the list's address, log2 of an element's bytes); the next parameter is its length.
pub type Lends = [Option<(u8, u8)>; 2];

/// Gates a program has, at most (the register GATES), and arguments of a call through one.
pub const MAX_GATES: u32 = 63;
pub const MAX_GATE_ARGS: usize = 15;

impl Default for Limits {
    fn default() -> Self {
        Limits { stack_slots: 4096, call_depth: 512, max_pages: 64, dom: 0, gates: 0 } // D-088
    }
}

/// A module instantiated in one hardware context.
pub struct Program {
    pub wpu: Arc<Wpu>,
    pub img: Arc<Image>,
    pub ctx: u32,
    rbase: u32,
    bases: [u32; 6],
    sizes: [u32; 6],
    code_key: Option<Arc<[u8]>>,
    /// linear memory is a buffer of its own from the transport (D-070), not a region
    /// of the window
    own_mem: bool,
    /// swapped out (D-072): `ctx` is not this program's until `unpark`
    parked: Option<Parked>,
    /// the last snapshot's buffers, for the next park: a turn's switch allocates
    /// nothing (D-089, `Vals`)
    spare: Option<Parked>,
    /// where the save engine keeps the context's regions while it is parked (VERSION
    /// 12): (window offset, a buffer of its own from the transport, else a region of
    /// the window's memory pool of `img_bytes`); made at the first park
    image: Option<(u64, bool)>,
    /// when it got its context
    since: Instant,
    /// when a host call last looked whether the owner is gone (once a TICK)
    looked: Instant,
    pub swaps: u64,
    mem_max_pages: u32,
    generation: u32,
    granted: u64,
    /// the imports granted that share the bit MORE_IMPORT
    more: Vec<u32>,
    /// data segments dropped by data.drop (memory.init, D-068)
    dropped: Vec<bool>,
    /// element segments dropped by elem.drop (table.init)
    edropped: Vec<bool>,
    /// host-call index -> its result types
    rtypes: HashMap<u32, Vec<u8>>,
    ptypes: HashMap<u32, Vec<u8>>,
    pub host_calls: u64,
    pub host_ns: u64,
    /// host-call stages (WPU_PROFILE): total ns and count per stage, see PROF_STAGES
    pub prof: Option<Box<[(u64, u64); PROF_N]>>,
    /// when the last RESUME (or INVOKE) was written, when the stop was seen
    t_go: Option<Instant>,
    t_stop: Option<Instant>,
    t_res: Option<Instant>,
    cyc_go: u32,
    pub port_fallbacks: u64,
    /// the threads of its program (R2), and its mailbox slot among them (0: main)
    pub group: Option<Arc<Group>>,
    pub slot: usize,
    /// a thread: the memory region is the main thread's (never allocated, zeroed or
    /// freed here)
    shared_mem: bool,
    /// MEM as last written to the context (`go` brings it up to the group's)
    mem_seen: u32,
    /// the import `wasi.thread-spawn`, if the program has it (served by the host)
    spawn_idx: Option<u32>,
    /// its domain in the core's slots (VERSION 11; 0 without them), in each context
    /// it takes
    dom: u8,
    /// the entry of its cabi_realloc (WASI 0.2, R3), if it has one
    realloc: Option<u32>,
    /// it runs cabi_realloc from inside a host call (`allocate_in_guest`)
    nested: bool,
    /// a function runs above a host call the program was left in: not to be left itself
    above: bool,
    /// the host call it was left in (D-101)
    left: Option<LeftIn>,
    /// the result types of the call it is in
    returns: Vec<u8>,
    /// its gates' number (after the table), and the tag others' gates name it by (D-105)
    gates: u32,
    tag: Option<u16>,
    /// the core may enter it through a gate (OPEN), as far as the manager knows: since
    /// then it may have been entered
    opened: bool,
    /// a caller entered it through a gate, and stopped before it returned: the call goes
    /// on as an ordinary one (`call_index`)
    entered: Option<Entered>,
}

/// How far a call through a gate was when the manager took it over.
#[derive(Debug, PartialEq)]
enum Entered {
    /// stopped in a host call, or halted: as the context says
    Stopped,
    /// returned; its result, if it has one, in the low bits
    Done(u64),
    Trapped { code: u32, pc: u32 },
}

/// What a new thread of a program takes from the one that spawns it (R2): the
/// program's memory region and page limit.
#[derive(Debug, Clone, Copy)]
pub struct Seed {
    mem_base: u32,
    mem_bytes: u32,
    max_pages: u32,
}

pub trait Host {
    /// Serve host call `idx` (an import's Wasm function index) with `args`; `mem`
    /// is the context's linear memory.
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult;
    /// Go on with the call that answered `HostResult::Guest`: the blocks' addresses.
    fn resume(&mut self, _at: &[u64], _mem: &mut Mem) -> HostResult {
        HostResult::Fail("no call waits for memory".into())
    }
    /// `n` bytes at `off` of the list `k` that the running program's caller lends it
    /// (D-110); None: not in it. Without such a call every list is empty.
    fn lent(&mut self, _k: u32, off: u32, n: u32) -> Option<Vec<u8>> {
        (off as u64 + n as u64 == 0).then(Vec::new)
    }
    /// The program's owner is gone (a client closed its connection): halt it.
    fn cancelled(&mut self) -> bool {
        false
    }
    /// The program's owner is stopped (SIGSTOP, Ctrl-Z, a debugger): the context
    /// is halted until it continues, then resumed where it stopped.
    fn paused(&mut self) -> bool {
        false
    }
    /// Another program, or another thread of this one, waits for a context, and none
    /// is free (D-072, D-087): a thread gives its context up while its owner is
    /// stopped, while it waits idle, or while a host call blocks.
    fn contended(&mut self) -> bool {
        false
    }
    /// The thread was parked: its context is free for others. `idle`: the thread will
    /// not want one for a while (it waits idle, or in a host call), so its program's
    /// next turn asks for none for it.
    fn give_back(&mut self, _ctx: u32, _idle: bool) {}
    /// Wait for a context to continue in; None: the program's owner is gone.
    fn take(&mut self) -> Option<u32> {
        None
    }
    /// The program's turn is over (D-087): each of its threads gives its context
    /// back now.
    fn releasing(&mut self) -> bool {
        false
    }
    /// Another thread of the program waits for a context (D-087): this one, WAITING in
    /// its own, claims to hand it over. False: none asked, or another claimed.
    fn claim(&mut self) -> bool {
        false
    }
    /// A claim this thread could not keep (a notify woke it before it parked).
    fn unclaim(&mut self) {}
    /// Another thread of the program waits for a context, and none was handed over: a
    /// thread that has run for a slice gives its own up.
    fn siblings_wait(&mut self) -> bool {
        false
    }
    /// The thread, parked in a wait, has waited for long (`Still`): it is idle now.
    fn went_idle(&mut self) {}
    /// The program's turns that have ended, where its threads run only in its turns
    /// and those are short (the core's slots); None: its time is wall time.
    fn turns_ended(&mut self) -> Option<u64> {
        None
    }
    /// wasi.thread-spawn (R2): start a thread that runs `wasi_thread_start(tid, arg)`
    /// on the program's memory (`seed`); its id (> 0), or -1 if it cannot start.
    fn spawn(&mut self, _seed: Seed, _arg: u32) -> i32 {
        -1
    }
}

/// Since when a thread is in the same wait. A wait is idle after a tick in which its
/// partners could have ended it (D-086). With the core's slots they run only in the
/// program's own turns: four programs' turns are 100 ms in 400, so by wall time every
/// parked wait would be idle by its program's next turn, which would then get too few
/// contexts (a ring swaps at every hop); one whole turn of its own must have passed.
struct Still {
    at: Instant,
    turns: Option<u64>,
}

impl Still {
    fn now(host: &mut dyn Host) -> Still {
        Still { at: Instant::now(), turns: host.turns_ended() }
    }

    fn long(&self, host: &mut dyn Host) -> bool {
        match (self.turns, host.turns_ended()) {
            // the turn it began in, and a whole one after it
            (Some(a), Some(b)) => b >= a + 2,
            _ => self.at.elapsed() >= TICK,
        }
    }
}

impl Program {
    /// Allocate a context's regions for `img`, load it and run its start function.
    /// `grants`: the host-call indexes (import function indexes) the host serves.
    pub fn new(wpu: Arc<Wpu>, img: Image, ctx: u32, grants: &[u32], lim: Limits)
               -> Result<Program, String> {
        Program::build(wpu, Arc::new(img), ctx, grants, lim, None)
    }

    /// `new` with the image shared (the daemon may try again: `NO_BUFFER`).
    pub fn new_arc(wpu: Arc<Wpu>, img: Arc<Image>, ctx: u32, grants: &[u32], lim: Limits)
                   -> Result<Program, String> {
        Program::build(wpu, img, ctx, grants, lim, None)
    }

    /// A thread of a program (R2, D-077) in context `ctx`, mailbox slot `slot` of
    /// `group`: a new instance of `img` on the program's code and memory (`seed`, from
    /// any of its threads): globals and table anew, memory as it is, no data
    /// segments. Its start function has not run yet (`run_start`).
    pub fn new_thread(wpu: Arc<Wpu>, img: Arc<Image>, ctx: u32, grants: &[u32], lim: Limits, seed: Seed,
                      group: Arc<Group>, slot: usize) -> Result<Program, String> {
        let mut p = Program::build(wpu, img, ctx, grants, lim, Some((seed, group, slot)))?;
        p.mem_max_pages = seed.max_pages;
        Ok(p)
    }

    /// The program's threads (R2): every program has a group, of one at first.
    pub fn group(&self) -> &Arc<Group> {
        self.group.as_ref().expect("a program has a group")
    }

    /// What a thread spawned from this program needs (`new_thread`).
    pub fn seed(&self) -> Seed {
        Seed { mem_base: self.bases[P_MEM], mem_bytes: self.sizes[P_MEM], max_pages: self.mem_max_pages }
    }

    /// `thread`: a thread's (seed, group, slot); None: a program's main thread.
    fn build(wpu: Arc<Wpu>, img: Arc<Image>, ctx: u32, grants: &[u32], lim: Limits,
             thread: Option<(Seed, Arc<Group>, usize)>) -> Result<Program, String> {
        if uses_internal(&img, regs::image::FLOAT_NAME) {
            return Err("image computes floats in the host (converted with floats=host); \
                        the native manager runs floats on the core only".into());
        }
        if img.needs_float_unit() && !wpu.float_unit {
            return Err("the program needs a core with the float unit".into());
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
        // the most it can grow to: a buffer of its own (D-070) or a region of the window
        let region_pages = if img.memory.is_some() { max_pages } else { 0 };
        let code_len = (img.code.len() as u32).div_ceil(4) * 4;
        // (gates begin where the table ends: a table that may grow leaves no room)
        let gates = if table_reserve(&img) > img.table_size.unwrap_or(0) { 0 } else { lim.gates.min(MAX_GATES) };
        let mut sizes = [code_len, lim.stack_slots, lim.call_depth, img.globals.len() as u32,
                         table_reserve(&img) + gates,
                         u32::try_from(region_pages as u64 * PAGE).map_err(|_| "memory too large")?];
        if let Some((seed, _, _)) = &thread {
            sizes[P_MEM] = seed.mem_bytes;
        }
        let rbase = REG | CTX_REGS | ctx << 8;
        let mut p = Program { wpu: wpu.clone(), img, ctx, rbase, bases: [0; 6], sizes, code_key: None, own_mem: false,
                              parked: None, spare: None, image: None, since: Instant::now(),
                              looked: Instant::now(), swaps: 0,
                              mem_max_pages: max_pages, generation: 0, granted: 0, more: Vec::new(), dropped: Vec::new(), edropped: Vec::new(), rtypes: HashMap::new(), ptypes: HashMap::new(),
                              host_calls: 0, host_ns: 0, port_fallbacks: 0,
                              prof: std::env::var_os("WPU_PROFILE").map(|_| Box::new([(0, 0); PROF_N])),
                              t_go: None, t_stop: None, t_res: None, cyc_go: 0,
                              group: None, slot: 0, shared_mem: thread.is_some(), mem_seen: 0,
                              spawn_idx: None, dom: lim.dom, realloc: None, nested: false,
                              above: false, left: None, returns: Vec::new(), gates, tag: None, opened: false,
                              entered: None };
        p.realloc = p.img.component.as_ref().and_then(|c| c.realloc).and_then(|i| p.img.func(i)).map(|f| f.0);
        if ctx >= wpu.nctx {
            return Err(format!("no context {ctx} (the WPU has {})", wpu.nctx));
        }
        let mem_base = thread.as_ref().map(|t| t.0.mem_base);
        let (group, slot) = match thread {
            Some((_, g, slot)) => (g, slot),
            None => (Group::new(wpu.clone(), 0, crate::threads::MAX_THREADS), 0),
        };
        group.hold(slot, Some(ctx));
        p.group = Some(group);
        p.slot = slot;
        let code: Arc<[u8]> = {
            let mut c = p.img.code.clone();
            c.resize(code_len as usize, 0);
            c.into()
        };
        let write_code = p.allocate(code.clone(), mem_base)?;
        p.stop_and_ready();
        p.set(r::DOM, p.dom as u32);
        p.set(r::GROUP, p.group().place().link);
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
        if gates > 0 {
            p.wr64_block(p.region(P_TABLE) + 8 * table.len() as u32, &vec![0; gates as usize]);
            p.set(r::GATES, gates);
        }
        if p.shared_mem {
            // a thread: the memory is shared and set up (its size is the program's;
            // `go` raises it if a thread grows it meanwhile)
            let mem = p.group().mem();
            p.set(r::MEM, mem);
            p.mem_seen = mem;
        } else {
            let n = min_pages as u64 * PAGE;
            p.set(r::MEM, n as u32);
            p.mem_seen = n as u32;
            p.group().set_mem(n as u32);
            p.fill_zero(0, n as u32); // the region may hold an earlier tenant's data
            for (off, d) in &p.img.data {
                if *off as u64 + d.len() as u64 > n {
                    return Err("instantiation: data segment out of memory".into());
                }
            }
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
            p.granted |= 1 << idx.min(regs::image::MORE_IMPORT);
        }
        p.more = grants.iter().copied().filter(|&i| i >= regs::image::MORE_IMPORT).collect();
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
        let imports = || p.img.imports.iter().filter(|im| im.module != regs::image::FLOAT_MODULE);
        let rtypes = imports()
            .map(|im| (im.wasm_index, p.img.types[im.type_id as usize].results.clone())).collect();
        let ptypes = imports()
            .map(|im| (im.wasm_index, p.img.types[im.type_id as usize].params.clone())).collect();
        (p.rtypes, p.ptypes) = (rtypes, ptypes);
        p.spawn_idx = spawn_import(&p.img);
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
    fn allocate(&mut self, code: Arc<[u8]>, mem_base: Option<u32>) -> Result<bool, String> {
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
            if i == P_MEM && let Some(b) = mem_base {
                got[i] = b; // a thread: the main thread's memory
                continue;
            }
            // (a program without a memory needs no buffer: a region of none, in the window)
            let b = if i == P_MEM && self.sizes[i] > 0 {
                match self.wpu.t.alloc_mem(self.sizes[i] as u64, spawn_import(&self.img).is_none()) {
                    Some(Ok(off)) => {
                        self.own_mem = true;
                        Ok(off as u32)
                    }
                    Some(Err(e)) => Err(format!("{NO_BUFFER}: {e}")),
                    None => sh.pools[i].alloc(self.sizes[i]).ok_or(String::new()),
                }
            } else {
                sh.pools[i].alloc(self.sizes[i]).ok_or(String::new())
            };
            match b {
                Ok(b) => got[i] = b,
                Err(e) => {
                    for k in 0..i {
                        if !(k == P_CODE && shared.is_some()) && !(k == P_MEM && mem_base.is_some()) {
                            sh.pools[k].free(got[k], self.sizes[k]);
                        }
                    }
                    let why = if e.is_empty() { String::new() } else { format!(" ({e})") };
                    return Err(format!("context {}: no room for {} in {}{why}", self.ctx, self.sizes[i], POOLS[i]));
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
        self.free_image();
        if let Some(g) = &self.group {
            g.hold(self.slot, None);
        }
        let Some(key) = self.code_key.take() else { return };
        if let Some(t) = self.tag.take() {
            self.wpu.tags.lock().unwrap().remove(&t);
        }
        if self.parked.take().is_some() {
            // swapped out: its block-RAM regions are already free and the context is
            // someone else's; only code and memory remain
            self.drop_code(&key);
            let mut sh = self.wpu.sh.lock().unwrap();
            if self.shared_mem {
                // a thread: the memory is the main thread's
            } else if self.own_mem {
                drop(sh);
                self.wpu.t.free_mem(self.bases[P_MEM] as u64);
                self.own_mem = false;
            } else {
                sh.pools[P_MEM].free(self.bases[P_MEM], self.sizes[P_MEM]);
            }
            return;
        }
        self.stop_and_ready();
        // a buffer of its own goes back to the kernel, which zeroes pages before it
        // hands them out again; a region of the window is zeroed for the next program
        // (a thread's memory is the main thread's, which goes last), as far as the
        // memory ever reached: it only grows, and above it the program never wrote
        // (each page is zeroed before the program sees it, at load or memory.grow)
        if !self.own_mem && !self.shared_mem {
            let used = self.group.as_ref().map_or(self.sizes[P_MEM], |g| g.mem()).min(self.sizes[P_MEM]);
            self.set(r::MEM, used);
            self.fill_zero(0, used);
        }
        let mut sh = self.wpu.sh.lock().unwrap();
        for (i, &(_, _, breg)) in POOL_REGS.iter().enumerate() {
            self.set(breg, self.bases[i]);
            if i == P_CODE {
                let e = sh.code.get_mut(&key).unwrap();
                e.1 -= 1;
                if e.1 == 0 {
                    sh.code.remove(&key);
                    sh.pools[i].free(self.bases[i], self.sizes[i]);
                }
                continue;
            }
            if i == P_MEM && (self.own_mem || self.shared_mem) {
                continue;
            }
            sh.pools[i].free(self.bases[i], self.sizes[i]);
        }
        drop(sh);
        if self.own_mem || self.shared_mem {
            self.set(r::MEM_BASE, 0);
            self.set(r::MEM, 0);
        }
        if self.own_mem {
            self.wpu.t.free_mem(self.bases[P_MEM] as u64);
            self.own_mem = false;
        }
        self.set(r::CAP_LO, 0);
        self.set(r::CAP_HI, 0);
        self.set(r::DEBUG, 0);
        self.set(r::LINK, 0);
        self.set(r::GROUP, 0);
    }

    /// The context ready for a new holder: a poke of it was for the last one (a
    /// thread poked in a host call leaves its context poked; the next holder's first
    /// wait would end at once, D-089). A release or handoff meant for the new holder
    /// is not lost: its run loop asks `releasing` after each start, and a handoff is
    /// asked again every POLL.
    fn stop_and_ready(&self) {
        self.wpu.with_swait(self.ctx, || stop_ctx(&*self.wpu.t, self.ctx));
        self.wpu.unpoke(self.ctx);
    }

    /// WPU_MGR_TRACE: a thread's starts and stops with its context's registers.
    fn tlog(&self, what: std::fmt::Arguments) {
        if trace() {
            let g = |o| self.reg(o);
            eprintln!("[thr s{} c{}] {what}: st {} pc {:#x} sp {} csp {} fp {} gen {}", self.slot, self.ctx,
                      g(r::STATE), g(r::PC), g(r::SP), g(r::CSP), g(r::FP), g(r::GEN));
        }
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
        self.saved64(r::RET_LO).unwrap_or_else(|| self.reg64(r::RET_LO))
    }
    pub fn cycles(&self) -> u64 {
        self.saved64(r::CYC_LO).unwrap_or_else(|| self.reg64(r::CYC_LO))
    }
    /// A 64-bit register of a parked program (its context is someone else's).
    fn saved64(&self, lo: u32) -> Option<u64> {
        let pk = self.parked.as_ref()?;
        let g = |o| pk.regs.iter().find(|x| x.0 == o).map_or(0, |x| x.1) as u64;
        Some(g(lo) | g(lo + 4) << 32)
    }
    /// Swap out (D-072): save the context (registers, the used parts of its stack,
    /// call stack, globals and table) and free its block-RAM regions; code and memory
    /// stay. The context must be stopped (HALTED, PREEMPTED, HOSTCALL or READY).
    /// Returns the context, now READY and free for another program.
    pub fn park(&mut self) -> Result<u32, String> {
        if self.parked.is_some() {
            return Err("already parked".into());
        }
        self.tlog(format_args!("park"));
        self.settle()?;
        let st = self.reg(r::STATE);
        let state = match st {
            S_HALTED | S_PREEMPTED => S_HALTED,
            S_HOSTCALL | S_READY => st,
            _ => return Err(format!("context {}: cannot park in state {st}", self.ctx)),
        };
        // into the last snapshot's buffers, which are large enough after a turn or two
        let mut pk = self.spare.take().unwrap_or_default();
        pk.state = state;
        pk.regs.clear();
        pk.regs.extend(PARK_REGS.iter().map(|&o| (o, self.reg(o))));
        let regs = &pk.regs;
        let get = |o: u32| regs.iter().find(|x| x.0 == o).map_or(0, |x| x.1) as usize;
        // a host call's arguments sit above SP, its results go there
        let top = get(r::SP) + if state == S_HOSTCALL { get(r::HC_NARGS).max(get(r::HC_NRES)) } else { 0 };
        let n = [top, get(r::CSP), get(r::N_GLOBALS), get(r::TABLE_LEN) + get(r::GATES)];
        // the regions: by the save engine into the program's image (VERSION 12), or
        // through the port into the manager's memory if it has no image
        pk.seen = swap_check().then(|| {
            [P_STACK, P_CSTACK, P_GLOBALS, P_TABLE].iter().zip(n)
                .map(|(&i, n)| self.rd64_block(self.region(i), n.min(self.sizes[i] as usize)))
                .collect::<Vec<_>>().try_into().unwrap()
        });
        pk.in_image = self.image_at().is_some_and(|img| self.wpu.engine_copy(self.ctx, img, CMD_SAVE, self.dom));
        for (k, (v, i)) in [(&mut pk.stack, P_STACK), (&mut pk.cstack, P_CSTACK), (&mut pk.globals, P_GLOBALS),
                            (&mut pk.table, P_TABLE)].into_iter().enumerate() {
            v.clear();
            if !pk.in_image {
                v.resize(n[k].min(self.sizes[i] as usize), 0);
                self.rd64_into(self.region(i), v);
            }
        }
        if let (true, Some(seen)) = (pk.in_image, &pk.seen) {
            self.image_check("after the save", seen);
        }
        self.set(r::STATE, S_READY);
        self.set(r::CAP_LO, 0);
        self.set(r::CAP_HI, 0);
        self.set(r::DEBUG, 0);
        {
            let mut sh = self.wpu.sh.lock().unwrap();
            for i in [P_STACK, P_CSTACK, P_GLOBALS, P_TABLE] {
                sh.pools[i].free(self.bases[i], self.sizes[i]);
            }
        }
        if swap_check() {
            let g = |o: u32| pk.regs.iter().find(|x| x.0 == o).map_or(0, |x| x.1);
            eprintln!("[park] ctx {} state {} pc {:#x} sp {} csp {} stack {} table {} bases {:?}", self.ctx, pk.state,
                      g(r::PC), g(r::SP), g(r::CSP), pk.stack.len(), pk.table.len(), self.bases);
        }
        if let Some(g) = &self.group {
            g.hold(self.slot, None);
        }
        self.parked = Some(pk);
        self.swaps += 1;
        Ok(self.ctx)
    }

    /// Swap in (D-072) to context `ctx` (free, READY): new block-RAM regions, the
    /// saved registers and contents, the saved state (HOSTCALL: the pending call).
    pub fn unpark(&mut self, ctx: u32) -> Result<(), String> {
        if self.is_parked() {
            self.follow()?;
        }
        let pk = self.parked.take().ok_or("not parked")?;
        {
            let mut sh = self.wpu.sh.lock().unwrap();
            let (mut got, mut ng) = ([(0, 0); 4], 0);
            for i in [P_STACK, P_CSTACK, P_GLOBALS, P_TABLE] {
                match sh.pools[i].alloc(self.sizes[i]) {
                    Some(b) => {
                        got[ng] = (i, b);
                        ng += 1;
                    }
                    None => {
                        for &(k, b) in &got[..ng] {
                            sh.pools[k].free(b, self.sizes[k]);
                        }
                        drop(sh);
                        self.parked = Some(pk);
                        return Err(format!("no room for {} in {} to swap in", self.sizes[i], POOLS[i]));
                    }
                }
            }
            for &(i, b) in &got[..ng] {
                self.bases[i] = b;
            }
        }
        self.ctx = ctx;
        self.rbase = REG | CTX_REGS | ctx << 8;
        self.stop_and_ready();
        self.set(r::DOM, self.dom as u32);
        if let Some(g) = &self.group {
            g.hold(self.slot, Some(ctx));
            self.set(r::GROUP, g.place().link);
        }
        for (i, &(_, _, breg)) in POOL_REGS.iter().enumerate() {
            self.set(breg, self.bases[i]); // also clears the region's limit
        }
        for &(o, v) in &pk.regs {
            self.set(o, v);
        }
        if let Some(t) = self.tag {
            self.set(r::LINK, (t as u32) << 16);
        }
        // the regions: from the image by the engine, as many slots as the registers
        // just restored say (as at the save); else (no image) through the port
        let mut pk = pk;
        if pk.in_image {
            let img = self.image.map_or(0, |x| x.0);
            if let Some(seen) = &pk.seen {
                self.image_check("before the load", seen);
            }
            if !self.wpu.engine_copy(ctx, img, CMD_LOAD, self.dom) {
                // the core refused (it cannot, for the image the save used): the same
                // slots through the port, read from the image in DDR
                let [s, c, gl, tb] = self.image_regions();
                (pk.stack, pk.cstack, pk.globals, pk.table) = (s, c, gl, tb);
                pk.in_image = false;
            }
        }
        if !pk.in_image {
            self.wr64_block(self.region(P_STACK), &pk.stack);
            self.wr64_block(self.region(P_CSTACK), &pk.cstack);
            self.wr64_block(self.region(P_GLOBALS), &pk.globals);
            self.wr64_block(self.region(P_TABLE), &pk.table);
        }
        if pk.state != S_READY {
            self.set(r::STATE, pk.state);
        }
        // MEM as saved: `go` raises it to the program's if a thread grew it meanwhile
        self.mem_seen = pk.regs.iter().find(|x| x.0 == r::MEM).map_or(0, |x| x.1);
        if swap_check() {
            self.swap_check(&pk);
        }
        self.spare = Some(pk);
        self.generation = self.reg(r::GEN);
        self.since = Instant::now();
        self.tlog(format_args!("unparked"));
        Ok(())
    }

    pub fn is_parked(&self) -> bool {
        self.parked.is_some()
    }

    /// Swapped out: go to the thread's core if that is another one by now (R4 steps C and E).
    /// Its memory and its image stay; its code goes into that core's code area, unless it
    /// is there. A program holds no context while it moves, so one that has a context for
    /// this `Program` stays where it is until that is given back.
    fn follow(&mut self) -> Result<(), String> {
        let Some(g) = self.group.clone() else { return Ok(()) };
        if let Some(d) = g.iso.get().and_then(|t| t.1.dom()) {
            self.dom = d;
        }
        let to = g.wpu(self.slot);
        if Arc::ptr_eq(&to, &self.wpu) {
            return Ok(());
        }
        let Some(key) = self.code_key.clone() else { return Ok(()) };
        let base = to.hold_code(&key, self.sizes[P_CODE])?;
        self.drop_code(&key);
        self.tlog(format_args!("moved from core {} to {}", self.wpu.core, to.core));
        self.wpu = to;
        self.bases[P_CODE] = base;
        Ok(())
    }

    fn drop_code(&self, key: &Arc<[u8]>) {
        self.wpu.drop_code(key, self.sizes[P_CODE]);
    }

    /// Its code and the room that takes, for `Wpu::hold_code`.
    pub fn code(&self) -> Option<(Arc<[u8]>, u32)> {
        self.code_key.clone().map(|k| (k, self.sizes[P_CODE]))
    }

    /// Add the time since `t0` to stage `i` (WPU_PROFILE); returns now.
    pub fn prof_add(&mut self, i: usize, t0: Instant) -> Instant {
        let now = Instant::now();
        if let Some(p) = self.prof.as_mut() {
            p[i].0 += (now - t0).as_nanos() as u64;
            p[i].1 += 1;
        }
        now
    }
    fn prof_ns(&mut self, i: usize, ns: u64) {
        if let Some(p) = self.prof.as_mut() {
            p[i].0 += ns;
            p[i].1 += 1;
        }
    }

    /// The stages' mean times per host call, one line each (WPU_PROFILE).
    pub fn prof_report(&self) -> Option<String> {
        let p = self.prof.as_ref()?;
        let n = self.host_calls.max(1) as f64;
        let mut out = format!("host-call profile, {} calls (mean us per call):", self.host_calls);
        let mut sum = 0.0;
        for (i, name) in PROF_STAGES.iter().enumerate() {
            let us = p[i].0 as f64 / 1e3 / n;
            if i < 7 {
                sum += us;
            }
            out += &format!("\n  {us:8.2}  {name} ({} samples)", p[i].1);
        }
        out += &format!("\n  {sum:8.2}  total per call (stages 0-6)");
        Some(out)
    }

    /// Bytes of the program's image: every slot its regions may hold (VERSION 12).
    fn img_bytes(&self) -> u64 {
        8 * [P_STACK, P_CSTACK, P_GLOBALS, P_TABLE].iter().map(|&i| self.sizes[i] as u64).sum::<u64>()
    }

    /// The program's image for the save engine, made at its first park: a buffer of its
    /// own (the board), else a region of the window's memory pool; None if there is no
    /// room (its regions then go through the port).
    fn image_at(&mut self) -> Option<u64> {
        if self.image.is_none() {
            let n = self.img_bytes();
            self.image = match self.wpu.t.alloc_mem(n, false) {
                Some(Ok(off)) => Some((off, true)),
                Some(Err(_)) => None,
                None => {
                    let mut sh = self.wpu.sh.lock().unwrap();
                    let at = sh.images_at;
                    sh.images.alloc(n as u32).map(|b| ((at + b) as u64, false))
                }
            };
        }
        self.image.map(|x| x.0)
    }

    fn free_image(&mut self) {
        if let Some((off, own)) = self.image.take() {
            if own {
                self.wpu.t.free_mem(off);
            } else {
                let n = self.img_bytes() as u32;
                let mut sh = self.wpu.sh.lock().unwrap();
                let at = sh.images_at;
                sh.images.free(off as u32 - at, n);
            }
        }
    }

    /// The regions the image holds, read from DDR: as many slots of each as the
    /// context's registers say (the engine's rule, `CMD_SAVE` in docs/core.md), once
    /// the cache's write buffer has drained.
    fn image_regions(&self) -> [Vec<u64>; 4] {
        let t = &self.wpu.t;
        while t.read(REG | g::MCACHE) & 1 == 0 {}
        let top = (self.reg(r::SP) + self.reg(r::HC_NARGS).max(self.reg(r::HC_NRES))).min(self.reg(r::STACK_LIM));
        let n = [top, self.reg(r::CSP).min(self.reg(r::CSTACK_LIM)), self.reg(r::N_GLOBALS),
                 self.reg(r::TABLE_LEN) + self.reg(r::GATES)];
        let mut off = self.image.map_or(0, |x| x.0);
        n.map(|k| {
            let mut b = vec![0u8; 8 * k as usize];
            t.ddr_read(off, &mut b);
            off += b.len() as u64;
            b.chunks_exact(8).map(|c| u64::from_le_bytes(c.try_into().unwrap())).collect()
        })
    }

    /// Tests: the image in DDR against the regions as the port read them (`seen`).
    fn image_check(&self, when: &str, seen: &[Vec<u64>; 4]) {
        for ((img, want), i) in self.image_regions().iter().zip(seen).zip([P_STACK, P_CSTACK, P_GLOBALS, P_TABLE]) {
            // (the image may hold more: the engine takes the last host call's slots above
            // SP whatever the context stopped for)
            for k in 0..want.len() {
                if img.get(k) != want.get(k) {
                    eprintln!("[swap] ctx {} image {when}: {} [{k}] of {}: {:x?} != {:x?} (image at {:#x})", self.ctx,
                              POOLS[i], want.len(), img.get(k), want.get(k), self.image.map_or(0, |x| x.0));
                }
            }
        }
    }

    /// Tests: read back what `unpark` restored and report every difference.
    fn swap_check(&self, pk: &Parked) {
        let mut bad = Vec::new();
        for &(o, v) in &pk.regs {
            let got = self.reg(o);
            // (another thread may grow the shared memory meanwhile: the core raises MEM
            // in every context of the program)
            if got != v && !(o == r::MEM && (self.shared_mem || self.spawn_idx.is_some()) && got > v) {
                bad.push(format!("reg {o:#x}: {got:#x} != {v:#x}"));
            }
        }
        let regions = match &pk.seen {
            Some([s, c, gl, tb]) => [s, c, gl, tb],
            None => [&pk.stack, &pk.cstack, &pk.globals, &pk.table],
        };
        for (i, want) in [P_STACK, P_CSTACK, P_GLOBALS, P_TABLE].into_iter().zip(regions) {
            let got = self.rd64_block(self.region(i), want.len());
            if let Some(k) = (0..want.len()).find(|&k| got[k] != want[k]) {
                bad.push(format!("{} [{k}]: {:#x} != {:#x}", POOLS[i], got[k], want[k]));
            }
        }
        let st = self.reg(r::STATE);
        eprintln!("[swap] ctx {} state {st} (saved {}) pc {:#x} sp {} csp {} bases {:?}: {}", self.ctx, pk.state,
                  self.reg(r::PC), self.reg(r::SP), self.reg(r::CSP), self.bases,
                  if bad.is_empty() { "ok".to_string() } else { bad.join("; ") });
    }

    /// Park and give the context back to the host (`idle`: `Host::give_back`).
    fn park_out(&mut self, host: &mut dyn Host, idle: bool) -> Result<(), String> {
        crate::mark::mark(crate::mark::M::Park0, self.ctx as u64, 0);
        let c = self.park()?;
        crate::mark::mark(crate::mark::M::Park1, c as u64, 0);
        host.give_back(c, idle);
        Ok(())
    }

    /// Get a context back (waiting for it) and unpark there; false: the owner left.
    fn park_in(&mut self, host: &mut dyn Host) -> Result<bool, String> {
        let Some(c) = host.take() else { return Ok(false) };
        crate::mark::mark(crate::mark::M::Unpark0, c as u64, 0);
        if let Err(e) = self.unpark(c) {
            host.give_back(c, false);
            return Err(e);
        }
        crate::mark::mark(crate::mark::M::Unpark1, c as u64, 0);
        Ok(true)
    }

    // ------------------------------------------- a composition's programs (D-098)
    /// Into a context, if it was swapped out; false: the owner left.
    pub fn resident(&mut self, host: &mut dyn Host) -> Result<bool, String> {
        Ok(!self.is_parked() || self.park_in(host)?)
    }

    /// The last call returned: it may be swapped out, or called again.
    pub fn returned(&mut self) {
        if !self.is_parked() && self.left.is_none() {
            self.set(r::STATE, S_READY);
        }
    }

    // ------------------------------------------- calls through gates (D-105)
    /// A tag of its own among the live programs, for others' gates to name it by.
    pub fn give_tag(&mut self) -> Result<u16, String> {
        if let Some(t) = self.tag {
            return Ok(t);
        }
        let mut tags = self.wpu.tags.lock().unwrap();
        let t = (1..=u16::MAX).find(|t| !tags.contains(t)).ok_or("no tag left")?;
        tags.insert(t);
        drop(tags);
        self.tag = Some(t);
        if !self.is_parked() {
            self.set(r::LINK, (t as u32) << 16);
        }
        Ok(t)
    }

    /// Write its gates, before it runs: those with room (`Limits::gates`).
    pub fn set_gates(&mut self, gates: &[Gate]) {
        let at = self.region(P_TABLE) + 8 * self.img.table_size.unwrap_or(0);
        for g in gates.iter().filter(|g| g.import < self.gates && g.nargs as usize <= MAX_GATE_ARGS) {
            let lend = |k: usize| g.lends[k].map_or(0, |(at, unit)| at as u64 + 1 | (unit as u64) << 4);
            let e = (g.entry & 0xFF_FFFF) as u64 | lend(1) << 24 | (g.tag as u64) << 32 | (g.nargs as u64) << 48
                | lend(0) << 52 | 1 << 63;
            self.wr64_block(at + 8 * g.import, &[e]);
        }
    }

    /// Its own gates, usable or not: a function that may not leave the program
    /// (cabi_realloc) runs without them.
    fn use_gates(&self, on: bool) {
        if self.gates > 0 {
            self.set(r::GATES, if on { self.gates } else { 0 });
        }
    }

    /// Resident and idle: the core may enter it through a gate. Whatever the manager
    /// writes to its context after this shuts it.
    pub fn open(&mut self) {
        if self.tag.is_some() && !self.is_parked() && self.left.is_none() && self.entered.is_none() {
            self.set(r::CMD, CMD_OPEN);
            self.opened = true;
        }
    }

    /// If the core entered it through a gate since it was opened and it has not
    /// returned to its caller: stop it, and keep what the call came to for
    /// `call_index`. Its caller waits in an ordinary host call by then.
    pub fn settle(&mut self) -> Result<(), String> {
        if !std::mem::take(&mut self.opened) || self.is_parked() {
            return Ok(());
        }
        if self.reg(r::LINK) & 2 == 0 {
            // never entered, or every call returned, the last one leaving it DONE: idle
            // again, and shut
            self.set(r::STATE, S_READY);
            return Ok(());
        }
        let end = Instant::now() + Duration::from_secs(1);
        while crate::transport::live(&*self.wpu.t, self.ctx) {
            // (again each time: the core drops a HALT that loses to another stop)
            self.set(r::CMD, CMD_HALT);
            self.wpu.wait_stop(self.ctx, HALT_WAIT);
            self.wpu.unpoke(self.ctx);
            if Instant::now() > end {
                return Err(format!("context {}: a call through a gate does not stop", self.ctx));
            }
        }
        self.generation = self.reg(r::GEN);
        self.entered = Some(match self.reg(r::STATE) {
            S_DONE => {
                let mut v = [0u64];
                self.rd64_into(self.region(P_STACK), &mut v);
                self.set(r::STATE, S_READY);
                Entered::Done(v[0])
            }
            S_TRAPPED => {
                let (code, pc) = (self.reg(r::TRAP), self.reg(r::TRAP_PC));
                self.set(r::STATE, S_READY);
                Entered::Trapped { code, pc }
            }
            _ => Entered::Stopped,
        });
        Ok(())
    }

    /// The composition is over: a call the program was left in will not go on.
    pub fn abandon(&mut self) {
        self.left = None;
        self.entered = None;
        self.returned();
    }

    /// Go on with the call it was left in, whose results are `res` (D-101).
    pub fn go_on(&mut self, res: &[u64], host: &mut dyn Host) -> Result<Outcome, String> {
        let l = self.left.take().ok_or("the program was not left in a call")?;
        if res.len() != l.nres {
            return Err(format!("{} results for a call that has {}", res.len(), l.nres));
        }
        let mut w = [0u64; 16];
        for (w, (x, m)) in w.iter_mut().zip(res.iter().zip(&l.masks)) {
            *w = x & m;
        }
        self.wr64_block(self.region(P_STACK) + 8 * l.sp, &w[..l.nres]);
        self.go(CMD_RESUME | self.generation << 16);
        self.t_go = None;
        self.until_done(host)
    }

    /// Call function `idx` while the program is left in a host call: above that call.
    pub fn call_above(&mut self, idx: u32, args: &[u64], host: &mut dyn Host) -> Result<Outcome, String> {
        let sp = self.left.as_ref().ok_or("the program was not left in a call")?.sp;
        let (entry, ft) = self.func(idx)?;
        if args.len() != ft.params.len() {
            return Err(format!("function {idx} takes {} arguments", ft.params.len()));
        }
        let a: Vec<u64> = args.iter().zip(&ft.params).map(|(v, t)| v & vmask(*t)).collect();
        let keep = KEEP.map(|o| self.reg(o));
        let mut v = vec![0; ft.results.len()];
        let was = std::mem::replace(&mut self.above, true);
        let end = self.above_call(&keep, sp, entry, &a, &mut v, host);
        self.above = was;
        Ok(match end? {
            Some(o) => o,
            None => Outcome::Done(v.iter().zip(&ft.results).map(|(v, t)| v & vmask(*t)).collect()),
        })
    }

    pub fn is_left(&self) -> bool {
        self.left.is_some()
    }

    pub fn exported(&self, func: u32) -> bool {
        self.img.exports.iter().any(|e| e.kind == 0 && e.index == func)
    }

    /// cabi_realloc for each of `reqs` (align << 32 | size), in a program that is not
    /// in a call; the addresses.
    pub fn realloc_each(&mut self, reqs: &[u64], host: &mut dyn Host) -> Result<Outcome, String> {
        let Some(f) = self.img.component.as_ref().and_then(|c| c.realloc) else {
            return Err("a value needs memory of a program without cabi_realloc".into());
        };
        let mut at = Vec::with_capacity(reqs.len());
        self.use_gates(false);
        for req in reqs {
            self.nested = true; // (it may not call out, as in a host call)
            let a = [0, 0, req >> 32, req & 0xFFFF_FFFF];
            let o = if self.is_left() { self.call_above(f, &a, host) } else { self.call_index(f, &a, None, host) };
            self.nested = false;
            match o? {
                Outcome::Done(v) => at.push(v.first().copied().unwrap_or(0)),
                o => return Ok(o),
            }
        }
        self.use_gates(true);
        Ok(Outcome::Done(at))
    }

    /// `f` on the program's memory, while it does not run (swapped out or not).
    pub fn with_mem(&mut self, f: &mut dyn FnMut(&mut Mem)) {
        let mut m = Mem::begin(self);
        f(&mut m);
        m.end();
    }

    /// The window offset of this program's own memory buffer (D-070), if it has one.
    pub fn own_mem(&self) -> Option<u64> {
        self.own_mem.then_some(self.bases[P_MEM] as u64)
    }

    /// Point the host port's linear-memory region (128 MiB at MEM) at this program's
    /// memory (PORT_BASE, D-072); the port is the caller's while the guard lives.
    fn port_at_mem(&self) -> std::sync::MutexGuard<'_, ()> {
        let g = self.wpu.port.lock().unwrap();
        self.wpu.t.write(REG | g::PORT_BASE, self.bases[P_MEM]);
        g
    }
    /// Host-port address of this context's region of pool `i`.
    fn region(&self, i: usize) -> u32 {
        let (addr, unit, _) = POOL_REGS[i];
        addr + unit * self.bases[i]
    }
    fn wr64_block(&self, base: u32, vals: &[u64]) {
        self.wpu.t.write_block(base, as_words(vals));
    }
    fn rd64_into(&self, base: u32, out: &mut [u64]) {
        self.wpu.t.read_block(base, as_words_mut(out));
    }
    fn rd64_block(&self, base: u32, n: usize) -> Vec<u64> {
        let mut v = vec![0; n];
        self.rd64_into(base, &mut v);
        v
    }
    /// A host call's n arguments at `slots`: when every parameter is 32-bit (most
    /// WASI calls), one read each instead of two.
    fn read_args(&self, idx: Option<u32>, slots: u32, n: usize) -> Vals<16> {
        let mut a = Vals::zeros(n);
        match idx.and_then(|i| self.ptypes.get(&i)) {
            Some(pt) if pt.len() == n && pt.iter().all(|&t| vmask(t) == 0xFFFF_FFFF) => {
                let (mut st, mut heap) = ([0u32; 16], Vec::new());
                let w = words(&mut st, &mut heap, n);
                self.wpu.t.read_low(slots, w);
                for (x, w) in a.iter_mut().zip(w.iter()) {
                    *x = *w as u64;
                }
            }
            _ => self.rd64_into(slots, &mut a),
        }
        a
    }
    /// Zero `n` bytes of the memory from `addr`, and return when done. Since VERSION 11
    /// each context has a fill of its own and nothing waits for it (only the contexts
    /// of the region stay out of the core meanwhile, and the host port may come
    /// between its words); a FILL while the context's own runs is ignored, and with
    /// the core's slots it runs only in its domain's: so waited for before and after,
    /// never on another program's.
    fn fill_zero(&self, addr: u32, n: u32) {
        if n > 0 {
            self.fill_left_wait();
            self.set(r::FILL_ADDR, addr);
            self.set(r::FILL_LEN, n);
            self.set(r::CMD, CMD_FILL);
            self.fill_left_wait();
        }
    }

    /// Until the context's fill is done: at first spinning, then sleeping a little
    /// between looks (with the core's slots it runs only in its domain's).
    fn fill_left_wait(&self) {
        let t0 = Instant::now();
        while self.reg(r::FILL_LEFT) != 0 {
            if t0.elapsed() > Duration::from_micros(200) {
                std::thread::sleep(Duration::from_micros(100));
            }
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

    /// Run the program: a wasip1 command's `_start`, or a WASI 0.2 program's
    /// wasi:cli/run, whose result<_, _> is its exit status (Ok 0, Err 1).
    pub fn run_main(&mut self, fuel: Option<u64>, host: &mut dyn Host) -> Result<Outcome, String> {
        let Some(run) = self.img.component.as_ref().map(|c| c.run.clone()) else {
            return self.call_export("_start", &[], fuel, host);
        };
        Ok(match self.call_export(&run, &[], fuel, host)? {
            Outcome::Done(v) if v.first().is_some_and(|v| v & 0xFF != 0) => Outcome::Exit(1),
            o => o,
        })
    }

    pub fn call_index(&mut self, idx: u32, args: &[u64], fuel: Option<u64>,
                      host: &mut dyn Host) -> Result<Outcome, String> {
        let (entry, ft) = self.func(idx)?;
        if args.len() != ft.params.len() {
            return Err(format!("function {idx} takes {} arguments", ft.params.len()));
        }
        if let Some(e) = self.entered.take() {
            // it is in this call already: its caller made it through a gate, and then
            // one of the two stopped
            self.returns.clone_from(&ft.results);
            self.t_go = None;
            return match e {
                Entered::Stopped => self.until_done(host),
                Entered::Done(v) => Ok(Outcome::Done(self.returns.iter().take(1).map(|t| v & vmask(*t)).collect())),
                Entered::Trapped { code, pc } => Ok(Outcome::Trap { code, pc }),
            };
        }
        // the manager's call: the writes below shut it for the core. (Left open here, a park
        // in the middle of this call would take it for idle and lose where it was.)
        self.opened = false;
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
        self.go(CMD_INVOKE);
        self.generation = self.reg(r::GEN);
        self.t_go = None;
        self.returns.clone_from(&ft.results);
        self.until_done(host)
    }

    fn until_done(&mut self, host: &mut dyn Host) -> Result<Outcome, String> {
        if let Some(o) = self.run(host)? {
            return Ok(o);
        }
        let v = self.rd64_block(self.region(P_STACK), self.returns.len());
        Ok(Outcome::Done(v.iter().zip(&self.returns).map(|(v, t)| v & vmask(*t)).collect()))
    }

    /// Drive the started context until its call returns (None: DONE, its results at the
    /// call's frame base) or the program ends otherwise.
    fn run(&mut self, host: &mut dyn Host) -> Result<Option<Outcome>, String> {
        loop {
            // a HALT is sent once; `pausing` tells a pause from a cancel when the
            // context stops HALTED. A HALT that loses to a host call (or the end) is
            // dropped by the core when it stops; the pause is retried after it.
            // `yielding`: halted to give the context to a waiting program (D-072).
            // A HALT that loses to a wait without a timeout (R2) is dropped too: the
            // context stays live, WAITING. A waiting context is parked
            // (`park_waiter`) when its owner is stopped, when its program's turn is
            // over (D-087: every thread of the program gives its context back at
            // once, poked), when another thread of its program waits for a context
            // (D-087: a handoff, which it claims), or when it is idle and the context
            // is wanted (D-086: the same wait for long, nothing retired since,
            // `Still`). A thread that waits microseconds at a time (a ping-pong ring,
            // a lock handed back and forth) is running: parked alone, it would stop
            // its partners until it got a context back. A running context gives its
            // context up when its program's turn is over, or after a slice of its own
            // while another thread of its program waits for one. A poke wakes the
            // wait below at once.
            let (mut halting, mut pausing, mut yielding) = (false, false, false);
            let mut still: Option<(u64, Still)> = None;
            // a release (or its poke) seen while the context was stopped: look again
            // soon (a HALT that lost to a host call was dropped)
            let mut quick = host.releasing();
            loop {
                let wait = if pausing || yielding || quick { HALT_WAIT } else { TICK };
                quick = false;
                let stopped = self.wpu.wait_stop(self.ctx, wait);
                crate::mark::mark(crate::mark::M::WaitRet, self.ctx as u64, stopped as u64);
                if stopped {
                    break;
                }
                self.wpu.unpoke(self.ctx);
                let st = self.reg(r::STATE);
                if halting || host.cancelled() {
                    // again every tick: a HALT (or a waiter's PARK) the core dropped
                    match st {
                        S_RUNNING | S_CALLING => self.set(r::CMD, CMD_HALT),
                        S_WAITING => {
                            let (t, rb, gn) = (self.wpu.t.clone(), self.rbase, self.generation);
                            self.wpu.with_swait(self.ctx, || t.write(rb | r::CMD, CMD_PARK | gn << 16));
                        }
                        _ => {}
                    }
                    halting = true;
                    continue;
                }
                if st == S_WAITING {
                    (pausing, yielding) = (false, false);
                    let n = self.retired();
                    let idle = match &still {
                        Some((n0, s)) if *n0 == n => s.long(host),
                        _ => {
                            still = Some((n, Still::now(host)));
                            false
                        }
                    };
                    let (mut claimed, mut gives) = (false, None);
                    if host.paused() {
                        gives = Some(true);
                    } else if host.releasing() {
                        gives = Some(idle);
                    } else if idle && host.contended() {
                        gives = Some(true);
                    } else if host.claim() {
                        (claimed, gives) = (true, Some(false));
                    }
                    if let Some(idle) = gives {
                        match self.park_waiter(host, idle)? {
                            Waited::Ended(o) => return Ok(Some(o)),
                            Waited::On => {}
                            // a notify woke it first: it runs (look again soon: its
                            // turn may be over)
                            Waited::NotParked => {
                                if claimed {
                                    host.unclaim();
                                }
                                quick = true;
                            }
                        }
                    }
                    continue;
                }
                if !pausing && !yielding {
                    crate::mark::mark(crate::mark::M::Paused0, self.ctx as u64, 0);
                    let p = host.paused();
                    crate::mark::mark(crate::mark::M::Paused1, self.ctx as u64, p as u64);
                    if p {
                        self.set(r::CMD, CMD_HALT);
                        pausing = true;
                    } else if host.releasing() || self.since.elapsed() >= SLICE && host.siblings_wait() {
                        self.set(r::CMD, CMD_HALT);
                        yielding = true;
                    }
                }
            }
            if self.prof.is_some() {
                if let Some(t) = self.t_go.take() {
                    self.t_stop = Some(self.prof_add(0, t));
                    let c = self.reg(r::CYC_LO);
                    self.prof_ns(8, c.wrapping_sub(self.cyc_go) as u64 * 10); // 100 MHz
                } else {
                    self.t_stop = Some(Instant::now());
                }
            }
            let st = self.reg(r::STATE);
            // a HALT that found its host call answered but its results not yet pushed
            // leaves it in HOSTCALL with DBG HALT (VERSION 11; a host call proper has
            // DBG 0): halted, not a new call; RESUME pushes the results
            let st = if st == S_HOSTCALL && self.reg(r::DBG) & 15 == DBG_HALT { S_HALTED } else { st };
            crate::mark::mark(crate::mark::M::Stop, self.ctx as u64, st as u64);
            if crate::mark::on() {
                self.mark_ctr(crate::mark::M::StopCtr);
            }
            self.tlog(format_args!("stop"));
            match st {
                S_HALTED if halting => return Ok(Some(Outcome::Halted)),
                S_HALTED if pausing || yielding => {
                    if yielding {
                        self.park_out(host, false)?;
                    }
                    // a stopped owner: wait, giving the context to others meanwhile;
                    // gone first (a dead owner is no longer stopped either)
                    while pausing && !host.cancelled() && host.paused() {
                        if !self.is_parked() && (host.contended() || host.releasing()) {
                            self.park_out(host, true)?;
                        }
                        std::thread::sleep(Duration::from_millis(100));
                    }
                    if host.cancelled() {
                        return Ok(Some(Outcome::Halted));
                    }
                    if self.is_parked() && !self.park_in(host)? {
                        return Ok(Some(Outcome::Halted));
                    }
                    self.go(CMD_RESUME | self.generation << 16);
                }
                // halted by someone else (not by this manager since VERSION 10: memory.grow
                // and parking halt no other thread): on
                S_HALTED if !self.group().ended() && !host.cancelled() => {
                    self.go(CMD_RESUME | self.generation << 16);
                }
                // a wait with a timeout (R2): the manager keeps its deadline
                S_WAITING => {
                    let sp = self.reg(r::SP);
                    let mut ns = [0u64];
                    self.rd64_into(self.region(P_STACK) + 8 * (sp + 1), &mut ns);
                    let ns = ns[0] as i64;
                    let deadline = Instant::now() + Duration::from_nanos(ns.clamp(0, MAX_WAIT_NS) as u64);
                    let g = self.group().clone();
                    g.keep_timed(self.slot, self.reg(r::WAIT_PA), deadline);
                    if let Some(o) = self.kept_wait(host, &g)? {
                        return Ok(Some(o));
                    }
                }
                S_HOSTCALL => match self.hostcall(host)? {
                    None => {
                        // the program's turn ended during the call, or this thread has had the
                        // context for SLICE and a sibling waits: out of it now, as RUNNING
                        // would be (a program that calls the host over and over is seldom
                        // RUNNING when its turn ends). Here for every kind of call: a notify
                        // the host finishes and memory.grow too. The owner's end
                        // likewise, once a TICK
                        if self.looked.elapsed() >= TICK {
                            self.looked = Instant::now();
                            if host.cancelled() {
                                return Ok(Some(Outcome::Halted));
                            }
                        }
                        if host.releasing() || self.since.elapsed() >= SLICE && host.siblings_wait() {
                            self.park_out(host, false)?;
                            if !self.park_in(host)? {
                                return Ok(Some(Outcome::Halted));
                            }
                        }
                        if self.prof.is_some() {
                            self.cyc_go = self.reg(r::CYC_LO);
                        }
                        self.go(CMD_RESUME | self.generation << 16);
                        if self.prof.is_some() {
                            self.t_go = Some(match self.t_res.take() {
                                Some(t) => self.prof_add(6, t),
                                None => Instant::now(),
                            });
                        }
                    }
                    Some(o) => return Ok(Some(o)),
                },
                S_DONE => return Ok(None),
                S_TRAPPED => {
                    let (code, pc) = (self.reg(r::TRAP), self.reg(r::TRAP_PC));
                    if std::env::var_os("WPU_TRAP_STACK").is_some() {
                        eprintln!("{}", self.stack_report(pc));
                    }
                    return Ok(Some(Outcome::Trap { code, pc }));
                }
                S_HALTED => return Ok(Some(Outcome::Halted)),
                S_PREEMPTED => return Ok(Some(Outcome::Preempted)),
                _ => return Err(format!("context {}: unexpected state {st}", self.ctx)),
            }
        }
    }

    /// The program's cabi_realloc(0, 0, align, size) for each of `reqs` (align << 32 |
    /// size), run in its context while that is stopped in a host call (D-095): a frame
    /// above the call's (`sp`: its operand stack pointer) and its arguments; then the
    /// host call as it was, ready for its results. The addresses, or how the program
    /// ended meanwhile. Nothing here allocates (`Vals`).
    fn allocate_in_guest(&mut self, reqs: &[u64], sp: u32, host: &mut dyn Host)
                         -> Result<Result<Results, Outcome>, String> {
        let Some(entry) = self.realloc else {
            return Err(format!("context {}: a result needs memory, and the program has no cabi_realloc", self.ctx));
        };
        let keep = KEEP.map(|o| self.reg(o));
        let mut at = Results::zeros(reqs.len());
        self.use_gates(false);
        for (at, req) in at.iter_mut().zip(reqs) {
            let mut v = [0u64];
            self.nested = true;
            let end = self.above_call(&keep, sp, entry, &[0, 0, req >> 32, req & 0xFFFF_FFFF], &mut v, host);
            self.nested = false;
            if let Some(o) = end? {
                return Ok(Err(o));
            }
            *at = v[0] & 0xFFFF_FFFF;
        }
        self.use_gates(true);
        Ok(Ok(at))
    }

    /// Run the function at `entry` in the context, which is stopped in a host call
    /// (operand stack pointer `sp`; `keep`: its KEEP registers), in a frame above the
    /// call's own; its results into `out`. The host call is as it was then, or the
    /// program ended (Some).
    fn above_call(&mut self, keep: &[u32; 9], sp: u32, entry: u32, args: &[u64], out: &mut [u64],
                  host: &mut dyn Host) -> Result<Option<Outcome>, String> {
        let base = sp + keep[7].max(keep[8]);
        if base + args.len().max(out.len()) as u32 > self.sizes[P_STACK] {
            // (the port does not check the region's end: the core does, from INVOKE on)
            return Ok(Some(self.end_in_trap(trap::STACK_OVERFLOW)));
        }
        self.wr64_block(self.region(P_STACK) + 8 * base, args);
        self.set(r::SP, base + args.len() as u32);
        self.set(r::ENTRY, entry);
        self.go(CMD_INVOKE);
        self.generation = self.reg(r::GEN);
        self.t_go = None;
        if let Some(o) = self.run(host)? {
            return Ok(Some(o));
        }
        // the results are at the frame's base (in another context, maybe)
        self.rd64_into(self.region(P_STACK) + 8 * base, out);
        for (&o, &v) in KEEP.iter().zip(keep) {
            self.set(o, v);
        }
        self.set(r::STATE, S_HOSTCALL);
        self.t_go = None;
        Ok(None)
    }

    /// End the stopped context with trap `code`, at its PC.
    fn end_in_trap(&mut self, code: u32) -> Outcome {
        self.set(r::TRAP, code);
        self.set(r::STATE, S_TRAPPED);
        Outcome::Trap { code, pc: self.reg(r::PC) }
    }

    /// The call stack at a trap (WPU_TRAP_STACK, for debugging): its depth, and the Wasm
    /// functions it goes through, innermost (the one at `pc`) first.
    fn stack_report(&self, pc: u32) -> String {
        let csp = self.reg(r::CSP) as usize;
        let es = self.rd64_block(self.region(P_CSTACK), csp.min(self.sizes[P_CSTACK] as usize));
        let mut f: Vec<(u32, u32)> = self.img.funcs.iter().map(|f| (f.entry_pc, f.wasm_index)).collect();
        f.sort_unstable();
        let of = |pc: u32| match f.partition_point(|e| e.0 <= pc) {
            _ if pc == u32::MAX => "host".to_string(),
            0 => format!("?{pc:#x}"),
            i => f[i - 1].1.to_string(),
        };
        let mut chain = vec![of(pc)];
        chain.extend(es.iter().rev().map(|&e| of(e as u32)));
        format!("[trap ctx {} slot {}] call stack {csp} deep (limit {}), operand stack {} of {} slots, functions \
                 innermost first: {}", self.ctx, self.slot, self.sizes[P_CSTACK], self.reg(r::SP),
                self.sizes[P_STACK], chain.join(" "))
    }

    /// Start the context: `cmd` is INVOKE, RESUME or WAKE. Under `world` read, so no
    /// thread's memory.grow runs meanwhile, and with the program's memory size.
    /// The context's and the core's counters, as a mark (WPU_MARKS)
    fn mark_ctr(&self, m: crate::mark::M) {
        let (cyc, ret) = (self.reg(r::CYC_LO) as u64, self.reg(r::RET_LO) as u64);
        let (fills, sw) = (self.wpu.g(g::IC_FILLS) as u64, self.wpu.g(g::SWITCHES) as u64);
        crate::mark::mark(m, cyc | ret << 32, fills | sw << 32);
    }

    fn go(&mut self, cmd: u32) {
        let g = self.group().clone();
        let _w = g.world.read().unwrap();
        self.sync_mem(&g);
        self.tlog(format_args!("go {cmd:#x}"));
        crate::mark::mark(crate::mark::M::Go, self.ctx as u64, cmd as u64);
        if crate::mark::on() {
            self.mark_ctr(crate::mark::M::GoCtr);
        }
        self.set(r::CMD, cmd);
    }

    /// MEM up to the program's (another thread grew it while this one was out of its
    /// context, or since it read it); under `world` read.
    fn sync_mem(&mut self, g: &Group) {
        let m = g.mem();
        if m != self.mem_seen {
            self.set(r::MEM, m);
            self.mem_seen = m;
        }
    }

    /// A wait without a timeout that lasts while the context is wanted, or while its
    /// owner is stopped (R2, D-080): parked by PARK, its address in the notify filter
    /// first (or SWAIT: `Group::park_wait`), kept by the group, then the context given
    /// away (`idle`: `Host::give_back`). The core decides PARK against a notify in the
    /// same cycle.
    fn park_waiter(&mut self, host: &mut dyn Host, idle: bool) -> Result<Waited, String> {
        let g = self.group().clone();
        let (t, rbase, gn) = (self.wpu.t.clone(), self.rbase, self.generation);
        let parked = g.park_wait(
            self.slot,
            &mut || (t.read(rbase | r::STATE) == S_WAITING).then(|| t.read(rbase | r::WAIT_PA)),
            &mut || {
                t.write(rbase | r::CMD, CMD_PARK | gn << 16);
                (t.read(rbase | r::STATE) == S_HALTED).then(|| t.read(rbase | r::WAIT_PA))
            });
        self.tlog(format_args!("park {parked}"));
        if !parked {
            return Ok(Waited::NotParked);
        }
        self.park_out(host, idle)?;
        Ok(match self.kept_wait(host, &g)? {
            Some(o) => Waited::Ended(o),
            None => Waited::On,
        })
    }

    /// Wait for a kept wait's end (R2): a notify through the host (0) or the deadline
    /// (2). A wait still in its context (one with a timeout) is parked meanwhile if
    /// the context is wanted. Then it goes on: the result at stack[SP-1], WAKE (or,
    /// frozen, RESUME; parked, after a context again). Some: the program ends.
    fn kept_wait(&mut self, host: &mut dyn Host, g: &Arc<Group>) -> Result<Option<Outcome>, String> {
        let slot = self.slot;
        let mut err = None;
        // a wait parked for long is idle (D-087: its program's next turn asks for no
        // context for it)
        let (still, mut idle) = (Still::now(host), false);
        let r = g.await_wake(slot, &mut || {
            if host.cancelled() {
                return false;
            }
            if !self.is_parked() && (host.releasing() || host.contended()) {
                let (t, rbase, gn) = (self.wpu.t.clone(), self.rbase, self.generation);
                let parked = g.park_timed(slot, &mut || {
                    t.write(rbase | r::CMD, CMD_PARK | gn << 16);
                    t.read(rbase | r::STATE) == S_HALTED
                });
                if parked && let Err(e) = self.park_out(host, true) {
                    err = Some(e);
                    return false;
                }
            }
            if self.is_parked() && !idle && still.long(host) {
                host.went_idle();
                idle = true;
            }
            true
        });
        if let Some(e) = err {
            return Err(e);
        }
        let Some(res) = r else { return Ok(Some(Outcome::Halted)) };
        if self.is_parked() {
            g.woken(slot, &mut || {});
            if !self.park_in(host)? {
                return Ok(Some(Outcome::Halted));
            }
            if res != 0 {
                let sp = self.reg(r::SP);
                self.wr64_block(self.region(P_STACK) + 8 * (sp - 1), &[res as u64]);
            }
            self.go(CMD_RESUME | self.generation << 16);
            return Ok(None);
        }
        // still WAITING in its context: WAKE under the group's lock (a notify must not
        // find it waiting with its wait no longer kept) and `world` read
        let _w = g.world.read().unwrap();
        self.sync_mem(g);
        let (t, rbase, stack, gn) = (self.wpu.t.clone(), self.rbase, self.region(P_STACK), self.generation);
        g.woken(slot, &mut || {
            if res != 0 {
                let sp = t.read(rbase | r::SP);
                t.write(stack + 8 * (sp - 1), res);
                t.write(stack + 8 * (sp - 1) + 4, 0);
            }
            t.write(rbase | r::CMD, CMD_WAKE | gn << 16);
            t.read(rbase | r::STATE); // the WAKE has reached the core
        });
        self.tlog(format_args!("woken {res}"));
        Ok(None)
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
        crate::mark::mark(crate::mark::M::Hc0, self.ctx as u64, 0);
        let t0 = Instant::now();
        self.host_calls += 1;
        let hc = self.reg(r::HC); // SP, counts, index and kind in one read (R2)
        let sp = if hc >> 16 != 0xFFFF { hc >> 16 } else { self.reg(r::SP) };
        let slots = self.region(P_STACK) + 8 * sp;
        if hc & 3 == HC_GROW {
            // memory.grow: the manager's policy is the program's page limit. With
            // threads (R2) one GROW gives every thread the new size (VERSION 10), under
            // `world` written: no thread starts with the old size meanwhile
            let delta = self.wpu.t.read(slots);
            let g = self.group().clone();
            let _w = g.world.write().unwrap();
            let mem = g.mem();
            let pages = mem / PAGE as u32;
            let res = if pages as u64 + delta as u64 <= self.mem_max_pages as u64 {
                let new = mem + delta * PAGE as u32;
                if delta > 0 {
                    self.set(r::MEM, new);
                    self.mem_seen = new;
                    // (the zero fill ends before anyone sees the new pages: a host
                    // call of another thread may write them next)
                    self.fill_zero(mem, new - mem);
                    g.grow(self.slot, self.ctx, self.bases[P_MEM], new);
                }
                pages
            } else {
                u32::MAX
            };
            self.wr64_block(slots, &[res as u64]);
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return Ok(None);
        }
        if hc & 3 == HC_NOTIFY {
            // the rest of a notify (R2): the core woke WAIT_INFO[12:8] waiters and
            // left the count's rest to the host (waits it keeps: timed, or parked);
            // the result is the total
            let count = self.wpu.t.read(slots + 8);
            let woken = self.reg(r::WAIT_INFO) >> 8 & 31;
            let n = if count > woken { self.group().notify(self.reg(r::WAIT_PA), count - woken) } else { 0 };
            self.wr64_block(slots, &[(woken + n) as u64]);
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return Ok(None);
        }
        if hc & 3 == HC_LENT {
            // what is left of a copy from a list its caller lends (D-110): the caller does
            // not wait in the core
            let mut a = [0u64; 3];
            self.rd64_into(slots, &mut a);
            let [d, off, n] = a.map(|v| v as u32);
            let done = match host.lent(hc >> 2 & 63, off, n) {
                Some(v) => {
                    let mut m = Mem::begin(self);
                    let r = GuestMem::write(&mut m, d, &v);
                    m.end();
                    r.is_ok()
                }
                None => false,
            };
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return Ok((!done).then(|| self.end_in_trap(trap::OOB_MEMORY)));
        }
        let mut idx = hc >> 2 & 63;
        let nres = (hc >> 8 & 15) as usize;
        let nargs = match hc >> 12 & 15 {
            15 => self.reg(r::HC_NARGS) as usize,
            n => n as usize,
        };
        if hc & 3 != HC_IMPORT || self.granted >> idx & 1 == 0 {
            return Err(format!("context {}: host call {idx} (kind {}), which the manager did not grant",
                               self.ctx, hc & 3));
        }
        if self.nested && idx != regs::image::BULK_IMPORT {
            // cabi_realloc may not leave its component (the canonical ABI)
            return Ok(Some(self.end_in_trap(trap::UNREACHABLE)));
        }
        let bulk = idx == regs::image::BULK_IMPORT;
        // (the manager's own indexes are not their imports')
        let mut args = self.read_args((idx < regs::image::MORE_IMPORT).then_some(idx), slots, nargs);
        if idx == regs::image::MORE_IMPORT {
            // import n, the last argument (an i32: its slot's low half)
            idx = args.pop() as u32;
            if !self.more.contains(&idx) {
                return Ok(Some(self.end_in_trap(trap::IMPORT_DENIED)));
            }
        }
        if let Some(t) = self.t_stop.take() {
            self.prof_add(1, t);
        }
        if Some(idx) == self.spawn_idx {
            // wasi.thread-spawn (R2): the host starts the thread; its id, or -1
            let tid = host.spawn(self.seed(), args.first().copied().unwrap_or(0) as u32);
            self.wr64_block(slots, &[tid as u32 as u64]);
            self.host_ns += t0.elapsed().as_nanos() as u64;
            return Ok(None);
        }
        if bulk {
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
                Err(code) => Ok(Some(self.end_in_trap(code))),
            };
        }
        // the results' masks (at most 15 results, HC[11:8]), on the stack (`Vals`)
        let mut masks = [0u64; 16];
        let nrt = self.rtypes.get(&idx).map_or(0, |t| {
            for (m, t) in masks.iter_mut().zip(t) {
                *m = vmask(*t);
            }
            t.len()
        });
        // more than once round if the results need memory of the program's (`Guest`)
        let mut at: Option<Results> = None;
        let (r, t_done) = loop {
            let (r, t_done) = {
                let mut m = Mem::begin(self);
                let r = match &at {
                    None => host.call(idx, &args, &mut m),
                    Some(at) => host.resume(at, &mut m),
                };
                let t = Instant::now();
                m.end();
                (r, t)
            };
            crate::mark::mark(crate::mark::M::Hc1, self.ctx as u64, idx as u64);
            if let HostResult::Leave = r {
                if self.nested || self.above {
                    return Err(format!("context {}: host call {idx} waits in a call that may not", self.ctx));
                }
                if nres != nrt {
                    return Err(format!("host function {idx} has {nrt} results, expected {nres}"));
                }
                self.left = Some(LeftIn { sp, nres, masks });
                self.host_ns += t0.elapsed().as_nanos() as u64;
                return Ok(Some(Outcome::Left));
            }
            // parked while the call blocked (D-072): back into a context for the results
            // (`run` sees whether the context is to be given back after the call)
            if self.is_parked() && !self.park_in(host)? {
                return Ok(Some(Outcome::Halted));
            }
            let HostResult::Guest(reqs) = r else { break (r, t_done) };
            match self.allocate_in_guest(&reqs, sp, host)? {
                Ok(a) => at = Some(a),
                Err(o) => return Ok(Some(o)),
            }
        };
        let slots = self.region(P_STACK) + 8 * sp;
        self.host_ns += t0.elapsed().as_nanos() as u64;
        if trace() {
            let name = self.img.imports.iter().find(|i| i.wasm_index == idx).map(|i| i.name.as_str()).unwrap_or("?");
            let res = match &r {
                HostResult::Ok(v) => format!("{v:?}"),
                HostResult::Exit(c) => format!("exit {c}"),
                HostResult::Trap(c) => format!("trap {c}"),
                HostResult::Fail(e) => format!("fail {e}"),
                HostResult::Guest(_) | HostResult::Leave => unreachable!("served above"),
            };
            eprintln!("[trace ctx {}] {name}{args:?} -> {res}", self.ctx);
        }
        match r {
            HostResult::Ok(v) => {
                if v.len() != nres || nres != nrt {
                    return Err(format!("host function {idx} returned {} values, expected {nres}", v.len()));
                }
                let mut w = [0u64; 16];
                for (i, x) in v.iter().enumerate() {
                    w[i] = x & masks[i];
                }
                self.wr64_block(slots, &w[..nres]);
                if swap_check() {
                    let got = self.rd64_block(slots, nres);
                    if got != w[..nres] {
                        eprintln!("[swap] ctx {} results at slot {sp}: {got:x?} != {:x?}", self.ctx, &w[..nres]);
                    }
                }
                if self.prof.is_some() {
                    self.t_res = Some(self.prof_add(5, t_done));
                }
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
            HostResult::Trap(code) => Ok(Some(self.end_in_trap(code))),
            HostResult::Guest(_) | HostResult::Leave => unreachable!("served above"),
        }
    }
}

impl Drop for Program {
    fn drop(&mut self) {
        self.release();
    }
}

/// Stop context `ctx` and make it READY, whatever it does: HALT while it runs; a
/// waiter PARKed (only a notify, WAKE or PARK ends a wait, VERSION 10; the caller sets
/// the context's SWAIT bit, so that the core takes the PARK), then READY written (a
/// notify that wakes it first makes it RUNNING: again). False if it does not stop
/// within 1 s.
pub fn stop_ctx(t: &dyn Transport, ctx: u32) -> bool {
    let a = REG | CTX_REGS | ctx << 8;
    let end = Instant::now() + Duration::from_secs(1);
    loop {
        match t.read(a | r::STATE) {
            S_READY => return true,
            S_RUNNING | S_CALLING => t.write(a | r::CMD, CMD_HALT),
            S_WAITING => {
                let gn = t.read(a | r::GEN);
                t.write(a | r::CMD, CMD_PARK | gn << 16);
            }
            _ => t.write(a | r::STATE, S_READY),
        }
        if Instant::now() > end {
            return false;
        }
    }
}

/// The import that starts a thread (`wasi.thread-spawn`, wasi-threads): its index.
pub fn spawn_import(img: &Image) -> Option<u32> {
    img.imports.iter().find(|i| i.module == crate::threads::SPAWN_MODULE && i.name == crate::threads::SPAWN)
        .map(|i| i.wasm_index)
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
    /// isolation (D-089): parked while another program has the core, so the access
    /// leaves the WPU alone (DDR only, the caches emptied before its next turn)
    aside: bool,
    /// the core's slots (VERSION 11): the program's domain
    hw: Option<u8>,
}

/// How long to wait for the write buffer, in WPU cycles (2 ms at 100 MHz). Counted
/// in cycles, not wall time, so it means the same on the board and in simulation.
const DRAIN_CYCLES: u32 = 200_000;

impl<'a> Mem<'a> {
    /// The program may have moved to another core while it is out of its context: act
    /// on that one from now on. (A move empties the caches it moves to once the program's
    /// contexts are all back, so what was written before it is seen there.)
    fn follow(&mut self) {
        if !self.p.is_parked() {
            return;
        }
        if let Err(e) = self.p.follow() {
            eprintln!("wpu-mgrd: {e}"); // (it fails again, and ends the program, as it goes back in)
        }
        self.hw = self.p.group.as_ref().and_then(|g| g.iso.get()).and_then(|t| t.1.dom());
    }

    fn begin(p: &'a mut Program) -> Mem<'a> {
        let size = match &p.parked {
            Some(pk) => pk.regs.iter().find(|x| x.0 == r::MEM).map_or(0, |x| x.1),
            None => p.reg(r::MEM),
        };
        let hw = p.group.as_ref().and_then(|g| g.iso.get()).and_then(|t| t.1.dom());
        Mem { p, size, direct: None, dirty: false, aside: false, hw }
    }

    /// Park the program while its host call blocks (D-072); the call goes on (memory
    /// stays where it is) and the program gets a context back before its results.
    pub fn park(&mut self) -> Result<u32, String> {
        if !self.p.is_parked() {
            self.p.wpu.set_waker(self.p.ctx, 0);
        }
        self.p.park()
    }
    pub fn is_parked(&self) -> bool {
        self.p.is_parked()
    }
    /// The thread waits in its host call on the futex at `word` (None: it no longer
    /// does): a poke of its context wakes it there too (`Wpu::poke`), so it sees at
    /// once that its program's turn is over.
    pub fn waker(&mut self, word: Option<usize>) {
        if !self.p.is_parked() {
            self.p.wpu.set_waker(self.p.ctx, word.unwrap_or(0));
        }
    }
    /// Profiling (WPU_PROFILE): stage `i` took since `t0`, or `ns`.
    pub fn prof_add(&mut self, i: usize, t0: Instant) -> Instant {
        self.p.prof_add(i, t0)
    }
    pub fn prof_ns(&mut self, i: usize, ns: u64) {
        self.p.prof_ns(i, ns)
    }
    pub fn profiling(&self) -> bool {
        self.p.prof.is_some()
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
        if port_only() {
            // tests: every access through the host port
            self.direct = Some(false);
            return false;
        }
        // the core's slots: in another domain's run window none of the program's
        // lines is in the caches and none of its writes in the buffer (the switch
        // before that slot drained and emptied them), so DDR is current: in place at
        // once. In a pad the switch may not be done (its own slot's: its last writes
        // still buffered): wait for the next window (the pad is at most ~80 us). In
        // its own window, after its writes drain (only its contexts run), or until
        // the window ends
        self.follow();
        // (a program on two cores: so on each)
        if let Some(d) = self.hw {
            for w in &self.p.group().place().cores {
                let t = &w.t;
                loop {
                    let s = t.read(REG | g::SLOTS);
                    if s & 3 != 3 {
                        continue; // a switch
                    }
                    if (s >> 4 & 15) as u8 != d {
                        self.aside |= Arc::ptr_eq(w, &self.p.wpu);
                        break;
                    }
                    if t.read(REG | g::MCACHE) & 1 == 1 {
                        break;
                    }
                }
            }
            self.direct = Some(true);
            return true;
        }
        // isolation: another program's turn. None of this program's lines is in the
        // caches (they were emptied when that turn began) and none of its writes is
        // in the buffer, so DDR is current; neither the drain (as long as that
        // program's writes take) nor the port (which fills lines) is used
        if self.p.is_parked() && self.p.group().iso.get().is_some_and(|t| t.1.elsewhere()) {
            self.aside = true;
            self.direct = Some(true);
            return true;
        }
        let t = &self.p.wpu.t;
        // (no fill of the program's runs meanwhile: `fill_zero` returns when its fill
        // is done, and a grow's pages are seen only after)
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
        self.read_into(addr, &mut buf)?;
        Ok(buf)
    }

    /// Bytes of the program's memory into `out`; a few without allocating (`Vals`).
    pub fn read_into(&mut self, addr: u32, out: &mut [u8]) -> Result<(), Fault> {
        let n = out.len();
        self.check(addr, n)?;
        if n == 0 {
            return Ok(());
        }
        if self.direct() {
            self.p.wpu.t.ddr_read(self.p.bases[P_MEM] as u64 + addr as u64, out);
        } else {
            let (lo, hi) = (addr & !3, (addr as u64 + n as u64 + 3) as u32 & !3);
            let (mut st, mut heap) = ([0u32; 66], Vec::new());
            let w = words(&mut st, &mut heap, ((hi - lo) / 4) as usize);
            let _port = self.p.port_at_mem();
            self.p.wpu.t.read_block(MEM + lo, w);
            let s = (addr - lo) as usize;
            for (i, o) in out.iter_mut().enumerate() {
                *o = w[(s + i) / 4].to_le_bytes()[(s + i) % 4];
            }
        }
        Ok(())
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
            // byte enables at the edges (D-079): the rest of a partial word is not
            // read and written back, since another thread may store it meanwhile
            let _port = self.p.port_at_mem();
            self.p.wpu.t.write_bytes(MEM + addr, data);
        }
        Ok(())
    }

    /// Someone wrote [addr, addr+n) of DDR directly (the worker, in its mapping): write
    /// the same bytes again through the port, which updates the WPU's cache, so no
    /// invalidation is needed. A few words; the caller falls back to `mark_dirty`.
    pub fn rewrite(&mut self, addr: u32, n: u32) -> Result<(), Fault> {
        self.check(addr, n as usize)?;
        if n == 0 {
            return Ok(());
        }
        if self.aside || self.hw.is_some() && self.p.is_parked() {
            self.dirty = true;
            return Ok(());
        }
        // exactly those bytes from DDR (the worker's stores completed before it
        // answered), with byte enables at the edges: the rest of a word may be another
        // thread's store, which a whole-word write would undo (D-079)
        let (mut st, mut heap) = ([0u8; crate::mbox::WRITES_BYTES as usize], Vec::new());
        let buf = if n as usize <= st.len() {
            &mut st[..n as usize]
        } else {
            heap.resize(n as usize, 0);
            &mut heap[..]
        };
        self.p.wpu.t.ddr_read(self.p.bases[P_MEM] as u64 + addr as u64, buf);
        let _port = self.p.port_at_mem();
        let t = &self.p.wpu.t;
        if let Some(d) = self.hw {
            // the core's slots (VERSION 12, PORT_DOM): the bytes land only in the
            // program's own run window, never bringing its lines into another domain's
            // slot; if any was dropped, the cache is emptied in its slot instead
            t.write(REG | g::PORT_DOM, d as u32);
            t.write_bytes(MEM + addr, buf);
            if t.read(REG | g::PORT_DOM) & 0x100 != 0 {
                self.dirty = true;
            }
            t.write(REG | g::PORT_DOM, 0);
            return Ok(());
        }
        t.write_bytes(MEM + addr, buf);
        Ok(())
    }

    /// Make direct writes visible to the core: complete them, then invalidate the
    /// cache (it blocks new requests until it has started, so RESUME is safe).
    fn end(mut self) {
        if self.dirty {
            self.p.wpu.t.barrier();
            self.follow();
        }
        if let (Some(d), true) = (self.hw, self.dirty) {
            // the core's slots: the cache is emptied now only if this is the
            // program's slot (the hardware decides, at the write); otherwise it holds
            // none of its lines, and the switch to its next slot empties it anyway.
            // On two cores: both, and the other one's has begun before this thread can tell the
            // threads there (the read back: it is another port)
            self.p.wpu.t.barrier();
            for w in &self.p.group().place().cores {
                w.t.write(REG | g::MCACHE, 1 | 2 | (d as u32) << 4);
                if !Arc::ptr_eq(w, &self.p.wpu) {
                    w.t.read(REG | g::MCACHE);
                }
            }
            return;
        }
        if self.dirty && self.aside && self.p.group().iso.get().is_some_and(|t| t.1.defer_flush()) {
            return;
        }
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

#[cfg(test)]
mod pool_tests {
    use super::Pool;

    /// A program without globals (a region of none) shares its base with another
    /// program's region; freeing it must leave that region allocated.
    #[test]
    fn empty_region_free_keeps_others() {
        let mut p = Pool { size: 16, align: 1, used: vec![] };
        let a = p.alloc(4).unwrap();
        let none = p.alloc(0).unwrap();
        assert_eq!(a, none);
        p.free(none, 0);
        assert_eq!(p.alloc(4), Some(4), "the first region is still in use");
        p.free(a, 4);
        assert_eq!(p.alloc(4), Some(0));
    }
}


#[cfg(test)]
mod tests {
    use super::*;

    struct Turns(Option<u64>);
    impl Host for Turns {
        fn call(&mut self, _idx: u32, _args: &[u64], _mem: &mut Mem) -> HostResult {
            unreachable!()
        }
        fn turns_ended(&mut self) -> Option<u64> {
            self.0
        }
    }

    /// Values taken off one by one, from the heap and in place.
    #[test]
    fn values_popped() {
        for n in 0..5u64 {
            let mut v: Vals<2> = Vals::from_slice(&(0..n).collect::<Vec<_>>());
            for i in (0..n).rev() {
                assert_eq!(v.pop(), i);
                assert_eq!(*v, (0..i).collect::<Vec<_>>());
            }
            assert_eq!(v.pop(), 0);
        }
    }

    /// A wait is idle after a whole turn of its program's, however long that takes;
    /// after a tick where turns do not count.
    #[test]
    fn still_counts_own_turns() {
        let mut h = Turns(Some(7));
        let mut s = Still::now(&mut h);
        s.at -= 10 * TICK;
        assert!(!s.long(&mut h), "other programs' turns do not count");
        h.0 = Some(8);
        assert!(!s.long(&mut h), "the turn it began in is not a whole one");
        h.0 = Some(9);
        assert!(s.long(&mut h));
        let mut s = Still::now(&mut Turns(None));
        assert!(!s.long(&mut Turns(None)));
        s.at -= TICK;
        assert!(s.long(&mut Turns(None)));
    }
}
