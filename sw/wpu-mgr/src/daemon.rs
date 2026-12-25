//! wpu-mgrd (D-069): the daemon that owns the WPU, and its protocol with the programs
//! it runs. A program's own process (`client.rs`, started by binfmt_misc as
//! `wpu-run ./prog.wasm`) connects to the daemon's socket and sends its image; the
//! daemon gives it a hardware context (or queues it until one is free), loads it and
//! hands back the mailbox (a memfd, SCM_RIGHTS). The client then serves the program's
//! WASI calls itself, as the invoking user, sandboxed; the daemon only moves host
//! calls between the context and the mailbox, and never trusts what the client sends:
//! the image is parsed and checked like any other, memory requests are bounded by the
//! context's memory, and the client never reaches the WPU's registers.
//!
//! Wire format (little-endian):
//!   client: "WPUR" u32 version, u32 max_pages (0: an equal share of the pool),
//!           u32 flags ([7:0] most threads, the main one included; 0: MAX_THREADS),
//!           u32 len, image
//!   daemon: u32 status (0 ok), u32 ctx, u32 len, message  [+ the mailbox fd when ok]
//!           (a composition, "WPUC", D-098: the message has a byte for each program,
//!           1 if its memory's fd follows the mailbox's)
//!   ... host calls through the mailbox ...
//!   daemon: u32 kind, u32 code, u32 pc, u32 len, u64 retired, u64 host_calls,
//!           u64 host_ns, message
//! A client that closes its socket ends its program (the daemon halts the context).
//!
//! Threads (R2, D-077, D-080): a program that imports `wasi.thread-spawn` (and exports
//! `wasi_thread_start`) gets a mailbox slot per thread, up to MAX_THREADS; the daemon
//! serves thread-spawn itself, runs each thread from an OS thread of its own in a
//! context of its own (queued for one like a program, swapped like one), and ends
//! them all when one exits or traps, or `_start` returns (`threads.rs`).

use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use crate::broker::{Answer, Others, Req};
use crate::compose::{self, CompHost, Composition, Direct};
use crate::image::Image;
use crate::mbox::{self, Shared};
use crate::sched::Sched;
use crate::threads::{End, Group, MAX_THREADS, THREAD_START};
use crate::wasi::Wasi;
use crate::regs::{REG, g};
use crate::wpu::{Gate, Host, HostResult, Limits, MAX_GATES, Mem, Outcome, Program, Seed, Wpu};

pub const SOCKET: &str = "/run/wpu/wpu.sock";
/// 2: threads (R2), a mailbox slot per thread
pub const VERSION: u32 = 3;
pub const MAX_IMAGE: usize = 64 << 20;

pub const K_DONE: u32 = 0;
pub const K_EXIT: u32 = 1;
pub const K_TRAP: u32 = 2;
pub const K_HALTED: u32 = 3;
pub const K_ERROR: u32 = 4;

/// The end of a program, as the daemon reports it.
#[derive(Debug, Default)]
pub struct Final {
    pub kind: u32,
    pub code: u32,
    pub pc: u32,
    pub retired: u64,
    pub host_calls: u64,
    pub host_ns: u64,
    pub msg: String,
}

impl Final {
    pub fn encode(&self) -> Vec<u8> {
        let mut o = Vec::new();
        for v in [self.kind, self.code, self.pc, self.msg.len() as u32] {
            o.extend_from_slice(&v.to_le_bytes());
        }
        for v in [self.retired, self.host_calls, self.host_ns] {
            o.extend_from_slice(&v.to_le_bytes());
        }
        o.extend_from_slice(self.msg.as_bytes());
        o
    }
    pub fn read(s: &mut UnixStream) -> std::io::Result<Final> {
        let mut h = [0u8; 40];
        s.read_exact(&mut h)?;
        let u = |i: usize| u32::from_le_bytes(h[4 * i..4 * i + 4].try_into().unwrap());
        let q = |i: usize| u64::from_le_bytes(h[16 + 8 * i..24 + 8 * i].try_into().unwrap());
        let mut m = vec![0u8; (u(3) as usize).min(1 << 16)];
        s.read_exact(&mut m)?;
        Ok(Final { kind: u(0), code: u(1), pc: u(2), retired: q(0), host_calls: q(1), host_ns: q(2),
                   msg: String::from_utf8_lossy(&m).into() })
    }
}

/// Send `data` with file descriptors attached (SCM_RIGHTS).
pub fn send_fds(s: &UnixStream, data: &[u8], fds: &[RawFd]) -> std::io::Result<()> {
    unsafe {
        let mut iov = libc::iovec { iov_base: data.as_ptr() as *mut _, iov_len: data.len() };
        let space = libc::CMSG_SPACE(std::mem::size_of_val(fds) as u32) as usize;
        let mut cbuf = vec![0u8; space];
        let mut msg: libc::msghdr = std::mem::zeroed();
        msg.msg_iov = &mut iov;
        msg.msg_iovlen = 1;
        if !fds.is_empty() {
            msg.msg_control = cbuf.as_mut_ptr() as *mut _;
            msg.msg_controllen = space as _;
            let c = libc::CMSG_FIRSTHDR(&msg);
            (*c).cmsg_level = libc::SOL_SOCKET;
            (*c).cmsg_type = libc::SCM_RIGHTS;
            (*c).cmsg_len = libc::CMSG_LEN(std::mem::size_of_val(fds) as u32) as _;
            std::ptr::copy_nonoverlapping(fds.as_ptr(), libc::CMSG_DATA(c) as *mut RawFd, fds.len());
        }
        if libc::sendmsg(s.as_raw_fd(), &msg, libc::MSG_NOSIGNAL) != data.len() as isize {
            return Err(std::io::Error::last_os_error());
        }
    }
    Ok(())
}

/// Receive exactly `n` bytes and the file descriptors that came with them.
pub fn recv_fds(s: &UnixStream, n: usize) -> std::io::Result<(Vec<u8>, Vec<RawFd>)> {
    let mut data = vec![0u8; n];
    let mut fds = Vec::new();
    let mut got = 0;
    while got < n {
        unsafe {
            let mut iov = libc::iovec { iov_base: data[got..].as_mut_ptr() as *mut _, iov_len: n - got };
            let mut cbuf = [0u8; 128];
            let mut msg: libc::msghdr = std::mem::zeroed();
            msg.msg_iov = &mut iov;
            msg.msg_iovlen = 1;
            msg.msg_control = cbuf.as_mut_ptr() as *mut _;
            msg.msg_controllen = cbuf.len() as _;
            let k = libc::recvmsg(s.as_raw_fd(), &mut msg, libc::MSG_CMSG_CLOEXEC);
            if k < 0 {
                return Err(std::io::Error::last_os_error());
            }
            if k == 0 {
                return Err(std::io::ErrorKind::UnexpectedEof.into());
            }
            let mut c = libc::CMSG_FIRSTHDR(&msg);
            while !c.is_null() {
                if (*c).cmsg_level == libc::SOL_SOCKET && (*c).cmsg_type == libc::SCM_RIGHTS {
                    let cnt = ((*c).cmsg_len as usize - libc::CMSG_LEN(0) as usize) / size_of::<RawFd>();
                    let p = libc::CMSG_DATA(c) as *const RawFd;
                    for i in 0..cnt {
                        fds.push(*p.add(i));
                    }
                }
                c = libc::CMSG_NXTHDR(&msg, c);
            }
            got += k as usize;
        }
    }
    Ok((data, fds))
}

/// Is the peer gone (closed, or sent something it never should)?
pub fn peer_gone(fd: RawFd) -> bool {
    let mut p = libc::pollfd { fd, events: libc::POLLIN | libc::POLLRDHUP, revents: 0 };
    unsafe { libc::poll(&mut p, 1, 0) > 0 }
}

// --------------------------------------------------------------------- daemon
/// How long a program that finds no memory buffer waits even when no other program
/// holds one: the kernel frees a buffer only once its client has exited.
const MEM_GRACE: Duration = Duration::from_secs(3);

/// A client's program: what its threads share (R2).
struct Prog {
    home: Arc<Home>,
    group: Arc<Group>,
    img: Arc<Image>,
    grants: Vec<u32>,
    lim: Limits,
    /// the mailbox, slot 0 (the main thread's); `nslots` in all
    mb: Shared,
    nslots: usize,
    sock: RawFd,
    /// the client maps the program's memory (a dma-buf, D-070)
    mapped: bool,
    /// the client's pid (SO_PEERCRED; 0: unknown)
    pid: i32,
    who: String,
    /// the OS threads of its threads, joined at the end
    handles: Mutex<Vec<std::thread::JoinHandle<()>>>,
}

