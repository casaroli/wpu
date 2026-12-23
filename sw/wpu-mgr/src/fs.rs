//! The WASI file system, in a tenant's worker only (D-066): preview 1's functions, and
//! the operations WASI 0.2's use too (wasi2.rs).
//!
//! Guest fds 3.. are preopened directories, then what the program opens. Every path
//! is resolved by the kernel with `openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)`
//! from the directory fd it names: absolute paths, `..` past the directory and
//! symlinks that leave it fail. Operations on a name (mkdir, unlink, rename, link,
//! symlink, readlink, set times) open the parent that way and act on the last
//! component only. Underneath, the worker's sandbox confines it anyway: its root holds
//! only its preopened directories (read-only ones are read-only bind mounts), and it
//! runs as the tenant's own uid.

use std::collections::BTreeMap;
use std::ffi::CString;

use crate::guest::{Fault, GuestMem};

// WASI errno
pub const SUCCESS: u64 = 0;
pub const EBADF: u64 = 8;
pub const EINVAL: u64 = 28;
pub const ENOTDIR: u64 = 54;
pub const ENOTCAPABLE: u64 = 76;
const EISDIR: u64 = 31;
pub const ENAMETOOLONG: u64 = 37;
const EPERM: u64 = 63;

// WASI filetypes
const FT_UNKNOWN: u8 = 0;
pub const FT_DIRECTORY: u8 = 3;
const FT_REGULAR: u8 = 4;
const FT_SYMLINK: u8 = 7;

const RIGHTS_ALL: u64 = (1 << 29) - 1;
pub const MAX_PATH: usize = 4096;
/// The most one read moves: a system call is a step of the client's (D-091)
const IO_CHUNK: usize = crate::mbox::SYS_STEP;

/// Linux errno → WASI errno.
pub fn errno(e: i32) -> u64 {
    (match e {
        libc::E2BIG => 1, libc::EACCES => 2, libc::EAGAIN => 6, libc::EBADF => 8, libc::EBUSY => 10,
        libc::EDQUOT => 19, libc::EEXIST => 20, libc::EFAULT => 21, libc::EFBIG => 22, libc::EINTR => 27,
        libc::EINVAL => 28, libc::EIO => 29, libc::EISDIR => 31, libc::ELOOP => 32, libc::EMFILE => 33,
        libc::EMLINK => 34, libc::ENAMETOOLONG => 37, libc::ENFILE => 41, libc::ENODEV => 43,
        libc::ENOENT => 44, libc::ENOMEM => 48, libc::ENOSPC => 51, libc::ENOSYS => 52,
        libc::ENOTDIR => 54, libc::ENOTEMPTY => 55, libc::EOPNOTSUPP => 58, libc::ENXIO => 60,
        libc::EOVERFLOW => 61, libc::EPERM => 63, libc::EPIPE => 64, libc::ERANGE => 68,
        libc::EROFS => 69, libc::ESPIPE => 70, libc::ETXTBSY => 74,
        libc::EXDEV => 75,
        _ => 29, // EIO
    }) as u64
}

pub fn last_err() -> u64 {
    errno(std::io::Error::last_os_error().raw_os_error().unwrap_or(libc::EIO))
}

pub fn ft_of_mode(m: u32) -> u8 {
    match m & libc::S_IFMT {
        libc::S_IFBLK => 1,
        libc::S_IFCHR => 2,
        libc::S_IFDIR => FT_DIRECTORY,
        libc::S_IFREG => FT_REGULAR,
        libc::S_IFSOCK => 6,
        libc::S_IFLNK => FT_SYMLINK,
        _ => FT_UNKNOWN,
    }
}

fn ft_of_dtype(t: u8) -> u8 {
    match t {
        libc::DT_BLK => 1,
        libc::DT_CHR => 2,
        libc::DT_DIR => FT_DIRECTORY,
        libc::DT_REG => FT_REGULAR,
        libc::DT_SOCK => 6,
        libc::DT_LNK => FT_SYMLINK,
        _ => FT_UNKNOWN,
    }
}

#[repr(C)]
struct OpenHow {
    flags: u64,
    mode: u64,
    resolve: u64,
}
const RESOLVE_NO_MAGICLINKS: u64 = 0x02;
const RESOLVE_BENEATH: u64 = 0x08;
const SYS_OPENAT2: libc::c_long = 437;

