//! wpu-run (D-069): run a Wasm program on the WPU like a native one. binfmt_misc
//! starts `wpu-run ./prog.wasm ARGS...` for any file that begins with "\0asm" (a Wasm
//! module, converted on first use and cached in ~/.cache/wpu) or "WPUI" (an image).
//!
//! This process is the program's worker: it asks the daemon (wpu-mgrd) for a context,
//! then serves the program's WASI calls itself, as the invoking user. Before the first
//! call it sandboxes itself: new user, mount, network, IPC and UTS namespaces; a root
//! of its own (a read-only tmpfs holding only the current directory, bind-mounted
//! nosuid, nodev, noexec), no capabilities, no_new_privs and a seccomp allowlist. The
//! program sees the current directory as "." (read-write) and nothing else, its
//! arguments, its environment, and stdin (read live), stdout and stderr. Ctrl-C ends this process;
//! the daemon then halts the context.
//!
//! A program with threads (R2) has a mailbox slot per thread: once sandboxed, this
//! process serves each slot that has a thread from a thread of its own (the daemon
//! announces them in slot 0), all with one WASI state; the main thread waits for the
//! daemon's final message, which ends the process whatever the others are doing.
//!
//! With the daemon in slots (D-091) it serves host calls only in its program's turns:
//! it copies memory and makes system calls in steps, and before each waits while the
//! program's gate (in the mailbox) is shut (`mbox::pass`).

use std::io::{Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};

use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};

use crate::compose::{self, Composition};
use crate::daemon::{self, Final};
use crate::image::Image;
use crate::mbox::{self, Shared};
use crate::wasi::Wasi;
use crate::worker::Slice;

/// The converter on the board (installed with the daemon) and the Python to run it.
const CONVERTER: &str = "/usr/local/lib/wpu/tools/wpu_convert.py";

fn os_err(what: &str) -> String {
    format!("{what}: {}", std::io::Error::last_os_error())
}

/// The program's image: read as is, or converted from Wasm through the cache; `soft`:
/// with software floats, for a core without the float unit (D-108).
fn image_bytes(path: &str, soft: bool) -> Result<Vec<u8>, String> {
    let b = std::fs::read(path).map_err(|e| format!("{path}: {e}"))?;
    if b.starts_with(b"WPUI") || b.starts_with(compose::MAGIC) {
        if soft {
            return Err(format!("{path}: needs a core with the float unit (convert it with --floats soft)"));
        }
        return Ok(b);
    }
    if !b.starts_with(b"\0asm") {
        return Err(format!("{path}: neither a Wasm module nor a WPU image"));
    }
    let conv = std::env::var("WPU_CONVERTER").unwrap_or_else(|_| CONVERTER.into());
    let mut id = crate::sha256::digest(&b).to_vec();
    id.extend_from_slice(&converter_id(Path::new(&conv)));
    id.extend_from_slice(if soft { b"soft" } else { b"" });
    let key = sha256_hex(&id);
    let dir = cache_dir();
    let out = dir.join(format!("{key}.wpu"));
    if let Ok(img) = std::fs::read(&out) && Kind::parse(&img).is_ok() {
        return Ok(img);
    }
    std::fs::create_dir_all(&dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    let tmp = dir.join(format!("{key}.{}.tmp.wpu", std::process::id()));
    let st = std::process::Command::new("python3").arg(&conv).arg(path).arg("-o").arg(&tmp)
        .args(if soft { &["--floats", "soft"][..] } else { &[] })
        .stdout(std::process::Stdio::null()).status().map_err(|e| format!("run the converter {conv}: {e}"))?;
    if !st.success() {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("{path}: the converter failed ({st})"));
    }
    std::fs::rename(&tmp, &out).map_err(|e| e.to_string())?;
    std::fs::read(&out).map_err(|e| e.to_string())
}

/// What there is to run: a program, or a composition (D-098).
enum Kind {
    One(Vec<(u32, String)>),
    Many(Composition),
}

impl Kind {
    fn parse(b: &[u8]) -> Result<Kind, String> {
        if b.starts_with(compose::MAGIC) {
            return Composition::parse(b).map(Kind::Many);
        }
        Ok(Kind::One(Wasi::imports_of(&Image::parse(b)?)))
    }
}

