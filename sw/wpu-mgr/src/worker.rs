//! A tenant's worker (D-066): WASI for one program, in its own process, sandboxed by
//! the kernel. The broker starts it as `wpu-mgr worker` with the mailbox on fd 3 and
//! the setup on stdin; stdout and stderr are the program's.
//!
//! Sandbox (on the board; `--sim` runs it without): the worker maps its tenant's slice
//! of the DDR buffer through /dev/mem and closes it, then enters new mount, network,
//! IPC and UTS namespaces. There it builds its own root: a small tmpfs holding only
//! the tenant's preopened directories, bind-mounted (read-only ones read-only, all
//! nosuid, nodev, noexec), then the tmpfs itself goes read-only. It chroots there,
//! drops to the tenant's own uid and gid with no supplementary groups, opens its
//! preopened directories as that user, sets no_new_privs and installs a seccomp
//! allowlist. From then on it can reach its slice, the mailbox, its stdout/stderr and
//! what is under its preopened directories, and nothing else.

use std::io::Read;

use crate::guest::{self, Fault, GuestMem};
use crate::mbox::{self, Shared};
use crate::wasi::Wasi;
use crate::wasi2::{Lower, Served};

pub const EMPTY_ROOT: &str = "/run/wpu-mgr/empty";

/// What the broker tells a worker at start.
#[derive(Debug, Clone, Default)]
pub struct Setup {
    pub args: Vec<String>,
    pub env: Vec<(String, String)>,
    pub stdin: Vec<u8>,
    /// the demo's fixed clock and random bytes
    pub fixed: bool,
    /// (host-call index, WASI function)
    pub imports: Vec<(u32, String)>,
    /// physical address and size of the tenant's memory; size 0: no mapping, every
    /// access goes through the broker
    pub slice: (u64, u64),
    pub uid: u32,
    pub gid: u32,
    pub sandbox: bool,
    /// preopened directories: (guest name, host path, read-only)
    pub preopens: Vec<(String, String, bool)>,
}

// ------------------------------------------------------------------ setup encoding
fn put_bytes(o: &mut Vec<u8>, b: &[u8]) {
    o.extend_from_slice(&(b.len() as u32).to_le_bytes());
    o.extend_from_slice(b);
}

impl Setup {
    pub fn encode(&self) -> Vec<u8> {
        let mut o = Vec::new();
        o.extend_from_slice(&(self.args.len() as u32).to_le_bytes());
        for a in &self.args {
            put_bytes(&mut o, a.as_bytes());
        }
        o.extend_from_slice(&(self.env.len() as u32).to_le_bytes());
        for (k, v) in &self.env {
            put_bytes(&mut o, k.as_bytes());
            put_bytes(&mut o, v.as_bytes());
        }
        put_bytes(&mut o, &self.stdin);
        o.push(self.fixed as u8);
        o.extend_from_slice(&(self.imports.len() as u32).to_le_bytes());
        for (i, n) in &self.imports {
            o.extend_from_slice(&i.to_le_bytes());
            put_bytes(&mut o, n.as_bytes());
        }
        o.extend_from_slice(&self.slice.0.to_le_bytes());
        o.extend_from_slice(&self.slice.1.to_le_bytes());
        o.extend_from_slice(&self.uid.to_le_bytes());
        o.extend_from_slice(&self.gid.to_le_bytes());
        o.push(self.sandbox as u8);
        o.extend_from_slice(&(self.preopens.len() as u32).to_le_bytes());
        for (g, h, ro) in &self.preopens {
            put_bytes(&mut o, g.as_bytes());
            put_bytes(&mut o, h.as_bytes());
            o.push(*ro as u8);
        }
        o
    }

    pub fn decode(b: &[u8]) -> Result<Setup, String> {
        let mut c = Cur { b, p: 0 };
        let mut s = Setup::default();
        for _ in 0..c.u32()? {
            s.args.push(c.str()?);
        }
        for _ in 0..c.u32()? {
            let k = c.str()?;
            s.env.push((k, c.str()?));
        }
        s.stdin = c.bytes()?;
        s.fixed = c.take(1)?[0] != 0;
        for _ in 0..c.u32()? {
            let i = c.u32()?;
            s.imports.push((i, c.str()?));
        }
        s.slice = (c.u64()?, c.u64()?);
        s.uid = c.u32()?;
        s.gid = c.u32()?;
        s.sandbox = c.take(1)?[0] != 0;
        for _ in 0..c.u32()? {
            let (g, h) = (c.str()?, c.str()?);
            s.preopens.push((g, h, c.take(1)?[0] != 0));
        }
        Ok(s)
    }
}