/// openat2 confined to `dir`.
fn open_beneath(dir: i32, path: &[u8], flags: i32, mode: u32) -> Result<i32, u64> {
    let p = CString::new(path).map_err(|_| EINVAL)?;
    // openat2 refuses a mode unless it creates the file
    // (O_TMPFILE includes the O_DIRECTORY bit: compare all of it)
    let creates = flags & libc::O_CREAT != 0 || flags & libc::O_TMPFILE == libc::O_TMPFILE;
    let mode = if creates { mode } else { 0 };
    let how = OpenHow { flags: (flags | libc::O_CLOEXEC) as u32 as u64, mode: mode as u64,
                        resolve: RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS };
    let r = unsafe { libc::syscall(SYS_OPENAT2, dir, p.as_ptr(), &how as *const OpenHow, size_of::<OpenHow>()) };
    if r < 0 {
        // RESOLVE_BENEATH answers EXDEV when the path leaves its directory; wasmtime
        // answers EPERM there, and so do we
        let e = std::io::Error::last_os_error().raw_os_error().unwrap_or(libc::EIO);
        return Err(if e == libc::EXDEV { EPERM } else { errno(e) });
    }
    Ok(r as i32)
}

struct Fd {
    host: i32,
    dir: bool,
    /// a preopened directory: its guest name
    preopen: Option<Vec<u8>>,
    rights: (u64, u64),
}

pub struct Preopen {
    pub guest: String,
    pub host_fd: i32,
}

pub struct Fs {
    fds: BTreeMap<u32, Fd>,
}

pub fn close(fd: i32) {
    unsafe {
        libc::close(fd);
    }
}

// ------------------------------------------------------------------ operations, for
// preview 1 (below) and WASI 0.2 (wasi2.rs); errors are preview 1's errno

pub fn fstat(fd: i32) -> Result<libc::stat, u64> {
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstat(fd, &mut st) } != 0 { Err(last_err()) } else { Ok(st) }
}

/// `r` of a system call: its error, if it failed.
fn done(r: i32) -> Result<(), u64> {
    if r != 0 { Err(last_err()) } else { Ok(()) }
}

/// Open the parent of `path` beneath `dir`; returns (parent fd, last component).
fn parent(dir: i32, path: &[u8]) -> Result<(i32, CString), u64> {
    let trimmed: &[u8] = {
        let mut e = path.len();
        while e > 1 && path[e - 1] == b'/' {
            e -= 1;
        }
        &path[..e]
    };
    let (head, last) = match trimmed.iter().rposition(|&c| c == b'/') {
        Some(i) => (&trimmed[..i.max(1)], &trimmed[i + 1..]),
        None => (&b"."[..], trimmed),
    };
    if last.is_empty() || last == b"." || last == b".." {
        return Err(if last.is_empty() { ENOTCAPABLE } else { EPERM });
    }
    let last = CString::new(last).map_err(|_| EINVAL)?;
    Ok((open_beneath(dir, head, libc::O_PATH | libc::O_DIRECTORY, 0)?, last))
}

/// `f` on the parent of `path` (beneath `dir`) and the last component.
fn on_name(dir: i32, path: &[u8], f: impl FnOnce(i32, *const libc::c_char) -> i32) -> Result<(), u64> {
    let (pfd, last) = parent(dir, path)?;
    let r = done(f(pfd, last.as_ptr()));
    close(pfd);
    r
}

/// `on_name` for two names: old and new.
fn on_names(od: i32, old: &[u8], nd: i32, new: &[u8],
            f: impl FnOnce(i32, *const libc::c_char, i32, *const libc::c_char) -> i32) -> Result<(), u64> {
    let (p1, l1) = parent(od, old)?;
    let r = parent(nd, new).and_then(|(p2, l2)| {
        let r = done(f(p1, l1.as_ptr(), p2, l2.as_ptr()));
        close(p2);
        r
    });
    close(p1);
    r
}