/// One thread of a client's program: host calls go through its mailbox slot to the
/// client.
pub struct ClientHost {
    prog: Arc<Prog>,
    mb: Shared,
    slot: usize,
    memops: u64,
    /// whether the client was last seen stopped, and when it was looked at
    stopped: bool,
    seen: Option<std::time::Instant>,
    /// the thread is idle (D-087): parked in a wait for a tick, or in a host call that
    /// blocked; else it counts among its program's active threads (`Sched::active`)
    idle: bool,
}

impl Drop for ClientHost {
    /// The thread ended.
    fn drop(&mut self) {
        if !self.idle {
            self.prog.home.sched(|s, id| s.active(id, false));
        }
    }
}

/// How a thread's run ended, as the program's end (`Group::finish`).
fn end_of(o: &Result<Outcome, String>) -> End {
    let (kind, code, pc, msg) = match o {
        Ok(Outcome::Done(_)) => (K_DONE, 0, 0, String::new()),
        Ok(Outcome::Exit(c)) => (K_EXIT, *c, 0, String::new()),
        Ok(Outcome::Trap { code, pc }) => (K_TRAP, *code, *pc, crate::regs::trap_name(*code).to_string()),
        Ok(Outcome::Halted | Outcome::Preempted | Outcome::Left) => (K_HALTED, 0, 0, "halted".into()),
        Err(e) => (K_ERROR, 0, 0, e.clone()),
    };
    End { kind, code, pc, msg }
}

impl Prog {
    /// A thread's host, the thread active from now on (`ClientHost::idle`).
    fn host(self: &Arc<Self>, slot: usize) -> ClientHost {
        self.home.sched(|s, id| s.active(id, true));
        ClientHost { prog: self.clone(), mb: self.mb.slot(slot), slot, memops: 0, stopped: false, seen: None,
                     idle: false }
    }

    /// The client left, or the program ended.
    fn gone(&self) -> bool {
        self.group.ended() || peer_gone(self.sock)
    }

    /// wasi.thread-spawn: a mailbox slot and an id for the thread, and an OS thread
    /// that waits for a context and runs it; -1 at the limit.
    fn spawn(self: &Arc<Self>, seed: Seed, arg: u32) -> i32 {
        if self.nslots < 2 {
            return -1;
        }
        let Some((slot, tid)) = self.group.add_thread() else { return -1 };
        if slot >= self.nslots {
            self.group.remove_thread(slot);
            return -1;
        }
        self.mb.announce(slot);
        let me = self.clone();
        let name = format!("p{}.{slot}", self.home.id);   // top -H, ps -T
        match std::thread::Builder::new().name(name).spawn(move || me.thread(slot, tid, arg, seed)) {
            Ok(h) => {
                self.handles.lock().unwrap().push(h);
                tid as i32
            }
            Err(_) => {
                self.group.remove_thread(slot);
                -1
            }
        }
    }

    /// A spawned thread, from its context to its end: a new instance on the program's
    /// memory, its start function, then `wasi_thread_start(tid, arg)`. Returning ends
    /// only the thread; exiting, a trap or an error ends the program.
    fn thread(self: Arc<Self>, slot: usize, tid: u32, arg: u32, seed: Seed) {
        let mut host = self.host(slot);
        let me = self.clone();
        let o = match self.home.take(Some(self.sock), &|| me.group.ended()) {
            Ok(Some(ctx)) => {
                let (o, held) = match Program::new_thread(self.home.wpu(), self.img.clone(), ctx, &self.grants,
                                                          self.home.limits(self.lim), seed, self.group.clone(), slot) {
                    Ok(mut p) => {
                        let o = p.run_start(&mut host)
                            .and_then(|_| p.call_export(THREAD_START, &[tid as u64, arg as u64], None, &mut host));
                        self.group.account(&p);
                        let held = (!p.is_parked()).then_some(p.ctx);
                        drop(p); // its regions; the memory stays the program's
                        (o, held)
                    }
                    Err(e) => (Err(format!("thread {tid}: {e}")), Some(ctx)),
                };
                if let Some(c) = held {
                    self.home.sched(|s, id| s.give_back(id, c));
                }
                o
            }
            Ok(None) => Ok(Outcome::Halted),
            Err(e) => Err(e),
        };
        if !matches!(o, Ok(Outcome::Done(_))) {
            self.group.finish(end_of(&o));
        }
        self.group.remove_thread(slot);
    }
}

/// The user the daemon becomes once it has opened the WPU (`--user`; `-`: stay).
const USER: &str = "wpu";

/// Become `user` for good (all threads), if running as root: no groups, no way back,
/// no new privileges, and not dumpable, so no process of that user can ptrace the
/// daemon or read its memory (the register window). Returns the user it became.
fn drop_root(user: &str) -> Result<Option<String>, String> {
    if unsafe { libc::geteuid() } != 0 {
        return Ok(None);
    }
    let name = std::ffi::CString::new(user).map_err(|_| "--user: bad name")?;
    let pw = unsafe { libc::getpwnam(name.as_ptr()) };
    if pw.is_null() {
        return Err(format!("user {user} does not exist (install.sh creates it; --user - keeps root)"));
    }
    let (uid, gid) = unsafe { ((*pw).pw_uid, (*pw).pw_gid) };
    if uid == 0 {
        return Err(format!("user {user} is root"));
    }
    let err = |what: &str| format!("{what}: {}", std::io::Error::last_os_error());
    unsafe {
        // not dumpable first: from setuid on, a process of that user must not attach
        if libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0) != 0 {
            return Err(err("PR_SET_DUMPABLE"));
        }
        if libc::setgroups(0, std::ptr::null()) != 0 {
            return Err(err("setgroups"));
        }
        // the C library applies these to every thread (the interrupt thread too)
        if libc::setresgid(gid, gid, gid) != 0 {
            return Err(err("setresgid"));
        }
        if libc::setresuid(uid, uid, uid) != 0 {
            return Err(err("setresuid"));
        }
        if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
            return Err(err("PR_SET_NO_NEW_PRIVS"));
        }
        // a change of ids resets the flag to fs.suid_dumpable: set it again
        libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0);
        if libc::setuid(0) == 0 {
            return Err("still able to become root".into());
        }
    }
    // every thread, not just this one
    for t in std::fs::read_dir("/proc/self/task").map_err(|e| e.to_string())? {
        let st = std::fs::read_to_string(t.map_err(|e| e.to_string())?.path().join("status"))
            .map_err(|e| e.to_string())?;
        let ids = |k: &str| st.lines().find(|l| l.starts_with(k)).map(|l| l.split_whitespace().skip(1)
            .map(|x| x.parse::<u32>().unwrap_or(0)).collect::<Vec<_>>()).unwrap_or_default();
        if ids("Uid:").iter().any(|&x| x != uid) || ids("Gid:").iter().any(|&x| x != gid) {
            return Err(format!("a thread kept its ids: {:?} {:?}", ids("Uid:"), ids("Gid:")));
        }
    }
    Ok(Some(user.to_string()))
}

/// Free CMA in bytes (/proc/meminfo CmaFree), if the kernel says.
fn cma_free() -> Option<u64> {
    let m = std::fs::read_to_string("/proc/meminfo").ok()?;
    let l = m.lines().find(|l| l.starts_with("CmaFree:"))?;
    Some(l.split_whitespace().nth(1)?.parse::<u64>().ok()? * 1024)
}

/// The process on the other end of a Unix socket (0 if the kernel does not say).
fn peer_pid(fd: RawFd) -> i32 {
    let mut c = libc::ucred { pid: 0, uid: 0, gid: 0 };
    let mut n = size_of::<libc::ucred>() as libc::socklen_t;
    let r = unsafe {
        libc::getsockopt(fd, libc::SOL_SOCKET, libc::SO_PEERCRED, &mut c as *mut _ as *mut _, &mut n)
    };
    if r == 0 { c.pid } else { 0 }
}

/// Is process `pid` stopped (by a signal, `T`, or a debugger, `t`)? While the client's
/// socket is open its pid cannot have been reused: the socket is close-on-exec and
/// the client does not fork.
/// How often a thread looks whether its client is stopped (Ctrl-Z): its wait for a
/// stop ticks every 100 ms (TICK), so a stop is seen within 150 ms (100 before).
const PAUSE_POLL: Duration = Duration::from_millis(50);

pub fn proc_stopped(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    let s = match std::fs::read(format!("/proc/{pid}/stat")) {
        Ok(s) => s,
        Err(_) => return false,
    };
    // "pid (comm) S ...": comm may hold spaces and parentheses, so take the last ')'
    match s.iter().rposition(|&b| b == b')') {
        Some(i) => matches!(s.get(i + 2), Some(b'T') | Some(b't')),
        None => false,
    }
}