/// What a converted image depends on besides the module: the converter and the
/// package it imports (`sw/wpu`'s files beside its `tools/`, as `wpu_convert.py` finds
/// it), so images an older converter made are not used once it changes. A digest of
/// their contents: a few hundred KiB, read on each run (under a millisecond).
fn converter_id(conv: &Path) -> [u8; 32] {
    let mut all = std::fs::read(conv).unwrap_or_default();
    if let Some(root) = conv.parent().and_then(Path::parent)
        && let Ok(rd) = std::fs::read_dir(root.join("sw/wpu"))
    {
        let mut files: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|e| e.path()))
            .filter(|p| p.extension().is_some_and(|x| x == "py" || x == "wasm")).collect();
        files.sort();
        for f in files {
            all.extend_from_slice(f.file_name().map(|n| n.as_encoded_bytes()).unwrap_or_default());
            all.push(0);
            all.extend_from_slice(&std::fs::read(&f).unwrap_or_default());
        }
    }
    crate::sha256::digest(&all)
}

fn cache_dir() -> PathBuf {
    if let Some(x) = std::env::var_os("XDG_CACHE_HOME") {
        return PathBuf::from(x).join("wpu");
    }
    let home = std::env::var_os("HOME").map(PathBuf::from).unwrap_or_else(|| "/tmp".into());
    home.join(".cache/wpu")
}

