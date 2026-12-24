//! WASI preview 1 (wasi_snapshot_preview1), as sw/wpu/wasi.py has it: arguments,
//! environment, stdin/stdout/stderr, clocks, random bytes, sched_yield, poll_oneoff
//! on clocks, proc_exit; the file system is fs.rs's. WASI 0.2's functions (R3) are in
//! wasi2.rs, on the same state. Unknown functions are not granted: calling one traps
//! IMPORT_DENIED in hardware.

use std::collections::HashMap;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::image::Image;
use crate::guest::{Fault, GuestMem};
use crate::wasi2::Served;
use crate::wpu::{Host, HostResult, Mem, Results};

pub const MODULE: &str = "wasi_snapshot_preview1";

const SUCCESS: u64 = 0;
const EBADF: u64 = 8;
const EFAULT: u64 = 21;
const EINVAL: u64 = 28;
const ENOSYS: u64 = 52;
const ESPIPE: u64 = 70;
const ENOTCAPABLE: u64 = 76;
const FT_CHARACTER_DEVICE: u8 = 2;
const RIGHTS_ALL: u64 = (1 << 30) - 1;

pub const FUNCS: &[&str] = &[
    "args_sizes_get", "args_get", "environ_sizes_get", "environ_get", "fd_write", "fd_read",
    "fd_close", "fd_seek", "fd_tell", "fd_sync", "fd_fdstat_get", "fd_fdstat_set_flags",
    "fd_filestat_get", "fd_prestat_get", "fd_prestat_dir_name", "path_open", "path_filestat_get",
    "path_create_directory", "path_unlink_file", "path_remove_directory", "path_rename",
    "path_readlink", "fd_readdir", "clock_res_get", "clock_time_get", "random_get",
    "sched_yield", "poll_oneoff", "proc_exit", "proc_raise",
    // the file system (fs.rs, in workers)
    "fd_pread", "fd_pwrite", "fd_datasync", "fd_advise", "fd_allocate", "fd_fdstat_set_rights",
    "fd_filestat_set_size", "fd_filestat_set_times", "fd_renumber", "path_filestat_set_times",
    "path_link", "path_symlink",
];

pub type Sink = Box<dyn FnMut(&[u8]) + Send>;

/// WASI state of one program instance.
pub struct Wasi {
    pub args: Vec<Vec<u8>>,
    pub env: Vec<Vec<u8>>,
    pub stdin: Vec<u8>,
    stdin_pos: usize,
    /// read stdin live from this file descriptor instead (wpu-run, D-069): fd_read
    /// blocks until input comes, as it would in a native program
    pub stdin_fd: Option<i32>,
    pub stdout: Sink,
    pub stderr: Sink,
    /// realtime clock (ns); None: the system's
    pub clock: Option<u64>,
    /// random bytes; None: the system's
    pub random: Option<Box<dyn FnMut(usize) -> Vec<u8> + Send>>,
    /// host-call index -> function
    bound: HashMap<u32, &'static str>,
    /// preopened directories and open files (workers only; None: no file system)
    pub fs: Option<crate::fs::Fs>,
    pub calls: HashMap<&'static str, u64>,
    /// what WASI 0.2 programs have besides (R3)
    pub p2: crate::wasi2::State,
    start: Instant,
    /// poll_oneoff leaves its sleep in `nap` instead of sleeping (threads, R2: the
    /// caller sleeps without holding the Wasi others use)
    pub defer_sleep: bool,
    nap: Option<Duration>,
}

impl Wasi {
    pub fn new(args: Vec<String>, env: Vec<(String, String)>, stdin: Vec<u8>, stdout: Sink, stderr: Sink) -> Wasi {
        Wasi {
            args: args.into_iter().map(String::into_bytes).collect(),
            env: env.into_iter().map(|(k, v)| format!("{k}={v}").into_bytes()).collect(),
            stdin, stdin_pos: 0, stdin_fd: None, stdout, stderr, clock: None, random: None,
            bound: HashMap::new(), fs: None, calls: HashMap::new(), p2: Default::default(),
            start: Instant::now(),
            defer_sleep: false, nap: None,
        }
    }

    /// The sleep the last call left to its caller (`defer_sleep`).
    pub fn take_nap(&mut self) -> Option<Duration> {
        self.nap.take()
    }