pub fn mkdir_at(dir: i32, path: &[u8]) -> Result<(), u64> {
    on_name(dir, path, |p, c| unsafe { libc::mkdirat(p, c, 0o777) })
}
pub fn unlink_at(dir: i32, path: &[u8]) -> Result<(), u64> {
    on_name(dir, path, |p, c| unsafe { libc::unlinkat(p, c, 0) })
}
pub fn rmdir_at(dir: i32, path: &[u8]) -> Result<(), u64> {
    on_name(dir, path, |p, c| unsafe { libc::unlinkat(p, c, libc::AT_REMOVEDIR) })
}
pub fn rename_at(od: i32, old: &[u8], nd: i32, new: &[u8]) -> Result<(), u64> {
    on_names(od, old, nd, new, |p1, c1, p2, c2| unsafe { libc::renameat(p1, c1, p2, c2) })
}
pub fn link_at(od: i32, old: &[u8], nd: i32, new: &[u8]) -> Result<(), u64> {
    on_names(od, old, nd, new, |p1, c1, p2, c2| unsafe { libc::linkat(p1, c1, p2, c2, 0) })
}
pub fn symlink_at(target: &[u8], dir: i32, path: &[u8]) -> Result<(), u64> {
    let t = CString::new(target).map_err(|_| EINVAL)?;
    on_name(dir, path, |p, c| unsafe { libc::symlinkat(t.as_ptr(), p, c) })
}
pub fn set_times_at(dir: i32, path: &[u8], follow: bool, ts: &[libc::timespec; 2]) -> Result<(), u64> {
    let fl = if follow { 0 } else { libc::AT_SYMLINK_NOFOLLOW };
    on_name(dir, path, |p, c| unsafe { libc::utimensat(p, c, ts.as_ptr(), fl) })
}

/// Where the symlink at `path` points, at most `max` bytes of it.
pub fn readlink_at(dir: i32, path: &[u8], max: usize) -> Result<Vec<u8>, u64> {
    let mut buf = vec![0u8; max.min(MAX_PATH)];
    let mut n = 0;
    on_name(dir, path, |p, c| {
        let r = unsafe { libc::readlinkat(p, c, buf.as_mut_ptr() as _, buf.len()) };
        n = r.max(0) as usize;
        r.min(0) as i32
    })?;
    buf.truncate(n);
    Ok(buf)
}

pub fn stat_at(dir: i32, path: &[u8], follow: bool) -> Result<libc::stat, u64> {
    let h = open_beneath(dir, path, libc::O_PATH | if follow { 0 } else { libc::O_NOFOLLOW }, 0)?;
    let st = fstat(h);
    close(h);
    st
}

/// Open `path` beneath `dir` with `fl` (O_*); returns the descriptor, and whether it
/// is a directory's.
pub fn open_at(dir: i32, path: &[u8], mut fl: i32) -> Result<(i32, bool), u64> {
    if fl & libc::O_CREAT != 0 && fl & libc::O_DIRECTORY != 0 {
        return Err(EINVAL); // (kernels before 6.4 would create a file, then fail)
    }
    if fl & (libc::O_CREAT | libc::O_TRUNC) != 0 && fl & libc::O_ACCMODE == libc::O_RDONLY {
        fl = (fl & !libc::O_ACCMODE) | libc::O_RDWR; // create/truncate needs write
    }
    let h = match open_beneath(dir, path, fl, 0o666) {
        // a directory opened without O_DIRECTORY for reading: open it as one
        Err(EISDIR) => open_beneath(dir, path, libc::O_RDONLY | libc::O_DIRECTORY | (fl & libc::O_NOFOLLOW), 0)?,
        r => r?,
    };
    match fstat(h) {
        Ok(st) => Ok((h, ft_of_mode(st.st_mode) == FT_DIRECTORY)),
        Err(e) => {
            close(h);
            Err(e)
        }
    }
}

impl Fs {
    pub fn new(preopens: Vec<Preopen>) -> Fs {
        let mut fds = BTreeMap::new();
        for (i, p) in preopens.into_iter().enumerate() {
            fds.insert(3 + i as u32, Fd { host: p.host_fd, dir: true, preopen: Some(p.guest.into_bytes()),
                                          rights: (RIGHTS_ALL, RIGHTS_ALL) });
        }
        Fs { fds }
    }

    /// The preopened directories: (host descriptor, guest name).
    pub fn preopens(&self) -> impl Iterator<Item = (i32, &[u8])> {
        self.fds.values().filter_map(|f| f.preopen.as_deref().map(|n| (f.host, n)))
    }

    fn get(&self, fd: u32) -> Result<&Fd, u64> {
        self.fds.get(&fd).ok_or(EBADF)
    }

    fn dir(&self, fd: u32) -> Result<i32, u64> {
        let f = self.get(fd)?;
        if !f.dir { Err(ENOTDIR) } else { Ok(f.host) }
    }