pub fn main(a: Vec<String>) -> Result<u8, String> {
    let mut a = a;
    let mut pages = 0u32;
    let mut threads = 0u32;
    let mut stats = std::env::var_os("WPU_STATS").is_some();
    while let Some(f) = a.first().cloned() {
        if !f.starts_with("--") {
            break;
        }
        a.remove(0);
        match f.as_str() {
            "--pages" => pages = a.first().ok_or("--pages N")?.parse().map_err(|_| "--pages N")?,
            // most threads, the main one included (R2, D-077; 0 or none: 32)
            "--threads" => threads = threads & daemon::ONE_CORE | a.first().ok_or("--threads N")?.parse::<u32>().map_err(|_| "--threads N")?
                .min(crate::threads::MAX_THREADS as u32),
            // its threads all on one core, whatever is free (R4 step E: to compare)
            "--one-core" => {
                threads |= daemon::ONE_CORE;
                continue;
            }
            "--stats" => {
                stats = true;
                continue;
            }
            _ => return Err(format!("unknown option {f}")),
        }
        a.remove(0);
    }
    let path = a.first().ok_or("usage: wpu-run [--pages N] [--threads N] [--one-core] [--stats] PROG.wasm [ARGS...]")?.clone();
    let t0 = std::time::Instant::now();
    let sockp = std::env::var("WPU_SOCKET").unwrap_or_else(|_| daemon::SOCKET.into());
    let mut soft = false;
    let (kind, mut s, ctx, msg, fds) = loop {
        let img = image_bytes(&path, soft)?;
        let kind = Kind::parse(&img).map_err(|e| format!("{path}: {e}"))?;
        let mut s = UnixStream::connect(&sockp)
            .map_err(|e| format!("connect to the WPU daemon at {sockp}: {e} (is wpu-mgrd running?)"))?;
        let mut req = Vec::new();
        req.extend_from_slice(b"WPUR");
        for v in [daemon::VERSION, pages, threads, img.len() as u32] {
            req.extend_from_slice(&v.to_le_bytes());
        }
        s.write_all(&req).and_then(|_| s.write_all(&img)).map_err(|e| format!("send the program: {e}"))?;
        let (h, fds) = daemon::recv_fds(&s, 12).map_err(|e| format!("the daemon's answer: {e}"))?;
        let u = |i: usize| u32::from_le_bytes(h[4 * i..4 * i + 4].try_into().unwrap());
        let mut msg = vec![0u8; (u(2) as usize).min(1 << 16)];
        s.read_exact(&mut msg).map_err(|e| e.to_string())?;
        match u(0) {
            0 => break (kind, s, u(1), msg, fds),
            // no float unit there: once more, with software floats
            daemon::NO_FLOAT_UNIT if !soft => soft = true,
            _ => return Err(format!("{path}: {}", String::from_utf8_lossy(&msg))),
        }
    };
    let mbfd = *fds.first().ok_or("the daemon sent no mailbox")?;
    // a slot per thread (R2): as many as the memfd holds
    let nslots = (unsafe { libc::lseek(mbfd, 0, libc::SEEK_END) }.max(0) as usize / mbox::SIZE).max(1);
    let mb = Shared::map_n(mbfd, nslots)?;
    unsafe { libc::close(mbfd) };
    // host calls go in steps, each after a look at the program's gate (D-091)
    mbox::use_gate(&mb, s.as_raw_fd());
    // the program's memory, if the daemon sent it (D-070): mapped here, host calls
    // reach it without asking the daemon; else they ask (a memory request per access)
    let map = |fd: i32| {
        let m = map_memory(fd);
        unsafe { libc::close(fd) };
        m.map(|(b, n)| Slice(b, n))
    };
    let (slice, slices) = match &kind {
        Kind::One(_) => (fds.get(1).and_then(|&fd| map(fd)), Vec::new()),
        // a byte of the message for each program: whether its memory was sent
        Kind::Many(c) => {
            let mut next = fds[1..].iter();
            (None, (0..c.progs.len()).map(|i| match msg.get(i) {
                Some(1) => next.next().and_then(|&fd| map(fd)),
                _ => None,
            }).collect())
        }
    };

    // WASI: arguments, environment, stdin (read whole unless a terminal), the
    // current directory as "."
    let name = Path::new(&path).file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or(path.clone());
    let mut argv = vec![name];
    argv.extend(a[1..].iter().cloned());
    let env: Vec<(String, String)> = std::env::vars().collect();
    let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
    // (isatty needs an ioctl, which the sandbox refuses)
    let tty = [0, 1, 2].map(|fd| unsafe { libc::isatty(fd) } == 1);
    let pre = sandbox(&cwd)?;
    let sink = |fd: i32| -> crate::wasi::Sink {
        Box::new(move |b: &[u8]| {
            let mut p = 0;
            while p < b.len() {
                mbox::pass();
                let k = (b.len() - p).min(mbox::SYS_STEP);
                let r = unsafe { libc::write(fd, b[p..].as_ptr() as *const _, k) };
                if r <= 0 {
                    break;
                }
                p += r as usize;
            }
        })
    };
    let mut w = Wasi::new(argv, env, Vec::new(), sink(1), sink(2));
    w.stdin_fd = Some(0); // live, as a native program reads it
    w.fs = Some(crate::fs::Fs::new(vec![crate::fs::Preopen { guest: ".".into(), host_fd: pre }]));
    w.p2.tty = tty;
    let sock = s.as_raw_fd();
    let comp = match kind {
        Kind::One(imports) => {
            w.bind_names(&imports);
            None
        }
        Kind::Many(mut c) => {
            w.bind_names(&c.wasi_names());
            w.p2.defs = std::mem::take(&mut c.res);
            Some(c)
        }
    };
    if let Some(c) = &comp {
        compose::Client::new(&mb, c, slices, &Mutex::new(w), &|| !daemon::peer_gone(sock)).serve();
    } else if nslots == 1 {
        crate::worker::serve(&mb, slice, &Mutex::new(w), &|| !daemon::peer_gone(sock), 50);
    } else {
        serve_threads(mb, nslots, slice, w, sock)?;
    }
    let f = Final::read(&mut s).map_err(|e| format!("the daemon ended the program without a result: {e}"))?;
    if stats {
        let core = if ctx >> 8 > 0 { format!("core {}, ", ctx >> 8) } else { String::new() };
        eprintln!("[wpu-run] {core}context {}: {:.3} s, {} instructions, {} host calls ({:.1} us each in the daemon)",
                  ctx & 0xFF, t0.elapsed().as_secs_f64(), f.retired, f.host_calls,
                  f.host_ns as f64 / 1e3 / f.host_calls.max(1) as f64);
    }
    match f.kind {
        daemon::K_DONE => Ok(0),
        daemon::K_EXIT => {
            crate::signal::pass_on();
            Ok(f.code.min(255) as u8)
        }
        daemon::K_TRAP => {
            eprintln!("{path}: trap {} at {:#x}", f.msg, f.pc);
            Ok(128)
        }
        daemon::K_HALTED => Ok(130),
        _ => Err(format!("{path}: {}", f.msg)),
    }
}