    /// Host call `idx` with `args` reads stdin live (it may block): its descriptor.
    pub fn reads_stdin(&self, idx: u32, args: &[u64]) -> Option<i32> {
        (self.bound.get(&idx) == Some(&"fd_read") && args.first() == Some(&0)).then_some(self.stdin_fd).flatten()
    }

    /// Bind host-call indexes to WASI functions by name (a worker gets them from the
    /// broker); unknown names are left out. In a composition an index has its
    /// program's number above bit 16 (compose.rs).
    pub fn bind_names(&mut self, names: &[(u32, String)]) {
        self.bound.clear();
        for (idx, n) in names {
            if let Some(f) = FUNCS.iter().chain(crate::wasi2::FUNCS).find(|f| **f == n.as_str()) {
                self.bound.insert(*idx, f);
            }
        }
    }

    /// The image's WASI imports that are served: (host-call index, function name; a
    /// WASI 0.2 function's as in `wasi2::FUNCS`).
    pub fn imports_of(img: &Image) -> Vec<(u32, String)> {
        img.imports.iter().filter_map(|im| {
            let f = if im.module == MODULE {
                FUNCS.iter().find(|f| **f == im.name).copied()
            } else {
                crate::wasi2::func(&im.module, &im.name)
            };
            f.map(|f| (im.wasm_index, f.to_string()))
        }).collect()
    }

    /// Up to `n` bytes of a stdin that is all there.
    pub fn stdin_take(&mut self, n: usize) -> Vec<u8> {
        let end = (self.stdin_pos + n).min(self.stdin.len());
        let b = self.stdin[self.stdin_pos..end].to_vec();
        self.stdin_pos = end;
        b
    }