struct Cur<'a> {
    b: &'a [u8],
    p: usize,
}

impl<'a> Cur<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], String> {
        let v = self.b.get(self.p..self.p + n).ok_or("bad worker setup")?;
        self.p += n;
        Ok(v)
    }
    fn u32(&mut self) -> Result<u32, String> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn u64(&mut self) -> Result<u64, String> {
        Ok(u64::from_le_bytes(self.take(8)?.try_into().unwrap()))
    }
    fn bytes(&mut self) -> Result<Vec<u8>, String> {
        let n = self.u32()? as usize;
        Ok(self.take(n)?.to_vec())
    }
    fn str(&mut self) -> Result<String, String> {
        String::from_utf8(self.bytes()?).map_err(|_| "bad worker setup".to_string())
    }
}

// ------------------------------------------------------------------ memory
/// The tenant's memory through the worker's own mapping of its slice, cached or not
/// (`dev_read`, `dev_write`).
pub struct SliceMem {
    base: *mut u8,
    size: u32,
    /// too much written to list: the broker invalidates the WPU's cache
    dirty: bool,
    /// what was written, while it is little (mbox::MAX_WRITES, WRITES_BYTES)
    wr: Vec<[u32; 2]>,
    wr_bytes: u32,
}

impl SliceMem {
    pub fn new(base: *mut u8, size: u32) -> SliceMem {
        SliceMem { base, size, dirty: false, wr: Vec::new(), wr_bytes: 0 }
    }

    /// What was written, into the mailbox for its next message (in a composition:
    /// program `prog`'s memory); after an earlier report, the whole memory of both.
    pub fn report(self, mb: &Shared, prog: u32) {
        let m = mb.m();
        if !self.dirty && self.wr.is_empty() {
            return;
        }
        let told = m.dirty == 0 && m.nw == 0;
        m.wprogs = 1 << prog | if told { 0 } else { m.wprogs };
        if self.dirty || !told {
            (m.dirty, m.nw) = (1, 0);
        } else {
            m.nw = self.wr.len() as u32;
            m.wr[..self.wr.len()].copy_from_slice(&self.wr);
        }
    }
}

impl GuestMem for SliceMem {
    fn size(&self) -> u32 {
        self.size
    }
    // in steps, each after a look at the gate (D-091)
    fn read(&mut self, addr: u32, n: usize) -> Result<Vec<u8>, Fault> {
        guest::check(self.size, addr, n)?;
        let mut out = vec![0u8; n];
        for (i, c) in out.chunks_mut(mbox::STEP).enumerate() {
            mbox::pass();
            unsafe { dev_read(self.base.add(addr as usize + i * mbox::STEP), c) };
        }
        Ok(out)
    }
    fn write(&mut self, addr: u32, data: &[u8]) -> Result<(), Fault> {
        guest::check(self.size, addr, data.len())?;
        for (i, c) in data.chunks(mbox::STEP).enumerate() {
            mbox::pass();
            unsafe { dev_write(self.base.add(addr as usize + i * mbox::STEP), c) };
        }
        if !self.dirty && !data.is_empty() {
            self.wr_bytes = self.wr_bytes.saturating_add(data.len() as u32);
            if self.wr.len() == mbox::MAX_WRITES || self.wr_bytes > mbox::WRITES_BYTES {
                self.dirty = true;
                self.wr.clear();
            } else {
                self.wr.push([addr, data.len() as u32]);
            }
        }
        Ok(())
    }
}