impl ClientHost {
    /// The client maps the program's memory.
    pub fn mapped(&self) -> bool {
        self.prog.mapped
    }

    /// A context, if one is free now (`Sched::take_now`).
    pub fn take_now(&mut self) -> Option<u32> {
        let c = self.prog.home.sched(|s, id| s.take_now(id))?;
        if self.idle {
            self.idle = false;
            self.prog.home.sched(|s, id| s.active(id, true));
        }
        Some(c)
    }

    /// `ask` for a program of a composition: `rest` gives back the contexts the others
    /// hold.
    pub fn ask_with(&mut self, req: Req, mem: &mut Mem, others: &mut Others,
                    rest: &mut dyn FnMut(&mut dyn FnMut(u32))) -> Answer {
        let (prog, t0) = (self.prog.clone(), std::time::Instant::now());
        let idle_now = &mut self.idle;
        let mut idle = |m: &mut Mem| {
            let h = &prog.home;
            if !h.sched(|s, id| s.releasing(id) || t0.elapsed() >= crate::wpu::BLOCKED && s.contended(id)) {
                return;
            }
            let mut give = |c| {
                if !*idle_now {
                    *idle_now = true;
                    h.sched(|s, id| s.active(id, false));
                }
                h.sched(|s, id| s.give_back(id, c));
            };
            rest(&mut give);
            if !m.is_parked()
                && let Ok(c) = m.park() {
                give(c);
            }
        };
        mem.waker(Some(self.mb.state_addr()));
        let r = crate::broker::exchange(&self.mb, prog.mapped, &mut self.memops, req, mem, others, &|| !prog.gone(),
                                        &mut idle);
        mem.waker(None);
        r.unwrap_or_else(|| Answer::Host(HostResult::Fail("the program's process ended".into())))
    }

    /// Post `req` to the client and serve it until it answers.
    fn ask(&mut self, req: Req, mem: &mut Mem) -> HostResult {
        // a call that blocks (stdin, a stopped client) gives the context to a waiting
        // program or thread (D-072), and to its program's next turn when its turn
        // ends meanwhile (D-087); the thread is idle from then on
        let (prog, t0) = (self.prog.clone(), std::time::Instant::now());
        let idle_now = &mut self.idle;
        let mut idle = |m: &mut Mem| {
            let h = &prog.home;
            if !m.is_parked()
                && h.sched(|s, id| s.releasing(id) || t0.elapsed() >= crate::wpu::BLOCKED && s.contended(id))
                && let Ok(c) = m.park() {
                if !*idle_now {
                    *idle_now = true;
                    h.sched(|s, id| s.active(id, false));
                }
                h.sched(|s, id| s.give_back(id, c));
            }
        };
        mem.waker(Some(self.mb.state_addr()));
        let r = crate::broker::ask(&self.mb, prog.mapped, &mut self.memops, req, mem, &|| !prog.gone(), &mut idle);
        mem.waker(None);
        r.unwrap_or_else(|| HostResult::Fail("the program's process ended".into()))
    }
}

impl Host for ClientHost {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        self.ask(Req::Call(idx, args), mem)
    }
    fn resume(&mut self, at: &[u64], mem: &mut Mem) -> HostResult {
        self.ask(Req::Memory(at), mem)
    }
    fn cancelled(&mut self) -> bool {
        self.prog.gone()
    }
    fn contended(&mut self) -> bool {
        self.prog.home.sched(|s, id| s.contended(id))
    }
    fn give_back(&mut self, ctx: u32, idle: bool) {
        if idle {
            self.went_idle();
        }
        self.prog.home.sched(|s, id| s.give_back(id, ctx));
    }
    fn take(&mut self) -> Option<u32> {
        if self.idle {
            self.idle = false;
            self.prog.home.sched(|s, id| s.active(id, true));
        }
        let g = self.prog.group.clone();
        self.prog.home.take(Some(self.prog.sock), &|| g.ended()).ok().flatten()
    }
    fn releasing(&mut self) -> bool {
        self.prog.home.sched(|s, id| s.releasing(id))
    }
    fn claim(&mut self) -> bool {
        self.prog.home.sched(|s, id| s.claim(id))
    }
    fn unclaim(&mut self) {
        self.prog.home.sched(|s, id| s.unclaim(id))
    }
    fn siblings_wait(&mut self) -> bool {
        self.prog.home.sched(|s, id| s.siblings_wait(id))
    }
    fn turns_ended(&mut self) -> Option<u64> {
        self.prog.home.sched(|s, id| s.turns_ended(id))
    }
    fn went_idle(&mut self) {
        if !self.idle {
            self.idle = true;
            self.prog.home.sched(|s, id| s.active(id, false));
        }
    }
    fn paused(&mut self) -> bool {
        // /proc/PID/stat costs about 70 µs on the board: looked at once per PAUSE_POLL,
        // not on every poke (a context whose wait a poke ended took that long to see
        // its stop: a stale poke made one program's turns start later, D-089)
        if self.seen.is_some_and(|t| t.elapsed() < PAUSE_POLL) {
            return self.stopped;
        }
        self.seen = Some(std::time::Instant::now());
        let st = proc_stopped(self.prog.pid);
        if st != self.stopped {
            self.stopped = st;
            if self.slot == 0 {
                eprintln!("wpu-mgrd: {}: {}", self.prog.who, if st { "paused" } else { "continued" });
            }
        }
        st
    }
    fn spawn(&mut self, seed: Seed, arg: u32) -> i32 {
        self.prog.spawn(seed, arg)
    }
}

/// A core, with the scheduler of its contexts.
#[derive(Clone)]
struct Core {
    wpu: Arc<Wpu>,
    sched: Arc<Sched>,
}

/// The build's cores, and the programs on them.
struct Cores {
    all: Vec<Core>,
    homes: Mutex<Vec<std::sync::Weak<Home>>>,
    /// a program left: the cores may be out of balance (`balance`)
    left: Mutex<bool>,
    cv: std::sync::Condvar,
    /// one user's programs at a time on all cores (`--isolate users`, `step.rs`)
    by_user: bool,
}

/// Where a program is (R4 step C). It changes core only while it holds no context
/// (`move_to`): who has one for a thread of it may use `wpu` until that is given back.
struct Home {
    /// its number in every scheduler
    id: u64,
    float_unit: bool,
    /// read: something is asked of its scheduler; written: it moves
    at: std::sync::RwLock<Core>,
    /// its programs, once they are loaded
    progs: Mutex<Vec<Unit>>,
    /// (tests: the slots it had had at its last move)
    moved_at: std::sync::atomic::AtomicU64,
}

/// A program of a `Home`: its thread group, and its code with the room that takes. The home is
/// a user of that code on its core (`Wpu::hold_code`), so the code is there before
/// the program comes, whatever else is loaded meanwhile.
struct Unit {
    group: Arc<Group>,
    code: Option<(Arc<[u8]>, u32)>,
}

/// A program that does not give its contexts back for so long (it is being loaded, or its
/// client is stopped) does not move now. WPU_MOVE_WAIT=S: a simulated core needs longer.
fn move_wait() -> Duration {
    static S: std::sync::OnceLock<u64> = std::sync::OnceLock::new();
    Duration::from_secs(*S.get_or_init(|| std::env::var("WPU_MOVE_WAIT").ok().and_then(|v| v.parse().ok()).unwrap_or(2)))
}

impl Home {
    fn wpu(&self) -> Arc<Wpu> {
        self.at.read().unwrap().wpu.clone()
    }

    /// Ask its scheduler something; not `take`, which waits.
    fn sched<R>(&self, f: impl FnOnce(&Sched, u64) -> R) -> R {
        f(&self.at.read().unwrap().sched, self.id)
    }

    /// `Sched::take`, on the core where the program is by then.
    fn take(&self, sock: Option<RawFd>, stop: &dyn Fn() -> bool) -> Result<Option<u32>, String> {
        loop {
            let s = self.at.read().unwrap().sched.clone();
            match s.take(self.id, sock, stop) {
                Err(e) if e == crate::sched::MOVED => std::thread::sleep(Duration::from_micros(100)),
                r => return r,
            }
        }
    }

    /// Programs of any core that hold memory buffers of their own.
    fn with_mem(&self) -> Arc<std::sync::atomic::AtomicUsize> {
        self.at.read().unwrap().sched.with_mem.clone()
    }
    fn others_have_mem(&self) -> bool {
        self.with_mem().load(Ordering::Acquire) > 0
    }

    /// `lim` with its domain now (it holds a context: it keeps that domain meanwhile).
    fn limits(&self, lim: Limits) -> Limits {
        Limits { dom: self.sched(|s, id| s.dom(id)).unwrap_or(0), ..lim }
    }

