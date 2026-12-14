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
//!   client: "WPUR" u32 version, u32 max_pages (0: an equal share of the pool), u32 flags, u32 len, image
//!   daemon: u32 status (0 ok), u32 ctx, u32 len, message  [+ the mailbox fd when ok]
//!   ... host calls through the mailbox ...
//!   daemon: u32 kind, u32 code, u32 pc, u32 len, u64 retired, u64 host_calls,
//!           u64 host_ns, message
//! A client that closes its socket ends its program (the daemon halts the context).

use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use crate::image::Image;
use crate::mbox::{self, Shared};
use crate::wasi::Wasi;
use crate::wpu::{Host, HostResult, Limits, Mem, Outcome, Program, Wpu};

pub const SOCKET: &str = "/run/wpu/wpu.sock";
pub const VERSION: u32 = 1;
pub const MAX_IMAGE: usize = 64 << 20;
/// programs waiting for a context, at most
const MAX_QUEUE: usize = 64;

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
/// Hardware contexts free to hand out, and the programs waiting for one.
struct Slots {
    free: Mutex<(Vec<bool>, usize)>, // (context free?, programs waiting)
    cv: Condvar,
}

/// A client's program: host calls go through its mailbox to the client.
struct ClientHost {
    mb: Shared,
    sock: RawFd,
    memops: u64,
    /// the client's pid (SO_PEERCRED; 0: unknown) and whether it was last seen stopped
    pid: i32,
    stopped: bool,
    who: String,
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

impl Host for ClientHost {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        let sock = self.sock;
        crate::broker::call(&self.mb, false, &mut self.memops, idx, args, mem, &|| !peer_gone(sock))
            .unwrap_or_else(|| HostResult::Fail("the program's process ended".into()))
    }
    fn cancelled(&mut self) -> bool {
        peer_gone(self.sock)
    }
    fn paused(&mut self) -> bool {
        let st = proc_stopped(self.pid);
        if st != self.stopped {
            self.stopped = st;
            eprintln!("wpu-mgrd: {}: {}", self.who, if st { "paused" } else { "continued" });
        }
        st
    }
}