/// Copy out of a program's memory. The mapping may be cached (a buffer of the kernel's
/// CMA heap) or not (a program with threads, a worker's slice): the WPU and the daemon
/// go past the A53's caches, so the lines are dropped first. A line of an uncached
/// mapping is never in the cache, and dropping it costs little. 32 bytes a load: an
/// uncached load costs the same whatever its size.
unsafe fn dev_read(src: *const u8, dst: &mut [u8]) {
    unsafe {
        let n = dst.len();
        drop_lines(src, n);
        let mut i = 0;
        while i < n && !(src as usize + i).is_multiple_of(16) {
            dst[i] = std::ptr::read_volatile(src.add(i));
            i += 1;
        }
        #[cfg(target_arch = "aarch64")]
        while i + 32 <= n {
            std::arch::asm!("ldp {a:q}, {b:q}, [{s}]", "stp {a:q}, {b:q}, [{d}]", s = in(reg) src.add(i),
                            d = in(reg) dst.as_mut_ptr().add(i), a = out(vreg) _, b = out(vreg) _,
                            options(nostack, preserves_flags));
            i += 32;
        }
        while i + 8 <= n {
            let w = std::ptr::read_volatile(src.add(i) as *const u64);
            dst[i..i + 8].copy_from_slice(&w.to_le_bytes());
            i += 8;
        }
        while i < n {
            dst[i] = std::ptr::read_volatile(src.add(i));
            i += 1;
        }
    }
}

/// Copy into a program's memory, and out of the A53's caches to where the WPU reads it.
/// In a cached mapping a line written in part is read first, so an old copy of it is
/// dropped before; and it is written back whole, which would undo what another thread
/// stored beside it meanwhile: programs with threads get no cached mapping.
unsafe fn dev_write(dst: *mut u8, src: &[u8]) {
    unsafe {
        let n = src.len();
        if n == 0 {
            return;
        }
        drop_lines(dst, 1);
        drop_lines(dst.add(n - 1), 1);
        let mut i = 0;
        while i < n && !(dst as usize + i).is_multiple_of(8) {
            std::ptr::write_volatile(dst.add(i), src[i]);
            i += 1;
        }
        while i + 8 <= n {
            let w = u64::from_le_bytes(src[i..i + 8].try_into().unwrap());
            std::ptr::write_volatile(dst.add(i) as *mut u64, w);
            i += 8;
        }
        while i < n {
            std::ptr::write_volatile(dst.add(i), src[i]);
            i += 1;
        }
        drop_lines(dst, n);
    }
}

/// Write the lines of [p, p + n) back if they are dirty, and drop them from the A53's
/// caches (64-byte lines); complete when it returns.
unsafe fn drop_lines(p: *const u8, n: usize) {
    #[cfg(target_arch = "aarch64")]
    unsafe {
        let mut a = p as usize & !63;
        while a < p as usize + n {
            std::arch::asm!("dc civac, {}", in(reg) a, options(nostack, preserves_flags));
            a += 64;
        }
        std::arch::asm!("dsb sy", options(nostack, preserves_flags));
    }
    #[cfg(not(target_arch = "aarch64"))]
    let _ = (p, n);
}

/// The tenant's memory through the broker (simulation, or DDR not current).
pub struct BrokerMem<'a> {
    pub mb: &'a Shared,
    pub size: u32,
    /// whose memory, in a composition
    pub prog: u32,
}

impl BrokerMem<'_> {
    fn op(&self, op: u32, addr: u32, len: usize) -> Result<(), Fault> {
        let m = self.mb.m();
        m.prog = self.prog;
        m.m_op = op;
        m.m_addr = addr;
        m.m_len = len as u32;
        self.mb.post(mbox::MEMOP);
        self.mb.wait(&[mbox::MEMDONE], &|| true);
        if self.mb.m().m_fault != 0 { Err(Fault) } else { Ok(()) }
    }
}

impl GuestMem for BrokerMem<'_> {
    fn size(&self) -> u32 {
        self.size
    }
    // a request at a time, each after a look at the gate (D-091): no larger than a
    // step then
    fn read(&mut self, addr: u32, n: usize) -> Result<Vec<u8>, Fault> {
        guest::check(self.size, addr, n)?;
        let mut out = Vec::with_capacity(n);
        let mut a = addr;
        while out.len() < n {
            let k = (n - out.len()).min(if mbox::gated() { mbox::STEP } else { mbox::DATA });
            mbox::pass();
            self.op(mbox::M_READ, a, k)?;
            out.extend_from_slice(&self.mb.m().data[..k]);
            a += k as u32;
        }
        Ok(out)
    }
    fn write(&mut self, addr: u32, data: &[u8]) -> Result<(), Fault> {
        guest::check(self.size, addr, data.len())?;
        let step = if mbox::gated() { mbox::STEP } else { mbox::DATA };
        for (i, c) in data.chunks(step).enumerate() {
            mbox::pass();
            self.mb.m().data[..c.len()].copy_from_slice(c);
            self.op(mbox::M_WRITE, addr + (i * step) as u32, c.len())?;
        }
        Ok(())
    }
}