    /// Its programs are loaded (it still holds a context).
    fn loaded<'a>(self: &Arc<Self>, progs: impl Iterator<Item = &'a Program>) {
        let isolated = self.sched(|s, _| s.isolation()) != crate::sched::Isolation::Off;
        let wpu = self.wpu();
        let mut all = self.progs.lock().unwrap();
        for p in progs {
            if isolated {
                let _ = p.group().iso.set((self.id, Arc::new(SchedTurn(Arc::downgrade(self)))));
            }
            // (it is there: `p` holds it)
            let code = p.code().filter(|(k, n)| wpu.hold_code(k, *n).is_ok());
            all.push(Unit { group: p.group().clone(), code });
        }
    }

    /// It no longer uses the code of `progs` on `wpu`.
    fn drop_code(progs: &[Unit], wpu: &Wpu) {
        for (k, n) in progs.iter().filter_map(|p| p.code.as_ref()) {
            wpu.drop_code(k, *n);
        }
    }

    /// To core `to`, once every context of it is given back; false: it stays.
    fn move_to(&self, to: &Core) -> bool {
        let from = self.at.read().unwrap().clone();
        // its code first: without room for that it stays
        let progs = self.progs.lock().unwrap();
        for (i, p) in progs.iter().enumerate() {
            if let Some(Err(e)) = p.code.as_ref().map(|(k, n)| to.wpu.hold_code(k, *n)) {
                eprintln!("wpu-mgrd: p{}: does not move: {e}", self.id);
                Home::drop_code(&progs[..i], &to.wpu);
                return false;
            }
        }
        // (not loaded yet: it moves only if it waits for its first context)
        let wait = if progs.is_empty() { Duration::from_millis(5) } else { move_wait() };
        let t0 = std::time::Instant::now();
        from.sched.leave_for(self.id, true);
        loop {
            {
                // (the groups first: a thread asks its scheduler with its group locked)
                let mut still: Vec<_> = progs.iter().map(|p| p.group.lock()).collect();
                let mut at = self.at.write().unwrap();
                match from.sched.take_out(self.id) {
                    Ok(None) => {                    // it ended
                        Home::drop_code(&progs, &to.wpu);
                        return false;
                    }
                    Ok(Some(m)) => {
                        // what it stored is in DDR, and no line of its memory from an
                        // earlier stay in the caches it comes to
                        from.wpu.drain();
                        to.wpu.flush_caches();
                        for (p, st) in progs.iter().zip(&mut still) {
                            p.group.move_to(st, &to.wpu);
                        }
                        to.sched.put_in(self.id, m);
                        *at = to.clone();
                        drop(at);
                        Home::drop_code(&progs, &from.wpu);
                        return true;
                    }
                    Err(()) => {}
                }
            }
            if t0.elapsed() > wait {
                from.sched.leave_for(self.id, false);
                Home::drop_code(&progs, &to.wpu);
                if !progs.is_empty() {
                    eprintln!("wpu-mgrd: p{}: did not give its contexts back: it stays on core {}", self.id, from.wpu.core);
                }
                return false;
            }
            std::thread::sleep(Duration::from_micros(200));
        }
    }
}

impl Cores {
    /// The core for a new program of `user`: of those that can run it the one with the fewest
    /// programs, the first of equals. Registers it there. By user: one with room, then
    /// the one with the fewest programs of this user, so that they run side by side in
    /// their slots.
    fn place(&self, float_unit: bool, user: u64) -> Option<Arc<Home>> {
        let mut homes = self.homes.lock().unwrap();                 // (count and register as one)
        let c = self.all.iter().filter(|c| c.wpu.float_unit || !float_unit).min_by_key(|c| {
            let s = &c.sched;
            let own = if self.by_user { (!s.room(), s.count_of(user)) } else { (false, 0) };
            (own, s.count())
        })?;
        let h = Arc::new(Home { id: c.sched.register(user), float_unit, at: std::sync::RwLock::new(c.clone()),
                                progs: Default::default(), moved_at: Default::default() });
        homes.retain(|h| h.strong_count() > 0);
        homes.push(Arc::downgrade(&h));
        Some(h)
    }

    /// Program `h` ended.
    fn leave(&self, h: &Home) {
        // the notify filter holds only live programs' waits: with none live, it is empty
        // (both held: it does not move meanwhile)
        let mut progs = h.progs.lock().unwrap();
        let at = h.at.read().unwrap();
        Home::drop_code(&progs, &at.wpu);
        progs.clear();
        at.sched.leave(h.id, || {
            let n = at.wpu.kw_in_use();
            if n > 0 {
                eprintln!("wpu-mgrd: notify filter: {n} entries left with no program live");
            }
        });
        drop(at);
        *self.left.lock().unwrap() = true;
        self.cv.notify_all();
    }

    /// Runs for good, on a thread of its own: while one core has at least two programs
    /// more than another with room, a program of it moves there. (So a program alone on its core
    /// never moves, and none moves back for the same reason.)
    fn balance(&self) {
        // WPU_MOVE_EVERY=N (tests): move each program after so many slots, needed or not
        if let Some(n) = std::env::var("WPU_MOVE_EVERY").ok().and_then(|v| v.parse::<u64>().ok()) {
            for k in 0.. {
                std::thread::sleep(Duration::from_millis(20));
                let from = &self.all[k % self.all.len()];
                let Some(to) = self.all.iter().find(|c| c.wpu.core != from.wpu.core && c.sched.room()) else { continue };
                let ids: Vec<Arc<Home>> = self.homes.lock().unwrap().iter().filter_map(|h| h.upgrade()).collect();
                for h in ids.iter().filter(|h| to.wpu.float_unit || !h.float_unit) {
                    let had = from.sched.turns_ended(h.id).unwrap_or(0);
                    if had >= h.moved_at.load(Ordering::Relaxed) + n && h.move_to(to) {
                        h.moved_at.store(had, Ordering::Relaxed);
                        eprintln!("wpu-mgrd: p{}: moved from core {} to {}", h.id, from.wpu.core, to.wpu.core);
                        break;
                    }
                }
            }
        }
        const AGAIN: Duration = Duration::from_millis(100);
        let mut again = AGAIN;
        loop {
            let mut left = self.left.lock().unwrap();
            while !*left {
                left = self.cv.wait(left).unwrap();
            }
            *left = false;
            drop(left);
            while self.move_one() {
                again = AGAIN;
            }
            // One that could not move now (it is being loaded, or stopped) may do so later:
            // ever more rarely, as it gets no context while it is waited for.
            if self.uneven().is_some() {
                std::thread::sleep(again);
                again = (2 * again).min(Duration::from_secs(20));
                *self.left.lock().unwrap() = true;
            } else {
                again = AGAIN;
            }
        }
    }

    /// A core with at least two programs more than another that has room, that one, and
    /// whose program should move (None: anyone's).
    fn uneven(&self) -> Option<(&Core, &Core, Option<u64>)> {
        let n = |c: &Core| c.sched.count();
        if self.by_user {
            // first the user with at least two programs more on one core than on another
            let mut users: Vec<u64> = self.all.iter().flat_map(|c| c.sched.users()).collect();
            users.sort_unstable();
            users.dedup();
            for u in users {
                if let Some((from, to)) = self.apart(|c| c.sched.count_of(u)) {
                    return Some((from, to, Some(u)));
                }
            }
            // then one who has more of them on the fuller core: that makes no user's worse
            let (from, to) = self.apart(n)?;
            let u = from.sched.users().into_iter().find(|&u| from.sched.count_of(u) > to.sched.count_of(u))?;
            return Some((from, to, Some(u)));
        }
        self.apart(n).map(|(from, to)| (from, to, None))
    }

    /// The core where `n` is largest and the one with room where it is smallest, if they
    /// are at least two apart.
    fn apart(&self, n: impl Fn(&Core) -> usize) -> Option<(&Core, &Core)> {
        let from = self.all.iter().max_by_key(|c| n(c))?;
        let to = self.all.iter().filter(|c| c.sched.room()).min_by_key(|c| n(c))?;
        (n(from) >= n(to) + 2).then_some((from, to))
    }

    fn move_one(&self) -> bool {
        self.uneven().is_some_and(|(from, to, user)| self.move_from(from, to, user))
    }

    fn move_from(&self, from: &Core, to: &Core, user: Option<u64>) -> bool {
        let Some(id) = from.sched.spare(user) else { return false };
        let home = self.homes.lock().unwrap().iter().filter_map(|h| h.upgrade()).find(|h| h.id == id);
        let Some(home) = home.filter(|h| to.wpu.float_unit || !h.float_unit) else { return false };
        let t0 = std::time::Instant::now();
        let moved = home.move_to(to);
        if moved {
            eprintln!("wpu-mgrd: p{id}: moved from core {} to {} in {:.1} ms", from.wpu.core, to.wpu.core,
                      t0.elapsed().as_secs_f64() * 1e3);
        }
        moved
    }
}