pub fn main(wpu: Arc<Wpu>, mut a: Vec<String>) -> Result<u8, String> {
    let mut path = SOCKET.to_string();
    let mut uio = Some("fabric".to_string());
    let mut spin_us = 100u64;
    let mut nctx = wpu.nctx;
    while let Some(f) = a.first().cloned() {
        a.remove(0);
        let mut val = || if a.is_empty() { Err(format!("{f} needs a value")) } else { Ok(a.remove(0)) };
        match f.as_str() {
            "--socket" => path = val()?,
            "--spin-us" => spin_us = val()?.parse().map_err(|_| "--spin-us N")?,
            "--no-irq" => uio = None,
            "--contexts" => nctx = val()?.parse::<u32>().map_err(|_| "--contexts N")?.clamp(1, wpu.nctx),
            _ => return Err(format!("daemon: unknown option {f}")),
        }
    }
    if let Some(name) = &uio {
        let irq = crate::irq::Irq::start(wpu.t.clone(), name, Duration::from_micros(spin_us))?;
        let _ = wpu.irq.set(irq);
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
    // a program's memory, unless it asks (--pages): an equal share of the pool
    let share = (wpu.caps[5] / nctx / 65536).max(1);
    notify_ready();
    let slots = Arc::new(Slots { free: Mutex::new((vec![true; nctx as usize], 0)), cv: Condvar::new() });
    eprintln!("wpu-mgrd: {nctx} contexts, {share} pages (64 KiB) of memory each by default, socket {path}, {}",
              if wpu.irq.get().is_some() { format!("stop interrupt (spin {spin_us} us)") } else { "polling".into() });
    for c in l.incoming() {
        let Ok(s) = c else { continue };
        let (wpu, slots) = (wpu.clone(), slots.clone());
        std::thread::spawn(move || {
            let who = peer(&s);
            if let Err(e) = serve_client(&wpu, &slots, s, &who, share) {
                eprintln!("wpu-mgrd: {who}: {e}");
            }
        });
    }
    Ok(0)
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
    let mut c: libc::ucred = unsafe { std::mem::zeroed() };
    let mut n = size_of::<libc::ucred>() as libc::socklen_t;
    unsafe {
        libc::getsockopt(s.as_raw_fd(), libc::SOL_SOCKET, libc::SO_PEERCRED, &mut c as *mut _ as *mut _, &mut n);
    }
    format!("pid {} uid {}", c.pid, c.uid)
}

fn reply(s: &UnixStream, status: u32, ctx: u32, msg: &str, fds: &[RawFd]) -> Result<(), String> {
    let mut o = Vec::new();
    for v in [status, ctx, msg.len() as u32] {
        o.extend_from_slice(&v.to_le_bytes());
    }
    o.extend_from_slice(msg.as_bytes());
    send_fds(s, &o, fds).map_err(|e| format!("reply: {e}"))
}

/// Take a free context, waiting in the queue; None if the client left meanwhile.
fn take_context(slots: &Slots, sock: RawFd) -> Result<Option<u32>, String> {
    let mut g = slots.free.lock().unwrap();
    if g.1 >= MAX_QUEUE {
        return Err(format!("{MAX_QUEUE} programs are already waiting for a context"));
    }
    g.1 += 1;
    let r = loop {
        if let Some(c) = g.0.iter().position(|&f| f) {
            g.0[c] = false;
            break Some(c as u32);
        }
        g = slots.cv.wait_timeout(g, Duration::from_millis(100)).unwrap().0;
        if peer_gone(sock) {
            break None;
        }
    };
    g.1 -= 1;
    Ok(r)
}

fn give_back(slots: &Slots, ctx: u32) {
    slots.free.lock().unwrap().0[ctx as usize] = true;
    slots.cv.notify_all();
}

fn serve_client(wpu: &Arc<Wpu>, slots: &Slots, mut s: UnixStream, who: &str, share: u32)
                -> Result<(), String> {
    s.set_read_timeout(Some(Duration::from_secs(10))).ok();
    let mut h = [0u8; 20];
    s.read_exact(&mut h).map_err(|e| format!("request: {e}"))?;
    let u = |i: usize| u32::from_le_bytes(h[4 * i..4 * i + 4].try_into().unwrap());
    if &h[..4] != b"WPUR" || u(1) != VERSION {
        return reply(&s, 1, 0, "not a wpu-run request of this version", &[]);
    }
    let (max_pages, len) = (u(2), u(4) as usize);
    if len > MAX_IMAGE {
        return reply(&s, 1, 0, &format!("image larger than {MAX_IMAGE} bytes"), &[]);
    }
    let mut b = vec![0u8; len];
    s.read_exact(&mut b).map_err(|e| format!("image: {e}"))?;
    s.set_read_timeout(None).ok();
    let img = match Image::parse(&b) {
        Ok(i) => i,
        Err(e) => return reply(&s, 1, 0, &format!("image: {e}"), &[]),
    };
    drop(b);
    let sock = s.as_raw_fd();
    let ctx = match take_context(slots, sock) {
        Ok(Some(c)) => c,
        Ok(None) => return Ok(()),
        Err(e) => return reply(&s, 1, 0, &e, &[]),
    };
    let r = run(wpu, img, ctx, if max_pages > 0 { max_pages } else { share }, &mut s, who);
    give_back(slots, ctx);
    r
}

fn run(wpu: &Arc<Wpu>, img: Image, ctx: u32, max_pages: u32, s: &mut UnixStream, who: &str)
       -> Result<(), String> {
    let lim = Limits { max_pages: max_pages.min(65536), ..Limits::default() };
    let grants: Vec<u32> = Wasi::imports_of(&img).iter().map(|x| x.0).collect();
    let mut p = match Program::new(wpu.clone(), img, ctx, &grants, lim) {
        Ok(p) => p,
        Err(e) => return reply(s, 1, ctx, &e, &[]),
    };
    let (mb, mbfd) = Shared::create("wpu-mailbox")?;
    let mbfd = unsafe { std::os::fd::OwnedFd::from_raw_fd(mbfd) };
    reply(s, 0, ctx, "", &[mbfd.as_raw_fd()])?;
    drop(mbfd);
    eprintln!("wpu-mgrd: {who}: started in context {ctx}");
    let pid = peer_pid(s.as_raw_fd());
    let mut host = ClientHost { mb, sock: s.as_raw_fd(), memops: 0, pid, stopped: false, who: who.to_string() };
    let o = p.run_start(&mut host).and_then(|_| p.call_export("_start", &[], None, &mut host));
    host.mb.post(mbox::QUIT);
    let (kind, code, pc, msg) = match o {
        Ok(Outcome::Done(_)) => (K_DONE, 0, 0, String::new()),
        Ok(Outcome::Exit(c)) => (K_EXIT, c, 0, String::new()),
        Ok(Outcome::Trap { code, pc }) => (K_TRAP, code, pc, crate::regs::trap_name(code).to_string()),
        Ok(Outcome::Halted) | Ok(Outcome::Preempted) => (K_HALTED, 0, 0, "halted".into()),
        Err(e) => (K_ERROR, 0, 0, e),
    };
    let f = Final { kind, code, pc, msg, retired: p.retired(), host_calls: p.host_calls, host_ns: p.host_ns };
    eprintln!("wpu-mgrd: {who}: context {ctx} ended: kind {kind} code {code} {}; {} instructions, {} host calls",
              f.msg, f.retired, f.host_calls);
    let _ = s.write_all(&f.encode());
    unsafe { libc::munmap(host.mb.0 as *mut _, mbox::SIZE) };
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