// ------------------------------------------------------------------ the worker
fn fd_sink(fd: i32) -> crate::wasi::Sink {
    Box::new(move |b: &[u8]| {
        let mut p = 0;
        while p < b.len() {
            let r = unsafe { libc::write(fd, b[p..].as_ptr() as *const _, b.len() - p) };
            if r <= 0 {
                break;
            }
            p += r as usize;
        }
    })
}

fn os_err(what: &str) -> String {
    format!("worker: {what}: {}", std::io::Error::last_os_error())
}

pub fn main() -> Result<u8, String> {
    let mut raw = Vec::new();
    std::io::stdin().read_to_end(&mut raw).map_err(|e| e.to_string())?;
    let s = Setup::decode(&raw)?;
    let mb = Shared::map(3)?;
    unsafe {
        libc::close(0);
        libc::syscall(libc::SYS_close_range, 4u32, u32::MAX, 0u32);
    }
    let slice = if s.slice.1 > 0 { Some(map_slice(s.slice.0, s.slice.1 as usize)?) } else { None };
    let preopens = if s.sandbox {
        enter_sandbox(s.uid, s.gid, &s.preopens)?
    } else {
        let mut v = Vec::new();
        for (g, h, _) in &s.preopens {
            v.push(crate::fs::Preopen { guest: g.clone(), host_fd: open_dir(h)? });
        }
        v
    };
    let mut w = Wasi::new(s.args, s.env, s.stdin, fd_sink(1), fd_sink(2));
    if !preopens.is_empty() {
        w.fs = Some(crate::fs::Fs::new(preopens));
    }
    if s.fixed {
        crate::fix(&mut w);
    }
    w.bind_names(&s.imports);
    serve(&mb, slice.map(|b| Slice(b, s.slice.1)), &std::sync::Mutex::new(w), &|| true, 50);
    Ok(0)
}

/// The program's memory as mapped here: base and bytes.
#[derive(Clone, Copy)]
pub struct Slice(pub *mut u8, pub u64);

// the mapping is the process's; threads serve calls against it one call at a time
unsafe impl Send for Slice {}

/// One stdin reader at a time (wpu-run with threads): it waits for input without
/// holding the Wasi the other threads use.
static STDIN: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Wait until `fd` has input (or its end).
fn wait_input(fd: i32) {
    let mut p = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
    while unsafe { libc::poll(&mut p, 1, -1) } < 0
        && std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {}
}