pub fn main(wpus: Vec<Arc<Wpu>>, mut a: Vec<String>) -> Result<u8, String> {
    let wpu = wpus[0].clone();               // (the cores are alike but for the float unit)
    let ncores = wpus.len() as u32;
    let mut path = SOCKET.to_string();
    let mut uio = Some("fabric".to_string());
    let mut spin_us = 100u64;
    let mut nctx = wpu.nctx;
    let mut alive: Option<u32> = None;
    let mut user = Some(USER.to_string());
    let mut iso = crate::sched::Isolation::Hw;   // the default (D-089): the core's slots
    let mut by_user = false;
    let mut slot_pad = slot_pad_min();
    let mut slot_len: Option<u32> = None;
    while let Some(f) = a.first().cloned() {
        a.remove(0);
        let mut val = || if a.is_empty() { Err(format!("{f} needs a value")) } else { Ok(a.remove(0)) };
        match f.as_str() {
            "--socket" => path = val()?,
            "--spin-us" => spin_us = val()?.parse().map_err(|_| "--spin-us N")?,
            "--no-irq" => uio = None,
            "--contexts" => nctx = val()?.parse::<u32>().map_err(|_| "--contexts N")?.clamp(1, wpu.nctx),
            "--alive" => alive = Some(val()?.parse::<u32>().map_err(|_| "--alive N")?.max(1)),
            "--user" => user = Some(val()?).filter(|u| u != "-"),
            "--isolate" => (iso, by_user) = match val()?.as_str() {
                "off" => (crate::sched::Isolation::Off, false),
                "turns" => (crate::sched::Isolation::Turns, false),
                "slots" => (crate::sched::Isolation::Hw, false),
                "users" => (crate::sched::Isolation::Hw, true),
                "soft-slots" => (crate::sched::Isolation::Slots, false),
                _ => return Err("--isolate slots|users|turns|soft-slots|off".into()),
            },
            "--slot-pad" => slot_pad = val()?.parse::<u32>().map_err(|_| "--slot-pad CYCLES")?.max(slot_pad_min()),
            "--slot-len" => slot_len = Some(val()?.parse::<u32>().map_err(|_| "--slot-len CYCLES")?.max(1000)),
            _ => return Err(format!("daemon: unknown option {f}")),
        }
    }
    if let Some(name) = &uio {
        let ts = wpus.iter().map(|w| w.t.clone()).collect();
        for (w, irq) in wpus.iter().zip(crate::irq::Irq::start(ts, name, Duration::from_micros(spin_us))?) {
            let _ = w.irq.set(irq);
        }
    }
    if let Some(d) = std::path::Path::new(&path).parent() {
        std::fs::create_dir_all(d).map_err(|e| format!("{}: {e}", d.display()))?;
    }
    let _ = std::fs::remove_file(&path);
    let l = UnixListener::bind(&path).map_err(|e| format!("{path}: {e}"))?;
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o666)).map_err(|e| e.to_string())?;
    }
    // everything that needs root is open (the register window, the zocl device, the
    // interrupt, the socket): from here on the daemon runs as an unprivileged user
    if std::env::var_os("WPU_PROFILE").is_some() {
        // the cost of one register access (uncached, through the AXI-Lite port)
        let t = std::time::Instant::now();
        for _ in 0..10_000 {
            std::hint::black_box(wpu.t.read(crate::regs::REG | crate::regs::g::CYC_LO));
        }
        let rd = t.elapsed().as_nanos() as f64 / 10_000.0;
        let t = std::time::Instant::now();
        for _ in 0..10_000 {
            wpu.t.write(crate::regs::REG | crate::regs::g::IRQ_PEND, 0);
        }
        let wr = t.elapsed().as_nanos() as f64 / 10_000.0;
        eprintln!("wpu-mgrd: profile: a register read takes {rd:.0} ns, a write {wr:.0} ns");
    }
    let ran_as = match &user {
        Some(u) => drop_root(u)?,
        None => None,
    };
    // live programs on a core: twice its contexts by default (the rest are swapped out, D-072)
    let mut alive = alive.unwrap_or(2 * nctx);
    if by_user {
        // (a round has 16 slots, and in the worst case a slot for each program of any core)
        alive = alive.min((crate::step::ROUND as u32 / ncores).max(1));
    }
    let all = alive * ncores;
    // a program's memory, unless it asks (--pages): an equal share of what is there
    // for every live program. Carved: the window's linear-memory pool. Buffers of
    // their own (D-070) come from the pinned CMA, the window, less the code area and
    // a spare for other drivers and fragmentation; but other drivers hold some, and
    // CmaFree does not say how much: the kernel lends free CMA to the page cache,
    // which an allocation moves out again (after hours up CmaFree said half). So
    // the live programs' buffers are allocated once, and the share is what fit
    let (win, mem_pool) = (wpu.t.ddr_window().1, wpu.caps[5] as u64);
    let avail = if wpu.t.code_area().is_some() {
        let code = 1u64 << wpu.g(crate::regs::g::CODE_MAX).max(1).ilog2();
        let target = (win.saturating_sub(ncores as u64 * code).saturating_sub(16 << 20) / all as u64) & !0xFFFF;
        let t0 = std::time::Instant::now();
        let mut got = Vec::new();
        while got.len() < all as usize && target > 0 {
            match wpu.t.alloc_mem(target, false) {
                Some(Ok(off)) => got.push(off),
                _ => break,
            }
        }
        for &o in &got {
            wpu.t.free_mem(o);
        }
        eprintln!("wpu-mgrd: memory: {} of {all} buffers of {} pages fit ({} ms; CmaFree now {} MiB)", got.len(),
                  target >> 16, t0.elapsed().as_millis(), cma_free().unwrap_or(0) >> 20);
        got.len() as u64 * target / ncores as u64
    } else {
        // the images of programs swapped out (VERSION 12) come out of the same pool:
        // set them aside first, or the last program's share would not fit
        wpus.iter().map(|w| mem_pool - w.reserve_images(alive)).min().unwrap()
    };
    let share = ((avail / alive as u64 / 65536) as u32).clamp(1, 65536);
    notify_ready();
    // the core's slots (VERSION 11): SLICE each, the switch in the last `slot_pad`
    // cycles; nobody's until a program is live
    let slot_len = slot_len.unwrap_or((crate::wpu::SLICE.as_nanos() / 10) as u32);
    if iso == crate::sched::Isolation::Hw && slot_len < 2 * slot_pad {
        return Err(format!("--slot-len {slot_len}: a slot needs twice its pad ({slot_pad} cycles) at least"));
    }
    let with_mem: Arc<std::sync::atomic::AtomicUsize> = Default::default();
    let mut cores = Vec::new();
    if iso == crate::sched::Isolation::Hw {
        for wpu in &wpus {
            wpu.slots_on(slot_len, slot_pad, &[]);
            wpu.t.slotted();
        }
    }
    let step = if by_user {
        Some(crate::step::InStep::new(wpus.iter().map(|w| w.clone() as Arc<dyn crate::step::Slots>).collect(), slot_len)?)
    } else {
        None
    };
    for (k, wpu) in wpus.iter().enumerate() {
        let hw: Option<Arc<dyn crate::sched::HwSlots>> = match &step {
            _ if iso != crate::sched::Isolation::Hw => None,
            Some(s) => Some(Arc::new(crate::step::Member(s.clone(), k))),
            None => Some(Arc::new(CoreSlots(wpu.clone()))),
        };
        let sched = scheduler(wpu, nctx, alive as usize, iso, hw.map(|h| (h, slot_len as u64, slot_pad as u64)))
            .of_core(wpu.core as u64, ncores as u64, with_mem.clone());
        cores.push(Core { wpu: wpu.clone(), sched: start_clock(sched, iso)? });
    }
    let one_pool = cores.iter().all(|c| c.wpu.t.shares_mem(&*wpu.t));
    let cores = Arc::new(Cores { all: cores, homes: Default::default(), left: Default::default(),
                                 cv: Default::default(), by_user });
    // programs move between cores that see the same buffers (D-070), with the core's slots
    if ncores > 1 && one_pool && iso == crate::sched::Isolation::Hw && std::env::var_os("WPU_NO_MOVES").is_none() {
        let c = cores.clone();
        std::thread::Builder::new().name("balance".into()).spawn(move || c.balance())
            .map_err(|e| format!("start the balancing thread: {e}"))?;
    }
    eprintln!("wpu-mgrd: {}{nctx} contexts, {alive} live programs, {share} pages (64 KiB) of memory each by default, \
               {} memory, socket {path}, {}, {}{}",
              if ncores > 1 { format!("{ncores} cores, on each: ") } else { String::new() },
              if wpu.t.code_area().is_some() { "own buffer per program (dma-buf)" } else { "carved" },
              if wpu.irq.get().is_some() { format!("stop interrupt (spin {spin_us} us)") } else { "polling".into() },
              match &ran_as { Some(u) => format!("running as {u}"), None => format!("uid {}", unsafe { libc::geteuid() }) },
              match iso {
                  crate::sched::Isolation::Off => "",
                  crate::sched::Isolation::Turns => ", programs isolated in turns",
                  crate::sched::Isolation::Slots => ", programs isolated in fixed slots (the manager's)",
                  crate::sched::Isolation::Hw if by_user => ", programs isolated in the core's slots, one user's at a time on all cores",
                  crate::sched::Isolation::Hw => ", programs isolated in the core's slots",
              });
    if iso == crate::sched::Isolation::Hw {
        eprintln!("wpu-mgrd: slots of {slot_len} cycles, the switch in the last {slot_pad}");
    }
    for c in l.incoming() {
        let Ok(s) = c else { continue };
        let cores = cores.clone();
        std::thread::spawn(move || {
            let who = peer(&s);
            if let Err(e) = serve_client(&cores, s, &who, share) {
                eprintln!("wpu-mgrd: {who}: {e}");
            }
        });
    }
    Ok(0)
}