    fn path(m: &mut dyn GuestMem, p: u32, n: u32) -> Result<Result<Vec<u8>, u64>, Fault> {
        if n as usize > MAX_PATH {
            return Ok(Err(ENAMETOOLONG));
        }
        let v = m.read(p, n as usize)?;
        if v.contains(&0) {
            return Ok(Err(EINVAL));
        }
        Ok(Ok(v))
    }

    fn filestat(st: &libc::stat) -> [u8; 64] {
        let mut b = [0u8; 64];
        b[0..8].copy_from_slice(&(st.st_dev as u64).to_le_bytes());
        b[8..16].copy_from_slice(&(st.st_ino as u64).to_le_bytes());
        b[16] = ft_of_mode(st.st_mode);
        b[24..32].copy_from_slice(&(st.st_nlink as u64).to_le_bytes());
        b[32..40].copy_from_slice(&(st.st_size as u64).to_le_bytes());
        let ns = |s: i64, n: i64| (s as u64).wrapping_mul(1_000_000_000).wrapping_add(n as u64);
        b[40..48].copy_from_slice(&ns(st.st_atime, st.st_atime_nsec).to_le_bytes());
        b[48..56].copy_from_slice(&ns(st.st_mtime, st.st_mtime_nsec).to_le_bytes());
        b[56..64].copy_from_slice(&ns(st.st_ctime, st.st_ctime_nsec).to_le_bytes());
        b
    }

    fn times(atim: u64, mtim: u64, fl: u64) -> Result<[libc::timespec; 2], u64> {
        if (fl & 1 != 0 && fl & 2 != 0) || (fl & 4 != 0 && fl & 8 != 0) {
            return Err(EINVAL);
        }
        let t = |set: bool, now: bool, v: u64| libc::timespec {
            tv_sec: (v / 1_000_000_000) as _,
            tv_nsec: if now { libc::UTIME_NOW } else if set { (v % 1_000_000_000) as _ } else { libc::UTIME_OMIT },
        };
        Ok([t(fl & 1 != 0, fl & 2 != 0, atim), t(fl & 4 != 0, fl & 8 != 0, mtim)])
    }

    fn new_fd(&mut self, f: Fd) -> u32 {
        let mut n = 3;
        while self.fds.contains_key(&n) {
            n += 1;
        }
        self.fds.insert(n, f);
        n
    }