/// A program with threads (R2): serve slot 0 and every slot the daemon announces, each
/// from a thread of its own, and return (to wait for the final message): a thread's
/// call may still block (stdin, a sleep) when the program ends.
fn serve_threads(mb: Shared, nslots: usize, slice: Option<Slice>, mut w: Wasi, sock: i32) -> Result<(), String> {
    w.defer_sleep = true;
    let w = Arc::new(Mutex::new(w));
    let mb = Arc::new(mb);
    // slot 0 ended (QUIT, or the daemon is gone): so does the dispatcher, at once
    let done = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let start = |i: usize| -> Result<(), String> {
        let (mb, w, done) = (mb.clone(), w.clone(), done.clone());
        // slot 0 notices a daemon that is gone; the others sleep until a call comes
        let ms = if i == 0 { 50 } else { 1000 };
        std::thread::Builder::new().spawn(move || {
            crate::worker::serve(&mb.slot(i), slice, &w, &|| !daemon::peer_gone(sock), ms);
            if i == 0 {
                done.store(true, Ordering::Release);
                let m = mb.m();
                m.spawn_seq.fetch_add(1, Ordering::Release);
                unsafe {
                    libc::syscall(libc::SYS_futex, &m.spawn_seq as *const _, libc::FUTEX_WAKE, i32::MAX, 0, 0, 0);
                }
            }
        }).map(|_| ()).map_err(|e| format!("start a thread: {e}"))
    };
    start(0)?;
    let mut started = 1u64;
    let m = mb.m();
    loop {
        let seq = m.spawn_seq.load(Ordering::Acquire);
        let bits = m.spawned.load(Ordering::Acquire) as u64 & ((1u64 << nslots) - 1);
        for i in 1..nslots {
            if bits >> i & 1 == 1 && started >> i & 1 == 0 {
                start(i)?;
                started |= 1 << i;
            }
        }
        if done.load(Ordering::Acquire) || daemon::peer_gone(sock) {
            return Ok(());
        }
        let ts = libc::timespec { tv_sec: 0, tv_nsec: 100_000_000 };
        unsafe {
            libc::syscall(libc::SYS_futex, &m.spawn_seq as *const _, libc::FUTEX_WAIT, seq, &ts, 0, 0);
        }
    }
}

/// Map a dma-buf whole (its size from lseek); None if it cannot be.
fn map_memory(fd: i32) -> Option<(*mut u8, u64)> {
    unsafe {
        let len = libc::lseek(fd, 0, libc::SEEK_END);
        if len <= 0 {
            return None;
        }
        let p = libc::mmap(std::ptr::null_mut(), len as usize, libc::PROT_READ | libc::PROT_WRITE,
                           libc::MAP_SHARED, fd, 0);
        if p == libc::MAP_FAILED {
            return None;
        }
        Some((p as *mut u8, len as u64))
    }
}