    /// The clock `clock_id` in ns: 0 real time, else monotonic.
    pub fn now(&self, clock_id: u64) -> u64 {
        if clock_id == 0 {
            self.clock.unwrap_or_else(|| {
                SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos() as u64).unwrap_or(0)
            })
        } else {
            self.start.elapsed().as_nanos() as u64
        }
    }

    fn sizes(items: &[Vec<u8>], m: &mut dyn GuestMem, count: u32, size: u32) -> Result<u64, Fault> {
        m.put32(count, items.len() as u32)?;
        m.put32(size, items.iter().map(|a| a.len() as u32 + 1).sum())?;
        Ok(SUCCESS)
    }

    fn get(items: &[Vec<u8>], m: &mut dyn GuestMem, mut ptrs: u32, mut buf: u32) -> Result<u64, Fault> {
        for a in items {
            m.put32(ptrs, buf)?;
            let mut z = a.clone();
            z.push(0);
            m.write(buf, &z)?;
            ptrs = ptrs.wrapping_add(4);
            buf = buf.wrapping_add(z.len() as u32);
        }
        Ok(SUCCESS)
    }

    fn iovs(m: &mut dyn GuestMem, iovs: u32, n: u32) -> Result<Vec<(u32, u32)>, Fault> {
        let raw = m.read(iovs, 8 * n as usize)?;
        Ok(raw.chunks(8).map(|c| (u32::from_le_bytes(c[..4].try_into().unwrap()),
                                  u32::from_le_bytes(c[4..].try_into().unwrap()))).collect())
    }

    fn dispatch(&mut self, f: &str, a: &[u64], m: &mut dyn GuestMem) -> Result<HostResult, Fault> {
        if let Some(fs) = &mut self.fs {
            if let Some(r) = fs.dispatch(f, a, m)? {
                return Ok(HostResult::Ok(Results::from_slice(&[r])));
            }
        }
        let a32 = |i: usize| a.get(i).copied().unwrap_or(0) as u32;
        let std3 = |fd: u32| fd <= 2;
        let r = match f {
            "args_sizes_get" => Self::sizes(&self.args, m, a32(0), a32(1))?,
            "args_get" => Self::get(&self.args, m, a32(0), a32(1))?,
            "environ_sizes_get" => Self::sizes(&self.env, m, a32(0), a32(1))?,
            "environ_get" => Self::get(&self.env, m, a32(0), a32(1))?,
            "fd_write" => {
                let fd = a32(0);
                if fd != 1 && fd != 2 {
                    EBADF
                } else {
                    // a piece at a time, each a step of the client's (D-091): the
                    // whole is never copied, which would take long between two looks
                    // at the gate; a bad buffer faults before anything is written
                    let iovs = Self::iovs(m, a32(1), a32(2))?;
                    for &(p, ln) in &iovs {
                        crate::guest::check(m.size(), p, ln as usize)?;
                    }
                    let mut total = 0u32;
                    for (p, ln) in iovs {
                        let mut off = 0usize;
                        while off < ln as usize {
                            let k = (ln as usize - off).min(crate::mbox::SYS_STEP);
                            let piece = m.read(p + off as u32, k)?;
                            if fd == 1 { (self.stdout)(&piece) } else { (self.stderr)(&piece) }
                            off += k;
                        }
                        total = total.wrapping_add(ln);
                    }
                    m.put32(a32(3), total)?;
                    SUCCESS
                }
            }
            "fd_read" => {
                if a32(0) != 0 {
                    EBADF
                } else if let Some(fd) = self.stdin_fd {
                    // one read, as much as the buffers take (at most 64 KiB)
                    let iovs = Self::iovs(m, a32(1), a32(2))?;
                    let want = iovs.iter().map(|&(_, l)| l as usize).sum::<usize>().min(64 << 10);
                    let mut buf = vec![0u8; want];
                    let n = loop {
                        let r = unsafe { libc::read(fd, buf.as_mut_ptr() as *mut _, want) };
                        if r >= 0 || std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted {
                            break r;
                        }
                    };
                    if n < 0 {
                        29 // EIO
                    } else {
                        let mut off = 0usize;
                        for (p, ln) in iovs {
                            if off >= n as usize {
                                break;
                            }
                            let k = (ln as usize).min(n as usize - off);
                            m.write(p, &buf[off..off + k])?;
                            off += k;
                        }
                        m.put32(a32(3), n as u32)?;
                        SUCCESS
                    }
                } else {
                    let mut total = 0u32;
                    for (p, ln) in Self::iovs(m, a32(1), a32(2))? {
                        let chunk = self.stdin_take(ln as usize);
                        m.write(p, &chunk)?;
                        total += chunk.len() as u32;
                        if chunk.len() < ln as usize {
                            break;
                        }
                    }
                    m.put32(a32(3), total)?;
                    SUCCESS
                }
            }
            "fd_close" | "fd_sync" | "fd_fdstat_set_flags" => if std3(a32(0)) { SUCCESS } else { EBADF },
            "fd_seek" | "fd_tell" => if std3(a32(0)) { ESPIPE } else { EBADF },
            "fd_fdstat_get" => {
                if !std3(a32(0)) {
                    EBADF
                } else {
                    let mut b = [0u8; 24]; // u8 filetype, u16 flags, u64 rights, u64 inheriting
                    b[0] = FT_CHARACTER_DEVICE;
                    b[8..16].copy_from_slice(&RIGHTS_ALL.to_le_bytes());
                    b[16..24].copy_from_slice(&RIGHTS_ALL.to_le_bytes());
                    m.write(a32(1), &b)?;
                    SUCCESS
                }
            }
            "fd_filestat_get" => {
                if !std3(a32(0)) {
                    EBADF
                } else {
                    let mut b = [0u8; 64]; // dev, ino, filetype, nlink, size, atim, mtim, ctim
                    b[16] = FT_CHARACTER_DEVICE;
                    b[24..32].copy_from_slice(&1u64.to_le_bytes());
                    m.write(a32(1), &b)?;
                    SUCCESS
                }
            }
            "fd_prestat_get" | "fd_prestat_dir_name" | "fd_readdir" => EBADF,
            "path_open" | "path_filestat_get" | "path_create_directory" | "path_unlink_file"
            | "path_remove_directory" | "path_rename" | "path_readlink" => ENOTCAPABLE,
            "clock_res_get" => {
                if a[0] > 3 {
                    EINVAL
                } else {
                    m.put64(a32(1), 1000)?;
                    SUCCESS
                }
            }
            "clock_time_get" => {
                if a[0] > 3 {
                    EINVAL
                } else {
                    let t = self.now(a[0]);
                    m.put64(a32(2), t)?;
                    SUCCESS
                }
            }
            "random_get" => {
                let n = a32(1) as usize;
                if n > m.size() as usize {
                    return Err(Fault);
                }
                match &mut self.random {
                    Some(f) => {
                        let b = f(n);
                        m.write(a32(0), &b)?;
                    }
                    None => {
                        // a piece at a time, each a step of the client's (D-091)
                        crate::guest::check(m.size(), a32(0), n)?;
                        let mut off = 0;
                        while off < n {
                            let k = (n - off).min(crate::mbox::SYS_STEP / 4);
                            m.write(a32(0) + off as u32, &os_random(k))?;
                            off += k;
                        }
                    }
                }
                SUCCESS
            }
            "sched_yield" => SUCCESS,
            "poll_oneoff" => {
                let (subs, events, n) = (a32(0), a32(1), a32(2));
                let mut wait = 0u64;
                for i in 0..n {
                    let s = subs.wrapping_add(48 * i);
                    let head = m.read(s, 9)?;
                    let userdata = &head[0..8];
                    let tag = head[8];
                    let err = if tag != 0 {
                        ENOTCAPABLE
                    } else {
                        let c = m.read(s.wrapping_add(16), 26)?; // id, pad, timeout, precision, flags
                        let cid = u32::from_le_bytes(c[0..4].try_into().unwrap()) as u64;
                        let mut timeout = u64::from_le_bytes(c[8..16].try_into().unwrap());
                        let flags = u16::from_le_bytes(c[24..26].try_into().unwrap());
                        if flags & 1 != 0 {
                            timeout = timeout.saturating_sub(self.now(cid));
                        }
                        wait = wait.max(timeout);
                        SUCCESS
                    };
                    let mut ev = [0u8; 32];
                    ev[..8].copy_from_slice(userdata);
                    ev[8..10].copy_from_slice(&(err as u16).to_le_bytes());
                    ev[10] = tag;
                    m.write(events.wrapping_add(32 * i), &ev)?;
                }
                if wait > 0 {
                    if self.defer_sleep {
                        self.nap = Some(Duration::from_nanos(wait));
                    } else {
                        std::thread::sleep(Duration::from_nanos(wait));
                    }
                }
                m.put32(a32(3), n)?;
                SUCCESS
            }
            "proc_exit" => return Ok(HostResult::Exit(a32(0))),
            "proc_raise" => ENOSYS,
            _ => ENOSYS,
        };
        Ok(HostResult::Ok(Results::from_slice(&[r])))
    }
}