/// Serve host calls from mailbox `mb` until QUIT, or until `alive` says the broker is
/// gone (checked every `ms` once idle). `slice`: the tenant's memory mapped here, used
/// when the broker says DDR is current; otherwise memory goes through the broker.
/// `w` may be shared with other threads serving other slots (wpu-run, R2): a call
/// that blocks (stdin, a sleep) waits without holding it.
pub fn serve(mb: &Shared, slice: Option<Slice>, w: &std::sync::Mutex<Wasi>, alive: &dyn Fn() -> bool, ms: i64) {
    loop {
        if mb.wait_tick(&[mbox::CALL, mbox::QUIT], alive, ms, &mut || {}) != Some(mbox::CALL) {
            return;
        }
        let mut t0 = std::time::Instant::now();
        crate::mark::mark(crate::mark::M::CCall, mb.m().idx as u64, 0);
        let (idx, args) = {
            let m = mb.m();
            (m.idx, m.args[..(m.nargs as usize).min(mbox::MAX_ARGS)].to_vec())
        };
        let stdin = w.lock().unwrap().reads_stdin(idx, &args);
        let _reader = stdin.map(|fd| {
            let g = STDIN.lock().unwrap();
            wait_input(fd);
            g
        });
        // results that had to wait for memory of the program's (WASI 0.2), now with it
        let mut lower: Option<Lower> = None;
        let r = loop {
            mbox::pass();
            let mut step = |mem: &mut dyn GuestMem| match lower.take() {
                Some(l) => (Served::Done(crate::wasi2::lowered(l, mem)), None),
                None => {
                    let mut w = w.lock().unwrap();
                    (w.serve(idx, &args, mem), w.take_nap())
                }
            };
            let (size, direct) = (mb.m().mem_size, mb.m().direct != 0);
            let ((r, nap), dirty, wr) = match slice {
                Some(Slice(base, len)) if direct && size as u64 <= len => {
                    let mut mem = SliceMem::new(base, size);
                    let r = step(&mut mem);
                    (r, mem.dirty, mem.wr)
                }
                _ => (step(&mut BrokerMem { mb, size, prog: 0 }), false, Vec::new()),
            };
            if let Some(d) = nap {
                std::thread::sleep(d);
            }
            let m = mb.m();
            m.wprogs = 1; // (its own memory: a program alone is program 0)
            m.dirty = dirty as u32;
            m.nw = wr.len() as u32;
            m.wr[..wr.len()].copy_from_slice(&wr);
            match r {
                Served::Done(r) => break r,
                // (nothing written yet)
                Served::Wait(u) => {
                    crate::wasi2::wait(u);
                    if !alive() {
                        return;
                    }
                }
                Served::Guest(mut l) => {
                    loop {
                        let req = l.requests();
                        if req.is_empty() {
                            break;
                        }
                        let m = mb.m();
                        m.nres = req.len() as u32;
                        m.results[..req.len()].copy_from_slice(&req);
                        m.svc_ns = t0.elapsed().as_nanos().min(u32::MAX as u128) as u32;
                        mb.post(mbox::ALLOC);
                        if mb.wait_tick(&[mbox::ALLOCATED, mbox::QUIT], alive, ms, &mut || {}) != Some(mbox::ALLOCATED) {
                            return; // the program ended in its cabi_realloc
                        }
                        t0 = std::time::Instant::now();
                        l.given(&m.results[..(m.nres as usize).min(mbox::MAX_RESULTS)]);
                    }
                    lower = Some(l);
                }
            }
        };
        mb.answer(r);
        let m = mb.m();
        m.svc_ns = t0.elapsed().as_nanos().min(u32::MAX as u128) as u32;
        crate::mark::mark(crate::mark::M::CDone, idx as u64, 0);
        mb.post(mbox::DONE);
    }
}

/// Map exactly the tenant's slice (device memory, uncached) and close /dev/mem.
fn map_slice(phys: u64, len: usize) -> Result<*mut u8, String> {
    unsafe {
        let p = std::ffi::CString::new("/dev/mem").unwrap();
        let fd = libc::open(p.as_ptr(), libc::O_RDWR | libc::O_SYNC);
        if fd < 0 {
            return Err(os_err("open /dev/mem"));
        }
        let v = libc::mmap(std::ptr::null_mut(), len, libc::PROT_READ | libc::PROT_WRITE, libc::MAP_SHARED, fd,
                           phys as libc::off_t);
        libc::close(fd);
        if v == libc::MAP_FAILED {
            return Err(os_err("map the memory slice"));
        }
        Ok(v as *mut u8)
    }
}

fn open_dir(path: &str) -> Result<i32, String> {
    let c = std::ffi::CString::new(path).map_err(|_| "bad path")?;
    let fd = unsafe { libc::open(c.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC) };
    if fd < 0 { Err(os_err(&format!("open the preopened directory {path}"))) } else { Ok(fd) }
}

fn cstr(s: &str) -> std::ffi::CString {
    std::ffi::CString::new(s).unwrap()
}