    /// Serve a file-system function. None: not ours (stdio fds 0..2, or a name this
    /// module does not handle).
    pub fn dispatch(&mut self, f: &str, a: &[u64], m: &mut dyn GuestMem) -> Result<Option<u64>, Fault> {
        let a32 = |i: usize| a.get(i).copied().unwrap_or(0) as u32;
        let a64 = |i: usize| a.get(i).copied().unwrap_or(0);
        let fd = a32(0);
        if f.starts_with("fd_") && fd <= 2 && f != "fd_renumber" {
            return Ok(None);
        }
        macro_rules! tri {
            ($e:expr) => {
                match $e {
                    Ok(v) => v,
                    Err(e) => return Ok(Some(e)),
                }
            };
        }
        macro_rules! path {
            ($p:expr, $n:expr) => {
                tri!(Self::path(m, $p, $n)?)
            };
        }
        let r = match f {
            "fd_prestat_get" => {
                let p = tri!(self.get(fd)).preopen.clone().ok_or(EBADF);
                let name = tri!(p);
                let mut b = [0u8; 8]; // tag 0 (dir), u32 name length
                b[4..8].copy_from_slice(&(name.len() as u32).to_le_bytes());
                m.write(a32(1), &b)?;
                SUCCESS
            }
            "fd_prestat_dir_name" => {
                let name = tri!(tri!(self.get(fd)).preopen.clone().ok_or(EBADF));
                let n = (a32(2) as usize).min(name.len());
                m.write(a32(1), &name[..n])?;
                SUCCESS
            }
            "path_open" => {
                let dir = tri!(self.dir(fd));
                let (dirflags, oflags, base, inh, fdflags) = (a32(1), a32(4), a64(5), a64(6), a32(7));
                let p = path!(a32(2), a32(3));
                let read = base & (1 << 1 | 1 << 14) != 0; // FD_READ, FD_READDIR
                let write = base & (1 << 6 | 1 << 9 | 1 << 22) != 0; // FD_WRITE, ALLOCATE, SET_SIZE
                let mut fl = if oflags & 2 != 0 {
                    libc::O_RDONLY | libc::O_DIRECTORY
                } else if write && read {
                    libc::O_RDWR
                } else if write {
                    libc::O_WRONLY
                } else {
                    libc::O_RDONLY
                };
                if oflags & 1 != 0 { fl |= libc::O_CREAT; }
                if oflags & 4 != 0 { fl |= libc::O_EXCL; }
                if oflags & 8 != 0 { fl |= libc::O_TRUNC; }
                if fdflags & 1 != 0 { fl |= libc::O_APPEND; }
                if fdflags & 2 != 0 { fl |= libc::O_DSYNC; }
                if fdflags & 4 != 0 { fl |= libc::O_NONBLOCK; }
                if fdflags & 16 != 0 { fl |= libc::O_SYNC; }
                if dirflags & 1 == 0 { fl |= libc::O_NOFOLLOW; }
                let (h, is_dir) = tri!(open_at(dir, &p, fl));
                let n = self.new_fd(Fd { host: h, dir: is_dir, preopen: None, rights: (base, inh) });
                m.put32(a32(8), n)?;
                SUCCESS
            }
            "fd_close" => {
                let f = tri!(self.fds.remove(&fd).ok_or(EBADF));
                close(f.host);
                SUCCESS
            }
            "fd_renumber" => {
                let to = a32(1);
                if fd <= 2 || to <= 2 {
                    return Ok(Some(EBADF)); // stdio stays where it is
                }
                tri!(self.get(to));
                let f = tri!(self.fds.remove(&fd).ok_or(EBADF));
                if let Some(old) = self.fds.insert(to, f) {
                    close(old.host);
                }
                SUCCESS
            }
            "fd_read" | "fd_pread" => {
                let h = tri!(self.get(fd)).host;
                let pread = f == "fd_pread";
                let (iovs, n) = (a32(1), a32(2));
                let mut off = a64(3) as i64;
                let out_ptr = if pread { a32(4) } else { a32(3) };
                let raw = m.read(iovs, 8 * n as usize)?;
                let mut total = 0u64;
                for c in raw.chunks(8) {
                    let (p, len) = (u32::from_le_bytes(c[..4].try_into().unwrap()),
                                    u32::from_le_bytes(c[4..].try_into().unwrap()) as usize);
                    let mut buf = vec![0u8; len.min(IO_CHUNK)];
                    crate::mbox::pass();
                    let r = unsafe {
                        if pread { libc::pread(h, buf.as_mut_ptr() as _, buf.len(), off) }
                        else { libc::read(h, buf.as_mut_ptr() as _, buf.len()) }
                    };
                    if r < 0 {
                        if total == 0 {
                            return Ok(Some(last_err()));
                        }
                        break;
                    }
                    m.write(p, &buf[..r as usize])?;
                    total += r as u64;
                    off += r as i64;
                    if (r as usize) < len {
                        break;
                    }
                }
                m.put32(out_ptr, total as u32)?;
                SUCCESS
            }
            "fd_write" | "fd_pwrite" => {
                let h = tri!(self.get(fd)).host;
                let pwrite = f == "fd_pwrite";
                let (iovs, n) = (a32(1), a32(2));
                let mut off = a64(3) as i64;
                let out_ptr = if pwrite { a32(4) } else { a32(3) };
                let raw = m.read(iovs, 8 * n as usize)?;
                let mut total = 0u64;
                for c in raw.chunks(8) {
                    let (p, len) = (u32::from_le_bytes(c[..4].try_into().unwrap()),
                                    u32::from_le_bytes(c[4..].try_into().unwrap()) as usize);
                    // a piece at a time, each a step of the client's (D-091); a bad
                    // buffer faults before any of it is written
                    crate::guest::check(m.size(), p, len)?;
                    let (mut put, mut err) = (0usize, None);
                    while put < len {
                        let k = (len - put).min(crate::mbox::SYS_STEP);
                        let data = m.read(p + put as u32, k)?;
                        crate::mbox::pass();
                        let r = unsafe {
                            if pwrite { libc::pwrite(h, data.as_ptr() as _, k, off + put as i64) }
                            else { libc::write(h, data.as_ptr() as _, k) }
                        };
                        if r < 0 {
                            err = Some(last_err());
                            break;
                        }
                        put += r as usize;
                        if (r as usize) < k {
                            break;
                        }
                    }
                    if let Some(e) = err && total == 0 && put == 0 {
                        return Ok(Some(e));
                    }
                    total += put as u64;
                    off += put as i64;
                    if put < len {
                        break;
                    }
                }
                m.put32(out_ptr, total as u32)?;
                SUCCESS
            }
            "fd_seek" | "fd_tell" => {
                let h = tri!(self.get(fd)).host;
                let (off, whence, out) = if f == "fd_seek" { (a64(1) as i64, a32(2), a32(3)) } else { (0, 1, a32(1)) };
                if whence > 2 {
                    return Ok(Some(EINVAL));
                }
                let r = unsafe { libc::lseek(h, off, whence as i32) };
                if r < 0 {
                    return Ok(Some(last_err()));
                }
                m.put64(out, r as u64)?;
                SUCCESS
            }
            "fd_sync" | "fd_datasync" => {
                let h = tri!(self.get(fd)).host;
                let r = unsafe { if f == "fd_sync" { libc::fsync(h) } else { libc::fdatasync(h) } };
                if r != 0 { last_err() } else { SUCCESS }
            }
            "fd_advise" => {
                tri!(self.get(fd));
                SUCCESS
            }
            "fd_allocate" => {
                let h = tri!(self.get(fd)).host;
                let r = unsafe { libc::fallocate(h, 0, a64(1) as i64, a64(2) as i64) };
                if r != 0 { last_err() } else { SUCCESS }
            }
            "fd_fdstat_get" => {
                let e = tri!(self.get(fd));
                let st = tri!(fstat(e.host));
                let fl = unsafe { libc::fcntl(e.host, libc::F_GETFL) };
                let mut flags = 0u16;
                if fl & libc::O_APPEND != 0 { flags |= 1; }
                if fl & libc::O_DSYNC != 0 { flags |= 2; }
                if fl & libc::O_NONBLOCK != 0 { flags |= 4; }
                if fl & libc::O_SYNC == libc::O_SYNC { flags |= 16; }
                let mut b = [0u8; 24];
                b[0] = ft_of_mode(st.st_mode);
                b[2..4].copy_from_slice(&flags.to_le_bytes());
                b[8..16].copy_from_slice(&e.rights.0.to_le_bytes());
                b[16..24].copy_from_slice(&e.rights.1.to_le_bytes());
                m.write(a32(1), &b)?;
                SUCCESS
            }
            "fd_fdstat_set_flags" => {
                let h = tri!(self.get(fd)).host;
                let mut fl = unsafe { libc::fcntl(h, libc::F_GETFL) } & !(libc::O_APPEND | libc::O_NONBLOCK);
                if a32(1) & 1 != 0 { fl |= libc::O_APPEND; }
                if a32(1) & 4 != 0 { fl |= libc::O_NONBLOCK; }
                if unsafe { libc::fcntl(h, libc::F_SETFL, fl) } != 0 { last_err() } else { SUCCESS }
            }
            "fd_fdstat_set_rights" => {
                let e = tri!(self.fds.get_mut(&fd).ok_or(EBADF));
                if a64(1) & !e.rights.0 != 0 || a64(2) & !e.rights.1 != 0 {
                    ENOTCAPABLE
                } else {
                    e.rights = (a64(1), a64(2));
                    SUCCESS
                }
            }
            "fd_filestat_get" => {
                let st = tri!(fstat(tri!(self.get(fd)).host));
                m.write(a32(1), &Self::filestat(&st))?;
                SUCCESS
            }
            "fd_filestat_set_size" => {
                let h = tri!(self.get(fd)).host;
                if unsafe { libc::ftruncate(h, a64(1) as i64) } != 0 { last_err() } else { SUCCESS }
            }
            "fd_filestat_set_times" => {
                let h = tri!(self.get(fd)).host;
                let ts = tri!(Self::times(a64(1), a64(2), a64(3)));
                if unsafe { libc::futimens(h, ts.as_ptr()) } != 0 { last_err() } else { SUCCESS }
            }
            "fd_readdir" => {
                let e = tri!(self.get(fd));
                if !e.dir {
                    return Ok(Some(ENOTDIR));
                }
                let ents = tri!(read_dir(e.host));
                let (buf, len, cookie) = (a32(1), a32(2) as usize, a64(3));
                let mut out = Vec::new();
                for (i, (ino, t, name)) in ents.iter().enumerate().skip(cookie as usize) {
                    let mut d = Vec::with_capacity(24 + name.len());
                    d.extend_from_slice(&(i as u64 + 1).to_le_bytes());
                    d.extend_from_slice(&ino.to_le_bytes());
                    d.extend_from_slice(&(name.len() as u32).to_le_bytes());
                    d.extend_from_slice(&[*t, 0, 0, 0]);
                    d.extend_from_slice(name);
                    out.extend_from_slice(&d);
                    if out.len() >= len {
                        break;
                    }
                }
                out.truncate(len);
                m.write(buf, &out)?;
                m.put32(a32(4), out.len() as u32)?;
                SUCCESS
            }
            "path_filestat_get" => {
                let dir = tri!(self.dir(fd));
                let p = path!(a32(2), a32(3));
                let st = tri!(stat_at(dir, &p, a32(1) & 1 != 0));
                m.write(a32(4), &Self::filestat(&st))?;
                SUCCESS
            }
            "path_filestat_set_times" => {
                let dir = tri!(self.dir(fd));
                let p = path!(a32(2), a32(3));
                let ts = tri!(Self::times(a64(4), a64(5), a64(6)));
                tri!(set_times_at(dir, &p, a32(1) & 1 != 0, &ts));
                SUCCESS
            }
            "path_create_directory" | "path_unlink_file" | "path_remove_directory" => {
                let dir = tri!(self.dir(fd));
                let p = path!(a32(1), a32(2));
                tri!(match f {
                    "path_create_directory" => mkdir_at(dir, &p),
                    "path_unlink_file" => unlink_at(dir, &p),
                    _ => rmdir_at(dir, &p),
                });
                SUCCESS
            }
            "path_rename" | "path_link" => {
                let link = f == "path_link";
                let (ofd, op, on, nfd, np, nn) = if link {
                    (fd, a32(2), a32(3), a32(4), a32(5), a32(6))
                } else {
                    (fd, a32(1), a32(2), a32(3), a32(4), a32(5))
                };
                let (od, nd) = (tri!(self.dir(ofd)), tri!(self.dir(nfd)));
                let (old, new) = (path!(op, on), path!(np, nn));
                tri!(if link { link_at(od, &old, nd, &new) } else { rename_at(od, &old, nd, &new) });
                SUCCESS
            }
            "path_symlink" => {
                let target = path!(a32(0), a32(1));
                let dir = tri!(self.dir(a32(2)));
                let p = path!(a32(3), a32(4));
                tri!(symlink_at(&target, dir, &p));
                SUCCESS
            }
            "path_readlink" => {
                let dir = tri!(self.dir(fd));
                let p = path!(a32(1), a32(2));
                let t = tri!(readlink_at(dir, &p, a32(4) as usize));
                m.write(a32(3), &t)?;
                m.put32(a32(5), t.len() as u32)?;
                SUCCESS
            }
            _ => return Ok(None),
        };
        Ok(Some(r))
    }
}

