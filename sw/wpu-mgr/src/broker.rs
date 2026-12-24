//! The broker's side of a tenant's worker (D-066): start it, hand each host call to
//! it through the mailbox, serve its memory requests, collect the answer.

use std::io::Write;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};

use crate::guest::GuestMem;
use crate::mbox::{self, Shared};
use crate::regs::trap;
use crate::worker::{EMPTY_ROOT, Setup};
use crate::wpu::{Host, HostResult, Mem, Results};

pub struct WorkerHost {
    child: Child,
    mb: Shared,
    mbfd: i32,
    has_slice: bool,
    pub memops: u64,
}

/// Each tenant's worker runs as its own user: UID_BASE + context.
pub const UID_BASE: u32 = 61000;

impl WorkerHost {
    pub fn spawn(setup: &Setup, stdout: Stdio, stderr: Stdio) -> Result<WorkerHost, String> {
        if setup.sandbox {
            std::fs::create_dir_all(EMPTY_ROOT).map_err(|e| format!("{EMPTY_ROOT}: {e}"))?;
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(EMPTY_ROOT, std::fs::Permissions::from_mode(0o555)).ok();
        }
        let (mb, fd) = Shared::create("wpu-mailbox")?;
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        let mut cmd = Command::new(exe);
        cmd.arg("worker").env_clear().stdin(Stdio::piped()).stdout(stdout).stderr(stderr);
        unsafe {
            cmd.pre_exec(move || {
                if libc::dup2(fd, 3) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL); // dies with the broker
                Ok(())
            });
        }
        let mut child = cmd.spawn().map_err(|e| format!("start the worker: {e}"))?;
        child.stdin.take().unwrap().write_all(&setup.encode()).map_err(|e| format!("worker setup: {e}"))?;
        Ok(WorkerHost { child, mb, mbfd: fd, has_slice: setup.slice.1 > 0, memops: 0 })
    }

    fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    fn died(&mut self) -> HostResult {
        let st = self.child.try_wait().ok().flatten();
        HostResult::Fail(format!("its worker ended ({st:?})"))
    }
}

impl Host for WorkerHost {
    fn call(&mut self, idx: u32, args: &[u64], mem: &mut Mem) -> HostResult {
        self.ask(Req::Call(idx, args), mem)
    }
    fn resume(&mut self, at: &[u64], mem: &mut Mem) -> HostResult {
        self.ask(Req::Memory(at), mem)
    }
}

impl WorkerHost {
    fn ask(&mut self, req: Req, mem: &mut Mem) -> HostResult {
        let pid = self.child.id() as i32;
        let alive = move || unsafe {
            // exited (even unreaped)? WNOWAIT leaves it for `Child::wait`
            let mut si: libc::siginfo_t = std::mem::zeroed();
            libc::waitid(libc::P_PID, pid as libc::id_t, &mut si,
                         libc::WEXITED | libc::WNOHANG | libc::WNOWAIT) == 0 && si.si_pid() == 0
        };
        match ask(&self.mb, self.has_slice, &mut self.memops, req, mem, &alive, &mut |_| {}) {
            Some(r) if self.alive() => r,
            _ => self.died(),
        }
    }
}

/// What the broker asks the other side of the mailbox.
pub enum Req<'a> {
    /// serve host call `idx` with these arguments
    Call(u32, &'a [u64]),
    /// go on with the call that answered `HostResult::Guest`: the addresses of the
    /// blocks it asked for
    Memory(&'a [u64]),
    /// go on with the call that answered `Answer::Run` or `Answer::Alloc`: what the
    /// function returned (None: it was left in a host call), and its program's memory:
    /// size, and whether DDR has it
    Ran { out: Option<&'a [u64]>, size: u32, direct: bool },
}

/// What the other side answers: the call's end (or a wish for memory), or, in a
/// composition (D-098), something to run in another program first.
pub enum Answer {
    Host(HostResult),
    Run { prog: u32, func: u32, args: Vec<u64> },
    Alloc { prog: u32, reqs: Vec<u64> },
}

/// The other programs of a composition: `with(i, f)` runs `f` on the memory of program
/// `i`, unless that is in a call; `me` is the caller.
pub struct Others<'a> {
    pub me: u32,
    #[allow(clippy::type_complexity)]
    pub with: &'a mut dyn FnMut(u32, &mut dyn FnMut(&mut Mem)) -> bool,
}

impl Others<'_> {
    /// `f` on program `i`'s memory, the caller's being `mem`; false: it has none now.
    fn on(&mut self, i: u32, mem: &mut Mem, f: &mut dyn FnMut(&mut Mem)) -> bool {
        if i == self.me {
            f(mem);
            return true;
        }
        (self.with)(i, f)
    }
}

/// Hand `req` to the other side of mailbox `mb` and serve its memory requests until it
/// answers. None: the other side is gone (`alive` said so). `idle` runs every 10 ms
/// while the call waits for the other side (it may park the program, D-072).
pub fn ask(mb: &Shared, has_slice: bool, memops: &mut u64, req: Req, mem: &mut Mem,
           alive: &dyn Fn() -> bool, idle: &mut dyn FnMut(&mut Mem)) -> Option<HostResult> {
    let mut alone = Others { me: 0, with: &mut |_, _| false };
    match exchange(mb, has_slice, memops, req, mem, &mut alone, alive, idle)? {
        // (only a composition's program may be left in a call, D-101: nobody would go on
        // with this one)
        Answer::Host(HostResult::Leave) => Some(HostResult::Fail("a call left by its host".into())),
        Answer::Host(r) => Some(r),
        _ => Some(HostResult::Fail("not a composition".into())),
    }
}