/// Enter the sandbox (see the module comment); returns the preopened directory.
fn sandbox(cwd: &Path) -> Result<i32, String> {
    crate::mark::start(); // its file opened while it still can be
    if std::env::var_os("WPU_NO_SANDBOX").is_some() {
        let c = std::ffi::CString::new(cwd.as_os_str().as_encoded_bytes()).map_err(|_| "bad path")?;
        let fd = unsafe { libc::open(c.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC) };
        return if fd < 0 { Err(os_err("open the current directory")) } else { Ok(fd) };
    }
    let (uid, gid) = unsafe { (libc::getuid(), libc::getgid()) };
    let null = std::ptr::null::<libc::c_char>();
    let cs = |s: &str| std::ffi::CString::new(s).unwrap();
    unsafe {
        if libc::unshare(libc::CLONE_NEWUSER | libc::CLONE_NEWNS | libc::CLONE_NEWNET | libc::CLONE_NEWIPC
                         | libc::CLONE_NEWUTS) != 0 {
            return Err(os_err("unshare (user namespaces)"));
        }
        // the same uid and gid inside: files the program creates belong to the user
        let w = |p: &str, s: String| std::fs::write(p, s).map_err(|e| format!("{p}: {e}"));
        w("/proc/self/setgroups", "deny".into())?;
        w("/proc/self/uid_map", format!("{uid} {uid} 1"))?;
        w("/proc/self/gid_map", format!("{gid} {gid} 1"))?;
        let root = cs("/");
        if libc::mount(null, root.as_ptr(), null, libc::MS_REC | libc::MS_PRIVATE, std::ptr::null()) != 0 {
            return Err(os_err("make mounts private"));
        }
        // the current directory as this namespace has it (unshare moved the working
        // directory here), opened before the sandbox's root may cover its path
        let cwdfd = libc::open(cs(".").as_ptr(), libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC);
        if cwdfd < 0 {
            return Err(os_err("open the current directory"));
        }
        // a new root: the old /tmp is still the host's here, but only as a mount point
        let top = cs("/tmp");
        let safe = libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC;
        let (tmpfs, opts) = (cs("tmpfs"), cs("size=64k,mode=0755"));
        if libc::mount(tmpfs.as_ptr(), top.as_ptr(), tmpfs.as_ptr(), safe, opts.as_ptr() as *const _) != 0 {
            return Err(os_err("mount the sandbox's root"));
        }
        let d = cs("/tmp/d");
        let h = cs(&format!("/proc/self/fd/{cwdfd}"));
        if libc::mkdir(d.as_ptr(), 0o755) != 0
            || libc::mount(h.as_ptr(), d.as_ptr(), null, libc::MS_BIND | libc::MS_REC, std::ptr::null()) != 0
        {
            return Err(os_err(&format!("bind the current directory {}", cwd.display())));
        }
        // nosuid/nodev/noexec where the original mount allows changing them
        libc::mount(null, d.as_ptr(), null, libc::MS_BIND | libc::MS_REMOUNT | safe, std::ptr::null());
        if libc::mount(null, top.as_ptr(), null, libc::MS_REMOUNT | libc::MS_RDONLY | safe, std::ptr::null()) != 0 {
            return Err(os_err("make the sandbox's root read-only"));
        }
        libc::close(cwdfd);
        if libc::chroot(top.as_ptr()) != 0 || libc::chdir(root.as_ptr()) != 0 {
            return Err(os_err("chroot"));
        }
        let fd = libc::open(cs("/d").as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC);
        if fd < 0 {
            return Err(os_err("open the current directory"));
        }
        // no capabilities (in the new user namespace there were all of them)
        #[repr(C)]
        struct CapHdr { version: u32, pid: i32 }
        #[repr(C)]
        struct CapData { eff: u32, perm: u32, inh: u32 }
        let hdr = CapHdr { version: 0x2008_0522, pid: 0 };
        let data = [CapData { eff: 0, perm: 0, inh: 0 }, CapData { eff: 0, perm: 0, inh: 0 }];
        if libc::syscall(libc::SYS_capset, &hdr, data.as_ptr()) != 0 {
            return Err(os_err("drop capabilities"));
        }
        if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
            return Err(os_err("no_new_privs"));
        }
        crate::worker::seccomp_client()?;
        Ok(fd)
    }
}

fn sha256_hex(b: &[u8]) -> String {
    let d = crate::sha256::digest(b);
    d.iter().map(|x| format!("{x:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::converter_id;

    #[test]
    fn converter_id_follows_the_converter_and_its_package() {
        let root = std::env::temp_dir().join(format!("wpu-conv-{}", std::process::id()));
        std::fs::create_dir_all(root.join("tools")).unwrap();
        std::fs::create_dir_all(root.join("sw/wpu")).unwrap();
        let conv = root.join("tools/wpu_convert.py");
        std::fs::write(&conv, "convert").unwrap();
        std::fs::write(root.join("sw/wpu/convert.py"), "a").unwrap();
        std::fs::write(root.join("sw/wpu/notes.txt"), "x").unwrap();
        let a = converter_id(&conv);
        assert_eq!(a, converter_id(&conv));
        std::fs::write(root.join("sw/wpu/notes.txt"), "y").unwrap(); // not Python: ignored
        assert_eq!(a, converter_id(&conv));
        std::fs::write(root.join("sw/wpu/convert.py"), "b").unwrap();
        let b = converter_id(&conv);
        assert_ne!(a, b);
        std::fs::write(&conv, "convert2").unwrap();
        assert_ne!(b, converter_id(&conv));
        std::fs::remove_dir_all(&root).unwrap();
    }
}