/// Every entry of a directory, in the order the kernel lists it: (inode, WASI type,
/// name). `.` and `..` included, as wasmtime lists them.
pub fn read_dir(dirfd: i32) -> Result<Vec<(u64, u8, Vec<u8>)>, u64> {
    let d = unsafe { libc::fcntl(dirfd, libc::F_DUPFD_CLOEXEC, 0) };
    if d < 0 {
        return Err(last_err());
    }
    unsafe { libc::lseek(d, 0, libc::SEEK_SET) };
    let mut out = Vec::new();
    let mut buf = vec![0u8; 16384];
    loop {
        let n = unsafe { libc::syscall(libc::SYS_getdents64, d, buf.as_mut_ptr(), buf.len()) };
        if n < 0 {
            close(d);
            return Err(last_err());
        }
        if n == 0 {
            break;
        }
        let mut p = 0usize;
        while p < n as usize {
            let ino = u64::from_le_bytes(buf[p..p + 8].try_into().unwrap());
            let reclen = u16::from_le_bytes(buf[p + 16..p + 18].try_into().unwrap()) as usize;
            let t = buf[p + 18];
            let name = &buf[p + 19..p + reclen];
            let name = &name[..name.iter().position(|&c| c == 0).unwrap_or(name.len())];
            out.push((ino, ft_of_dtype(t), name.to_vec()));
            p += reclen;
        }
    }
    close(d);
    Ok(out)
}