/// `ask` for a program of a composition, whose other programs are `others`.
#[allow(clippy::too_many_arguments)]
pub fn exchange(mb: &Shared, has_slice: bool, memops: &mut u64, req: Req, mem: &mut Mem, others: &mut Others,
                alive: &dyn Fn() -> bool, idle: &mut dyn FnMut(&mut Mem)) -> Option<Answer> {
    let (post, idx) = {
        let m = mb.m();
        let mut ran = None;
        let post = match req {
            Req::Call(_, args) if args.len() > mbox::MAX_ARGS => {
                return Some(Answer::Host(HostResult::Trap(trap::IMPORT_DENIED)));
            }
            Req::Call(idx, args) => {
                m.idx = idx;
                m.prog = others.me;
                m.nargs = args.len() as u32;
                m.args[..args.len()].copy_from_slice(args);
                mbox::CALL
            }
            Req::Memory(at) => {
                let n = at.len().min(mbox::MAX_RESULTS);
                m.results[..n].copy_from_slice(&at[..n]);
                m.nres = n as u32;
                mbox::ALLOCATED
            }
            Req::Ran { out, size, direct } => {
                m.nres = mbox::LEFT;
                if let Some(out) = out {
                    let n = out.len().min(mbox::MAX_RESULTS);
                    m.results[..n].copy_from_slice(&out[..n]);
                    m.nres = n as u32;
                }
                ran = Some((size, direct));
                mbox::RAN
            }
        };
        let t = std::time::Instant::now();
        let (size, direct) = ran.unwrap_or_else(|| (mem.size(), has_slice && mem.direct()));
        (m.mem_size, m.direct) = (size, direct as u32);
        mem.prof_add(2, t);
        m.dirty = 0;
        m.nw = 0;
        (post, m.idx)
    };
    let prof = mem.profiling();
    let (t_post, mut memop_ns) = (std::time::Instant::now(), 0u64);
    crate::mark::mark(crate::mark::M::Post, idx as u64, 0);
    mb.post(post);
    let answer = loop {
        match mb.wait_tick(&[mbox::MEMOP, mbox::DONE, mbox::ALLOC, mbox::RUN], alive, 10, &mut || idle(mem)) {
            None => return None,
            Some(s @ (mbox::DONE | mbox::ALLOC | mbox::RUN)) => {
                crate::mark::mark(crate::mark::M::Done, idx as u64, 0);
                break s;
            }
            Some(_) => {
                // a memory request: within the call's memory, at most the data area
                *memops += 1;
                let t_op = std::time::Instant::now();
                let m = mb.m();
                let (a, n) = (m.m_addr, (m.m_len as usize).min(mbox::DATA));
                let mut ok = false;
                others.on(m.prog, mem, &mut |mem| {
                    ok = if m.m_op == mbox::M_READ {
                        mem.read_into(a, &mut m.data[..n]).is_ok()
                    } else {
                        mem.write(a, &m.data[..n]).is_ok()
                    };
                });
                m.m_fault = !ok as u32;
                mb.post(mbox::MEMDONE);
                memop_ns += t_op.elapsed().as_nanos() as u64;
            }
        }
    };
    let m = mb.m();
    if prof {
        let total = t_post.elapsed().as_nanos() as u64;
        let svc = m.svc_ns as u64;
        mem.prof_ns(3, total.saturating_sub(svc + memop_ns));
        mem.prof_ns(4, svc);
        mem.prof_ns(7, memop_ns);
    }
    if m.dirty != 0 || m.nw != 0 {
        let (dirty, wr) = (m.dirty != 0, &m.wr[..(m.nw as usize).min(mbox::MAX_WRITES)]);
        for i in (0..u32::BITS).filter(|i| m.wprogs >> i & 1 != 0) {
            others.on(i, mem, &mut |mem| {
                if dirty {
                    return mem.mark_dirty();
                }
                // a few small writes: through the WPU's port, so its cache sees them
                for &[a, n] in wr {
                    if mem.rewrite(a, n.min(mbox::WRITES_BYTES)).is_err() {
                        mem.mark_dirty();
                    }
                }
            });
        }
    }
    let results = |m: &mbox::Mbox| Results::from_slice(&m.results[..(m.nres as usize).min(mbox::MAX_RESULTS)]);
    if answer == mbox::ALLOC {
        let r = results(m);
        return Some(if m.prog == others.me {
            Answer::Host(HostResult::Guest(r))
        } else {
            Answer::Alloc { prog: m.prog, reqs: r.to_vec() }
        });
    }
    if answer == mbox::RUN {
        let args = m.args[..(m.nargs as usize).min(mbox::MAX_ARGS)].to_vec();
        return Some(Answer::Run { prog: m.prog, func: m.idx, args });
    }
    let r = match m.status {
        mbox::R_OK => HostResult::Ok(results(m)),
        mbox::R_EXIT => HostResult::Exit(m.code),
        mbox::R_LEAVE => HostResult::Leave,
        _ => HostResult::Trap(m.code),
    };
    m.state.store(mbox::IDLE, std::sync::atomic::Ordering::Release);
    Some(Answer::Host(r))
}

impl Drop for WorkerHost {
    fn drop(&mut self) {
        self.mb.post(mbox::QUIT);
        let t0 = std::time::Instant::now();
        while matches!(self.child.try_wait(), Ok(None)) {
            if t0.elapsed().as_millis() > 200 {
                let _ = self.child.kill();
                let _ = self.child.wait();
                break;
            }
            std::thread::yield_now();
        }
        unsafe {
            libc::munmap(self.mb.0 as *mut _, mbox::SIZE);
            libc::close(self.mbfd);
        }
    }
}