fn enter_sandbox(uid: u32, gid: u32, pre: &[(String, String, bool)])
                 -> Result<Vec<crate::fs::Preopen>, String> {
    let null = std::ptr::null::<libc::c_char>();
    unsafe {
        if libc::unshare(libc::CLONE_NEWNS | libc::CLONE_NEWNET | libc::CLONE_NEWIPC | libc::CLONE_NEWUTS) != 0 {
            return Err(os_err("unshare"));
        }
        let root = cstr("/");
        if libc::mount(null, root.as_ptr(), null, libc::MS_REC | libc::MS_PRIVATE, std::ptr::null()) != 0 {
            return Err(os_err("make mounts private"));
        }
        // our own root: a small tmpfs with the preopened directories bind-mounted in
        let top = cstr(EMPTY_ROOT);
        let safe = libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC;
        let (tmpfs, opts) = (cstr("tmpfs"), cstr("size=64k,mode=0755"));
        if libc::mount(tmpfs.as_ptr(), top.as_ptr(), tmpfs.as_ptr(), safe, opts.as_ptr() as *const _) != 0 {
            return Err(os_err("mount the worker's root"));
        }
        for (i, (_, host, ro)) in pre.iter().enumerate() {
            let t = cstr(&format!("{EMPTY_ROOT}/p{i}"));
            let h = cstr(host);
            if libc::mkdir(t.as_ptr(), 0o755) != 0
                || libc::mount(h.as_ptr(), t.as_ptr(), null, libc::MS_BIND | libc::MS_REC, std::ptr::null()) != 0
                || libc::mount(null, t.as_ptr(), null,
                               libc::MS_BIND | libc::MS_REMOUNT | safe | if *ro { libc::MS_RDONLY } else { 0 },
                               std::ptr::null()) != 0
            {
                return Err(os_err(&format!("bind {host}")));
            }
        }
        if libc::mount(null, top.as_ptr(), null, libc::MS_REMOUNT | libc::MS_RDONLY | safe, std::ptr::null()) != 0 {
            return Err(os_err("make the worker's root read-only"));
        }
        if libc::chroot(top.as_ptr()) != 0 || libc::chdir(root.as_ptr()) != 0 {
            return Err(os_err("chroot"));
        }
        for (res, v) in [(libc::RLIMIT_NOFILE, 64), (libc::RLIMIT_CORE, 0), (libc::RLIMIT_FSIZE, 1 << 30)] {
            let l = libc::rlimit { rlim_cur: v, rlim_max: v };
            if libc::setrlimit(res, &l) != 0 {
                return Err(os_err("setrlimit"));
            }
        }
        if libc::setgroups(0, std::ptr::null()) != 0 || libc::setresgid(gid, gid, gid) != 0
            || libc::setresuid(uid, uid, uid) != 0
        {
            return Err(os_err("drop privileges"));
        }
        if libc::getuid() != uid || libc::geteuid() != uid {
            return Err("worker: still privileged".into());
        }
        // opened as the tenant: the kernel checks its permissions
        let mut out = Vec::new();
        for (i, (g, _, _)) in pre.iter().enumerate() {
            out.push(crate::fs::Preopen { guest: g.clone(), host_fd: open_dir(&format!("/p{i}"))? });
        }
        if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
            return Err(os_err("no_new_privs"));
        }
        seccomp()?;
        Ok(out)
    }
}

// ------------------------------------------------------------------ seccomp
#[repr(C)]
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
struct SockFilter {
    code: u16,
    jt: u8,
    jf: u8,
    k: u32,
}

#[repr(C)]
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
struct SockFprog {
    len: u16,
    filter: *const SockFilter,
}

#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const LD_ABS: u16 = 0x20; // BPF_LD | BPF_W | BPF_ABS
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const JEQ: u16 = 0x15; // BPF_JMP | BPF_JEQ | BPF_K
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const RET: u16 = 0x06; // BPF_RET | BPF_K
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const JSET: u16 = 0x45; // BPF_JMP | BPF_JSET | BPF_K
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const ALLOW: u32 = 0x7fff_0000;
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const ENOSYS: u32 = 0x0005_0000 | 38; // SECCOMP_RET_ERRNO | ENOSYS
#[cfg_attr(not(target_arch = "aarch64"), allow(dead_code))]
const KILL: u32 = 0x8000_0000; // SECCOMP_RET_KILL_PROCESS