/// Random bytes from the kernel (getrandom: no file to open, so it works inside the
/// worker's and wpu-run's sandboxes). Never answers with fewer bytes than asked.
pub fn os_random(n: usize) -> Vec<u8> {
    let mut b = vec![0u8; n];
    let mut got = 0;
    while got < n {
        crate::mbox::pass();
        let r = unsafe { libc::getrandom(b[got..].as_mut_ptr() as *mut _, n - got, 0) };
        if r < 0 {
            if std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            panic!("getrandom: {}", std::io::Error::last_os_error());
        }
        got += r as usize;
    }
    b
}

impl Host for Wasi {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        loop {
            match self.serve(idx, args, mem) {
                Served::Done(r) => return r,
                Served::Guest(l) => return self.finish2(l, mem),
                Served::Wait(u) => crate::wasi2::wait(u),
            }
        }
    }
    fn resume(&mut self, at: &[u64], mem: &mut Mem) -> HostResult {
        let Some(mut l) = self.p2.pending.take() else {
            return HostResult::Fail("no call waits for memory".into());
        };
        l.given(at);
        self.finish2(l, mem)
    }
}

impl Wasi {
    /// Serve host call `idx` against `mem`.
    pub fn serve(&mut self, idx: u32, args: &[u64], mem: &mut dyn GuestMem) -> Served {
        let Some(&f) = self.bound.get(&idx) else {
            return Served::Done(HostResult::Trap(crate::regs::trap::IMPORT_DENIED));
        };
        *self.calls.entry(f).or_insert(0) += 1;
        if f.contains('#') {
            return self.serve2(f, args, mem);
        }
        Served::Done(match self.dispatch(f, args, mem) {
            Ok(r) => r,
            Err(Fault) => HostResult::Ok(Results::from_slice(if f == "proc_exit" { &[] } else { &[EFAULT] })),
        })
    }
}