/// The scheduler of a core's contexts; `hw`: the core's slots, their length and pad, if
/// programs are isolated by them.
fn scheduler(wpu: &Arc<Wpu>, nctx: u32, alive: usize, iso: crate::sched::Isolation,
             hw: Option<(Arc<dyn crate::sched::HwSlots>, u64, u64)>) -> Sched {
    let (w, w2) = (wpu.clone(), wpu.clone());
    let sched = Sched::new(nctx, alive, Box::new(move |c| w.poke(c)), iso,
                           Box::new(move |id| {
                               w2.flush_caches();
                               w2.kw_show(id);
                           }));
    match hw {
        Some((hw, len, pad)) => sched.with_hw(hw, len, pad),
        None => sched,
    }
}

/// Start the thread that `sched`'s kind of isolation needs.
fn start_clock(sched: Sched, iso: crate::sched::Isolation) -> Result<Arc<Sched>, String> {
    let sched = Arc::new(sched);
    let s = sched.clone();
    let clock: Box<dyn FnOnce() + Send> = match iso {
        // the gates open and shut with the core's slots (D-091)
        crate::sched::Isolation::Hw => Box::new(move || s.clock_hw()),
        // turns end and start on time though no thread waits for a context (D-091)
        crate::sched::Isolation::Slots => Box::new(move || s.clock()),
        _ => return Ok(sched),
    };
    std::thread::Builder::new().name("slots".into()).spawn(clock).map_err(|e| format!("start the slot clock: {e}"))?;
    Ok(sched)
}

/// Tell systemd the socket is up (Type=notify), if it started us.
fn notify_ready() {
    let Some(p) = std::env::var_os("NOTIFY_SOCKET") else { return };
    let p = p.to_string_lossy().to_string();
    let sock = match std::os::unix::net::UnixDatagram::unbound() {
        Ok(s) => s,
        Err(_) => return,
    };
    let r = if let Some(abs) = p.strip_prefix('@') {
        use std::os::linux::net::SocketAddrExt;
        std::os::unix::net::SocketAddr::from_abstract_name(abs.as_bytes())
            .and_then(|a| sock.send_to_addr(b"READY=1", &a))
    } else {
        sock.send_to(b"READY=1", &p)
    };
    if let Err(e) = r {
        eprintln!("wpu-mgrd: notify systemd: {e}");
    }
}

fn peer(s: &UnixStream) -> String {
    let c = peer_cred(s);
    format!("pid {} uid {}", c.pid, c.uid)
}

/// The client's process and user as the kernel knows them. If it does not say: nobody
/// (uid -1), who is no user's equal.
fn peer_cred(s: &UnixStream) -> libc::ucred {
    let mut c = libc::ucred { pid: 0, uid: u32::MAX, gid: u32::MAX };
    let mut n = size_of::<libc::ucred>() as libc::socklen_t;
    unsafe {
        libc::getsockopt(s.as_raw_fd(), libc::SOL_SOCKET, libc::SO_PEERCRED, &mut c as *mut _ as *mut _, &mut n);
    }
    c
}

/// Whose program a client brings (`--isolate users`): its Linux user, which it cannot
/// choose. WPU_EACH_A_USER (tests, set for the daemon): every program is a user of its own.
fn user_of(s: &UnixStream) -> u64 {
    static N: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1 << 32);
    static EACH: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    match peer_cred(s).uid {
        u if u != u32::MAX && !*EACH.get_or_init(|| std::env::var_os("WPU_EACH_A_USER").is_some()) => u as u64,
        _ => N.fetch_add(1, Ordering::Relaxed),
    }
}

/// A reply's status, besides 0 (started) and 1 (refused, the message says why): the
/// program has float instructions, and the core no float unit (D-107).
pub const NO_FLOAT_UNIT: u32 = 2;

fn reply(s: &UnixStream, status: u32, ctx: u32, msg: &str, fds: &[RawFd]) -> Result<(), String> {
    let mut o = Vec::new();
    for v in [status, ctx, msg.len() as u32] {
        o.extend_from_slice(&v.to_le_bytes());
    }
    o.extend_from_slice(msg.as_bytes());
    send_fds(s, &o, fds).map_err(|e| format!("reply: {e}"))
}

fn serve_client(cores: &Cores, mut s: UnixStream, who: &str, share: u32) -> Result<(), String> {
    s.set_read_timeout(Some(Duration::from_secs(10))).ok();
    let mut h = [0u8; 20];
    s.read_exact(&mut h).map_err(|e| format!("request: {e}"))?;
    let u = |i: usize| u32::from_le_bytes(h[4 * i..4 * i + 4].try_into().unwrap());
    if &h[..4] != b"WPUR" || u(1) != VERSION {
        return reply(&s, 1, 0, "not a wpu-run request of this version", &[]);
    }
    let (max_pages, threads, len) = (u(2), (u(3) & 0xFF) as usize, u(4) as usize);
    if len > MAX_IMAGE {
        return reply(&s, 1, 0, &format!("image larger than {MAX_IMAGE} bytes"), &[]);
    }
    let mut b = vec![0u8; len];
    s.read_exact(&mut b).map_err(|e| format!("image: {e}"))?;
    s.set_read_timeout(None).ok();
    let img = match Loaded::parse(&b) {
        Ok(i) => i,
        Err(e) => return reply(&s, 1, 0, &format!("image: {e}"), &[]),
    };
    drop(b);
    let Some(home) = cores.place(img.needs_float_unit(), user_of(&s)) else {
        return reply(&s, NO_FLOAT_UNIT, 0, "needs a core with the float unit", &[]);
    };
    let on = format!("{who} p{} core {}", home.id, home.wpu().core);
    let who = if cores.all.len() > 1 { on.as_str() } else { who };
    let sock = s.as_raw_fd();
    // the thread's name: the program (top -H, ps -T; its threads are p<id>.<slot>)
    if let Ok(n) = std::ffi::CString::new(format!("p{}", home.id)) {
        unsafe { libc::prctl(libc::PR_SET_NAME, n.as_ptr()) };
    }
    crate::mark::mark(crate::mark::M::Prog, home.id,
                      who.strip_prefix("pid ").and_then(|w| w.split(' ').next()).and_then(|p| p.parse().ok()).unwrap_or(0));
    let ctx = match home.take(Some(sock), &|| false) {
        Ok(Some(c)) => c,
        Ok(None) => {
            cores.leave(&home);
            return Ok(());
        }
        Err(e) => {
            cores.leave(&home);
            return reply(&s, 1, 0, &e, &[]);
        }
    };
    let threads = if threads == 0 { MAX_THREADS } else { threads.min(MAX_THREADS) };
    let pages = if max_pages > 0 { max_pages } else { share };
    let (r, held) = match img {
        Loaded::One(img) => run(&home, *img, ctx, pages, threads, &mut s, who),
        Loaded::Many(c) => run_comp(&home, c, ctx, pages, &mut s, who),
    };
    if let Some(c) = held {
        home.sched(|s, id| s.give_back(id, c));
    }
    cores.leave(&home);
    r
}

/// What a client sends: a program, or a composition.
enum Loaded {
    One(Box<Image>),
    Many(Composition),
}