#[cfg(target_arch = "aarch64")]
mod nr {
    pub const ARCH: u32 = 0xC000_00B7; // AUDIT_ARCH_AARCH64
    pub const MMAP: u32 = 222;
    pub const CLONE: u32 = 220;
    pub const CLONE3: u32 = 435;
    /// write, writev, futex, clock_gettime, clock_getres, clock_nanosleep, nanosleep,
    /// sched_yield, exit, exit_group, munmap, mremap, brk, madvise, mprotect,
    /// rt_sigreturn, rt_sigprocmask, sigaltstack, rt_sigaction, gettid, getpid,
    /// tgkill, getrandom, close, restart_syscall (a call interrupted by a stop, D-071);
    /// the file system (fs.rs): openat2 (not openat), read, pread64, pwrite64, lseek,
    /// fstat, newfstatat, statx, getdents64, mkdirat, unlinkat, symlinkat, linkat,
    /// renameat, renameat2, readlinkat, ftruncate, fallocate, fsync, fdatasync, utimensat, fcntl,
    /// pwritev2 (an append stream's writes)
    pub const ALLOWED: &[u32] = &[64, 66, 98, 113, 114, 115, 101, 124, 93, 94, 215, 216, 214, 233, 226, 139,
                                  135, 132, 134, 178, 172, 131, 278, 57, 128,
                                  437, 63, 67, 68, 62, 80, 79, 291, 61, 34, 35, 36, 37, 38, 276, 78, 46, 47,
                                  82, 83, 88, 25, 287];
}

#[cfg(target_arch = "aarch64")]
fn seccomp() -> Result<(), String> {
    seccomp_with(&[], false)
}

/// The filter for wpu-run (client.rs): the worker's, plus ppoll (is the daemon still
/// there? stdin has input?), recvfrom (its final message; it cannot carry file
/// descriptors) and threads (R2): clone with CLONE_THREAD only, so never a new
/// process (the daemon takes the client's pid for its own while the socket is open).
#[cfg(target_arch = "aarch64")]
pub fn seccomp_client() -> Result<(), String> {
    // getcpu for the marks, only while they are on (`mark::start`, before this)
    if crate::mark::start() {
        return seccomp_with(&[73, 207, libc::SYS_getcpu as u32], true);
    }
    seccomp_with(&[73, 207], true)
}

#[cfg(target_arch = "aarch64")]
fn seccomp_with(extra: &[u32], threads: bool) -> Result<(), String> {
    let ins = |code, jt, jf, k| SockFilter { code, jt, jf, k };
    let mut f = vec![ins(LD_ABS, 0, 0, 4), ins(JEQ, 1, 0, nr::ARCH), ins(RET, 0, 0, KILL), ins(LD_ABS, 0, 0, 0)];
    for &n in nr::ALLOWED.iter().chain(extra) {
        f.push(ins(JEQ, 0, 1, n));
        f.push(ins(RET, 0, 0, ALLOW));
    }
    if threads {
        // clone: flags (args[0], its low word) must hold CLONE_THREAD
        f.push(ins(JEQ, 0, 4, nr::CLONE));
        f.push(ins(LD_ABS, 0, 0, 16));
        f.push(ins(JSET, 0, 1, libc::CLONE_THREAD as u32));
        f.push(ins(RET, 0, 0, ALLOW));
        f.push(ins(RET, 0, 0, KILL));
        // clone3 keeps its flags in memory, out of the filter's reach: ENOSYS, and
        // the C library falls back to clone
        f.push(ins(JEQ, 0, 1, nr::CLONE3));
        f.push(ins(RET, 0, 0, ENOSYS));
    }
    // mmap: anonymous only (fd == -1), so nothing new can be mapped from a file
    f.push(ins(JEQ, 0, 3, nr::MMAP));
    f.push(ins(LD_ABS, 0, 0, 16 + 8 * 4));
    f.push(ins(JEQ, 0, 1, 0xFFFF_FFFF));
    f.push(ins(RET, 0, 0, ALLOW));
    f.push(ins(RET, 0, 0, KILL));
    let prog = SockFprog { len: f.len() as u16, filter: f.as_ptr() };
    let r = unsafe { libc::prctl(libc::PR_SET_SECCOMP, libc::SECCOMP_MODE_FILTER, &prog as *const SockFprog, 0, 0) };
    if r != 0 { Err(os_err("seccomp")) } else { Ok(()) }
}

#[cfg(not(target_arch = "aarch64"))]
pub fn seccomp_client() -> Result<(), String> {
    seccomp()
}

#[cfg(not(target_arch = "aarch64"))]
fn seccomp() -> Result<(), String> {
    Err("worker: the sandbox's seccomp filter is written for aarch64 (the board)".into())
}