impl Loaded {
    fn parse(b: &[u8]) -> Result<Loaded, String> {
        if b.starts_with(compose::MAGIC) {
            return Composition::parse(b).map(Loaded::Many);
        }
        Image::parse(b).map(|i| Loaded::One(Box::new(i)))
    }

    fn needs_float_unit(&self) -> bool {
        match self {
            Loaded::One(i) => i.needs_float_unit(),
            Loaded::Many(c) => c.progs.iter().any(|p| p.img.needs_float_unit()),
        }
    }
}

/// Run a composition (D-098): its programs loaded one after another, each into a
/// context, all of them one program to the scheduler.
#[allow(clippy::too_many_arguments)]
fn run_comp(home: &Arc<Home>, c: Composition, ctx: u32, pages: u32,
            s: &mut UnixStream, who: &str) -> (Result<(), String>, Option<u32>) {
    let n = c.progs.len();
    let lim = Limits { max_pages: (pages / n as u32).clamp(1, 65536), ..Limits::default() };
    let grants: Vec<Vec<u32>> = (0..n).map(|i| c.grants(i)).collect();
    let (start, task) = (c.start, c.task.is_some());
    let direct: Vec<Vec<Direct>> = (0..n).map(|i| c.direct(i)).collect();
    // the core makes them itself (D-105), but in a WASI 0.3 program, whose calls are tasks
    // (WPU_GATES=0: none, to compare)
    let by_core = gates_on() && !task;
    let imgs: Vec<Arc<Image>> = c.progs.into_iter().map(|p| Arc::new(p.img)).collect();
    let (t0, mut held, mut said) = (std::time::Instant::now(), Some(ctx), false);
    // each program loaded in `held`, then swapped out: a composition holds one context
    // while it waits for another only if it can give it back
    let progs = loop {
        let mut progs: Vec<Program> = Vec::new();
        let mut bad = None;
        for ((img, g), d) in imgs.iter().zip(&grants).zip(&direct) {
            let Some(c) = held else { break };
            let d: Vec<Direct> = d.iter().filter(|d| by_core && d.import < MAX_GATES).copied().collect();
            let lim = Limits { dom: home.limits(lim).dom, gates: d.iter().map(|d| d.import + 1).max().unwrap_or(0), ..lim };
            let made = gates(&mut progs, &d).and_then(|gates| {
                let mut p = Program::new_arc(home.wpu(), img.clone(), c, g, lim)?;
                p.set_gates(&gates);
                p.park().map(|_| p)
            });
            match made {
                Ok(p) => progs.push(p),
                Err(e) => {
                    bad = Some(e);
                    break;
                }
            }
        }
        match bad {
            None => break progs,
            // no buffer for a memory now (D-070): every one of its own goes back first
            Some(e) if e.contains(crate::wpu::NO_BUFFER)
                && (home.others_have_mem() || t0.elapsed() < MEM_GRACE) => {
                drop(progs);
                if !said {
                    eprintln!("wpu-mgrd: {who}: waiting for memory ({e})");
                    said = true;
                }
                if let Some(c) = held.take() {
                    home.sched(|s, id| s.give_back(id, c));
                }
                std::thread::sleep(Duration::from_millis(100));
                match home.take(Some(s.as_raw_fd()), &|| false) {
                    Ok(Some(c)) => held = Some(c),
                    Ok(None) => return (Err("the client left while waiting for memory".into()), None),
                    Err(e) => return (Err(e), None),
                }
            }
            Some(e) => {
                drop(progs);
                return (reply(s, 1, ctx, &e, &[]), held);
            }
        }
    };
    home.loaded(progs.iter());
    let own = progs.iter().any(|p| p.own_mem().is_some());
    if own {
        home.with_mem().fetch_add(1, Ordering::AcqRel);
    }
    if let Some(c) = held {
        home.sched(|s, id| s.give_back(id, c));
    }
    let r = run_comp_in(home, progs, direct, (start, task), lim, s, who);
    if own {
        home.with_mem().fetch_sub(1, Ordering::AcqRel);
    }
    (r, None)
}

fn gates_on() -> bool {
    std::env::var("WPU_GATES").map_or(true, |v| v != "0")
}

/// The gates of a program that calls `direct` of the programs before it (`progs`).
fn gates(progs: &mut [Program], direct: &[Direct]) -> Result<Vec<Gate>, String> {
    direct.iter().map(|d| {
        let p = progs.get_mut(d.prog).ok_or("a call to a program that is not there")?;
        let (entry, nargs) = p.img.func(d.func).map(|f| (f.0, f.1.params.len() as u32)).ok_or("no such function")?;
        Ok(Gate { import: d.import, entry, tag: p.give_tag()?, nargs, lends: d.lends })
    }).collect()
}

#[allow(clippy::too_many_arguments)]
fn run_comp_in(home: &Arc<Home>, progs: Vec<Program>, direct: Vec<Vec<Direct>>,
               (start, task): (usize, bool), lim: Limits,
               s: &mut UnixStream, who: &str) -> Result<(), String> {
    let (mb, mbfd) = Shared::create_n("wpu-mailbox", 1)?;
    let mbfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(mbfd) };
    if home.sched(|s, _| s.isolation()).gated() {
        let gate = crate::mbox::Gate::map(mbfd.as_raw_fd())?;
        home.sched(|s, id| s.set_gate(id, Box::new(move |open| gate.set(open))));
    }
    let wpu = home.wpu();
    // every program's memory for the client to map, or none (a program without a
    // memory needs none)
    let n = progs.len();
    let mems: Vec<_> = progs.iter().map(|p| p.own_mem().and_then(|o| wpu.t.export_mem(o))).collect();
    let mapped = mems.iter().zip(&progs).all(|(m, p)| m.is_some() || p.img.memory.is_none());
    let mut fds = vec![mbfd.as_raw_fd()];
    fds.extend(mems.iter().flatten().map(|f| f.as_raw_fd()));
    let flags: String = mems.iter().map(|m| if m.is_some() { '\x01' } else { '\0' }).collect();
    reply(s, 0, wpu.place(0), &flags, &fds)?;
    drop(mbfd);
    drop(mems);
    eprintln!("wpu-mgrd: {who}: started, a composition of {n} programs");
    let main = &progs[start];
    let g = main.group().clone();
    let prog = Arc::new(Prog { home: home.clone(), group: g.clone(), img: main.img.clone(),
                               grants: Vec::new(), lim, mb, nslots: 1, sock: s.as_raw_fd(), mapped,
                               pid: peer_pid(s.as_raw_fd()), who: who.to_string(), handles: Mutex::new(Vec::new()) });
    let mut host = CompHost::new(prog.host(0), progs, direct);
    let by_core = || wpu.t.read(REG | g::CALLS);
    let calls0 = by_core();
    let o = host.run(start, task);
    // (the core's count is of every program's: this one's if it ran alone)
    let by_core = if Arc::ptr_eq(&wpu, &home.wpu()) { by_core().wrapping_sub(calls0) } else { 0 };
    host.give_rest();
    let e = end_of(&o);
    g.finish(e.clone());
    prog.mb.post(mbox::QUIT);
    let (progs, calls) = host.finish();
    let mut f = Final { kind: e.kind, code: e.code, pc: e.pc, msg: e.msg, ..Final::default() };
    let mut swaps = 0;
    for p in &progs {
        if let Some(r) = p.prof_report() {
            eprintln!("wpu-mgrd: {who}: {r}");
        }
        p.group().account(p);
        let st = p.group().lock();
        f.retired += st.retired;
        f.host_calls += st.host_calls;
        f.host_ns += st.host_ns;
        swaps += st.swaps;
    }
    drop(progs);
    eprintln!("wpu-mgrd: {who}: ended: kind {} code {} {}; {} instructions, {} host calls, {calls} calls between \
               programs, {by_core} made by the core, {swaps} swaps, {} turns ended", f.kind, f.code, f.msg, f.retired, f.host_calls,
              home.sched(|s, id| s.turns_of(id)));
    let _ = s.write_all(&f.encode());
    prog.mb.unmap(1);
    Ok(())
}

/// Run one client's program from context `ctx`; also returns the context it holds at
/// the end (another one, or none, if it was swapped, D-072).
/// A program's turns, for its host calls (isolation, D-089).
struct SchedTurn(std::sync::Weak<Home>);

impl SchedTurn {
    fn ask<R>(&self, over: R, f: impl FnOnce(&Sched, u64) -> R) -> R {
        self.0.upgrade().map_or(over, |h| h.sched(f))
    }
}

impl crate::wpu::Turn for SchedTurn {
    fn elsewhere(&self) -> bool {
        self.ask(true, |s, id| s.elsewhere(id))
    }
    fn defer_flush(&self) -> bool {
        self.ask(false, |s, id| s.defer_flush(id))
    }
    fn dom(&self) -> Option<u8> {
        self.ask(None, |s, id| s.dom(id))
    }
}

/// The switch's bound beyond the longest instruction (VERSION 11, core.md §3): both
/// caches' walks (1,027 cycles), the write buffer, a miss and one host access; the
/// longest measured in simulation was 1,864 (the first, with the host's writes
/// buffered).
const SWITCH_REST: u32 = 4096;

/// The pad a slot needs so that no slot starts late: the longest instruction is a
/// call zeroing its locals, one a cycle, up to the context's stack limit; then the
/// rest. `--slot-pad` may raise it, not lower it.
fn slot_pad_min() -> u32 {
    Limits::default().stack_slots + SWITCH_REST
}

/// The core's slots (VERSION 11) for the scheduler.
struct CoreSlots(Arc<Wpu>);

impl crate::sched::HwSlots for CoreSlots {
    fn sched(&self, progs: &[(u8, u64)]) {
        // each live program keeps up to its share of the notify filter
        self.0.kw_share(progs.len());
        self.0.slots_sched(&progs.iter().map(|p| p.0).collect::<Vec<_>>());
    }
    fn now(&self) -> (u8, bool, u64, u64) {
        self.0.slot_now()
    }
}

impl crate::step::Slots for Wpu {
    fn set_len(&self, len: u32) {
        self.slots_len(len);
    }
    fn set_n(&self, n: usize) {
        self.slots_n(n as u32);
    }
    fn set_table(&self, t: &[u8; crate::step::ROUND]) {
        self.slots_table(t);
    }
    fn look(&self) -> crate::step::Look {
        self.slot_look()
    }
    fn live(&self, live: usize) {
        self.kw_share(live);
    }
}

#[allow(clippy::too_many_arguments)]
fn run(home: &Arc<Home>, img: Image, ctx: u32, max_pages: u32, threads: usize,
       s: &mut UnixStream, who: &str) -> (Result<(), String>, Option<u32>) {
    let lim = Limits { max_pages: max_pages.min(65536), ..Limits::default() };
    let mut grants: Vec<u32> = Wasi::imports_of(&img).iter().map(|x| x.0).collect();
    // threads (R2): thread-spawn is the daemon's own
    let threaded = crate::wpu::spawn_import(&img).filter(|_| img.export_func(THREAD_START).is_some());
    grants.extend(threaded);
    let (img, t0, mut ctx, mut said) = (Arc::new(img), std::time::Instant::now(), ctx, false);
    let mut p = loop {
        match Program::new_arc(home.wpu(), img.clone(), ctx, &grants, home.limits(lim)) {
            Ok(p) => break p,
            // no buffer for its memory now (D-070: CMA is short): while another
            // program holds one, or for a moment (a client that just exited), wait
            // without the context, then try again
            Err(e) if e.contains(crate::wpu::NO_BUFFER)
                && (home.others_have_mem() || t0.elapsed() < MEM_GRACE) => {
                if !said {
                    eprintln!("wpu-mgrd: {who}: waiting for memory ({e})");
                    said = true;
                }
                home.sched(|s, id| s.give_back(id, ctx));
                std::thread::sleep(Duration::from_millis(100));
                match home.take(Some(s.as_raw_fd()), &|| false) {
                    Ok(Some(c)) => ctx = c,
                    Ok(None) => return (Err("the client left while waiting for memory".into()), None),
                    Err(e) => return (Err(e), None),
                }
            }
            Err(e) => return (reply(s, 1, ctx, &e, &[]), Some(ctx)),
        }
    };
    home.loaded(std::iter::once(&p));
    let wpu = home.wpu();
    let own = p.own_mem().is_some();
    crate::mark::mark(crate::mark::M::Buf, home.id, p.own_mem().unwrap_or(u64::MAX));
    if own {
        home.with_mem().fetch_add(1, Ordering::AcqRel);
    }
    let nslots = if threaded.is_some() { threads.max(1) } else { 1 };
    // the simulation keeps its stop waits short while a program with threads runs
    if threaded.is_some() {
        wpu.t.threaded(true);
    }
    let r = run_program(home, &mut p, s, who, grants, lim, nslots);
    if threaded.is_some() {
        wpu.t.threaded(false);
    }
    let held = (!p.is_parked()).then_some(p.ctx);
    drop(p); // releases the regions (and the context's registers, if it holds one)
    if own {
        home.with_mem().fetch_sub(1, Ordering::AcqRel);
    }
    (r, held)
}

#[allow(clippy::too_many_arguments)]
fn run_program(home: &Arc<Home>, p: &mut Program, s: &mut UnixStream, who: &str,
               grants: Vec<u32>, lim: Limits, nslots: usize) -> Result<(), String> {
    let ctx = p.ctx;
    let (mb, mbfd) = Shared::create_n("wpu-mailbox", nslots)?;
    let mbfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(mbfd) };
    // Slots: the client serves the program's host calls in its turns only (D-091)
    if home.sched(|s, _| s.isolation()).gated() {
        let gate = crate::mbox::Gate::map(mbfd.as_raw_fd())?;
        home.sched(|s, id| s.set_gate(id, Box::new(move |open| gate.set(open))));
    }
    // the program's memory, for the client to map (D-070): a buffer of its own, so
    // whatever the client keeps mapped is never another program's
    let wpu = home.wpu();
    let memfd = p.own_mem().and_then(|o| wpu.t.export_mem(o));
    let mut fds = vec![mbfd.as_raw_fd()];
    fds.extend(memfd.as_ref().map(|f| f.as_raw_fd()));
    reply(s, 0, wpu.place(ctx), "", &fds)?;
    let mapped = memfd.is_some();
    drop(mbfd);
    drop(memfd);
    eprintln!("wpu-mgrd: {who}: started in context {ctx}{}",
              if nslots > 1 { format!(", threads up to {nslots}") } else { String::new() });
    let pid = peer_pid(s.as_raw_fd());
    let prog = Arc::new(Prog { home: home.clone(), group: p.group().clone(), img: p.img.clone(),
                               grants, lim, mb, nslots, sock: s.as_raw_fd(), mapped, pid, who: who.to_string(),
                               handles: Mutex::new(Vec::new()) });
    let mut host = prog.host(0);
    let o = p.run_start(&mut host).and_then(|_| p.run_main(None, &mut host));
    drop(host);
    // `_start` returned or the program ended otherwise: every thread ends (within a
    // tick) before the main thread's memory goes
    let g = prog.group.clone();
    g.finish(end_of(&o));
    let t0 = std::time::Instant::now();
    g.wait_alone(&mut || {
        if t0.elapsed() > Duration::from_secs(5) {
            eprintln!("wpu-mgrd: {who}: still waiting for {} threads to end", g.live() - 1);
        }
    });
    for h in std::mem::take(&mut *prog.handles.lock().unwrap()) {
        let _ = h.join();
    }
    prog.mb.post(mbox::QUIT);
    if let Some(r) = p.prof_report() {
        eprintln!("wpu-mgrd: {who}: {r}");
    }
    g.account(p);
    let e = g.lock().end.clone().unwrap_or_else(|| end_of(&o));
    let st = g.lock();
    let f = Final { kind: e.kind, code: e.code, pc: e.pc, msg: e.msg, retired: st.retired, host_calls: st.host_calls,
                    host_ns: st.host_ns };
    let threads = if nslots > 1 {
        format!("; {} threads spawned, {} waits kept, {} woken by the host, {} timed out, {} grows, \
                 {} host calls through the port", st.spawned, st.kept_total, st.host_wakes, st.timeouts, st.grows,
                st.port_fallbacks)
    } else {
        String::new()
    };
    eprintln!("wpu-mgrd: {who}: ended: kind {} code {} {}; {} instructions, {} host calls, {} swaps, {} turns ended\
               {threads}", f.kind, f.code, f.msg, f.retired, f.host_calls, st.swaps, home.sched(|s, id| s.turns_of(id)));
    drop(st);
    let _ = s.write_all(&f.encode());
    prog.mb.unmap(nslots);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::proc_stopped;
    use std::time::Duration;

    #[test]
    fn stopped_and_continued() {
        let mut c = std::process::Command::new("sleep").arg("30").spawn().unwrap();
        let pid = c.id() as i32;
        let wait_for = |want: bool| {
            for _ in 0..200 {
                if proc_stopped(pid) == want {
                    return true;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            false
        };
        assert!(wait_for(false));
        unsafe { libc::kill(pid, libc::SIGSTOP) };
        assert!(wait_for(true));
        unsafe { libc::kill(pid, libc::SIGCONT) };
        assert!(wait_for(false));
        c.kill().unwrap();
        c.wait().unwrap();
        assert!(!proc_stopped(0) && !proc_stopped(-1));
    }
}
