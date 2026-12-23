"""WASI preview 1 (wasi_snapshot_preview1) in the manager (R1, D-061).

The functions are host calls: the core stops at the import, the manager runs the
function here against the context's linear memory, writes the results and resumes.
One implementation serves the reference model (memory = a bytearray) and the
hardware (memory = the context's region in the DDR window, through the host port).

Scope of this first version: arguments, environment, stdin/stdout/stderr, clocks,
random bytes, sched_yield, poll_oneoff on clocks, proc_exit. There is no file system
yet: no preopened directories (fd_prestat_get answers BADF, which ends libc's scan),
and path_* answer NOTCAPABLE. Unknown functions are not granted, so calling one traps
IMPORT_DENIED in hardware; `Wasi.imports` lists what is granted.

Determinism (D-019): results return through the logged host-call path, but the bytes
the manager writes into linear memory are not in the log yet, so replay of a WASI
program is not exact (to do).
"""

from __future__ import annotations

import os
import struct
import sys
import time
from typing import Callable

MODULE = "wasi_snapshot_preview1"

# errno
SUCCESS, E2BIG, EACCES, EBADF, EFAULT, EINVAL, EIO, ENOSYS, ESPIPE, ENOTCAPABLE = \
    0, 1, 2, 8, 21, 28, 29, 52, 70, 76
# filetype
FT_CHARACTER_DEVICE = 2
RIGHTS_ALL = (1 << 30) - 1


class ProcExit(Exception):
    """proc_exit: the program ended with this status."""

    def __init__(self, code: int):
        super().__init__(f"proc_exit({code})")
        self.code = code


class WasiFault(Exception):
    """A pointer outside linear memory: the call answers EFAULT."""


# ----------------------------------------------------------------- linear memory
class Memory:
    """Byte access to one context's linear memory."""

    def size(self) -> int:
        raise NotImplementedError

    def read(self, addr: int, n: int) -> bytes:
        raise NotImplementedError

    def write(self, addr: int, data: bytes) -> None:
        raise NotImplementedError

    def check(self, addr: int, n: int) -> None:
        if addr < 0 or n < 0 or addr + n > self.size():
            raise WasiFault(f"{addr:#x}+{n}")

    def u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read(addr, 4))[0]

    def put(self, addr: int, fmt: str, *v) -> None:
        self.write(addr, struct.pack("<" + fmt, *v))


class ModelMemory(Memory):
    """The reference model's memory (wpu.model.Context)."""

    def __init__(self, ctx):
        self.ctx = ctx

    def size(self) -> int:
        return len(self.ctx.mem)

    def read(self, addr: int, n: int) -> bytes:
        self.check(addr, n)
        return bytes(self.ctx.mem[addr:addr + n])

    def write(self, addr: int, data: bytes) -> None:
        self.check(addr, len(data))
        self.ctx.mem[addr:addr + len(data)] = data


class DeviceMemory(Memory):
    """A hardware context's memory through the host port. The context is stopped in
    its host call, but other threads of the program may run (R2): partial words are
    written with byte enables, never read back and rewritten."""

    def __init__(self, dev):
        self.dev = dev

    def size(self) -> int:
        return self.dev.reg("MEM")

    def read(self, addr: int, n: int) -> bytes:
        self.check(addr, n)
        if n == 0:
            return b""
        lo, hi = addr & ~3, (addr + n + 3) & ~3
        words = self.dev.t.read_block(self.dev.MEM + lo, (hi - lo) // 4)
        raw = b"".join(struct.pack("<I", w) for w in words)
        return raw[addr - lo:addr - lo + n]

    def write(self, addr: int, data: bytes) -> None:
        n = len(data)
        self.check(addr, n)
        if n == 0:
            return
        a0, a1 = (addr + 3) & ~3, (addr + n) & ~3        # the whole words
        if a0 < a1:
            mid = bytes(data[a0 - addr:a1 - addr])
            self.dev.t.write_block(self.dev.MEM + a0,
                                   list(struct.unpack(f"<{len(mid) // 4}I", mid)))
        if addr < a0 or a1 < addr + n:                     # partial words at the ends
            head = data[:max(0, min(a0, addr + n) - addr)]
            if head:
                self.dev.t.write_bytes(self.dev.MEM + addr, head)
            if a1 >= a0 and a1 < addr + n:
                self.dev.t.write_bytes(self.dev.MEM + a1, data[a1 - addr:])


# ----------------------------------------------------------------- the functions
class Wasi:
    """WASI preview 1 state of one program instance.

    `args` include the program name (argv[0]). `stdout`/`stderr` are callables taking
    bytes (default: this process's streams). `memory` is set once the program is
    instantiated (`bind`)."""

    def __init__(self, args=("main",), env: dict | None = None, stdin: bytes = b"",
                 stdout: Callable[[bytes], None] | None = None,
                 stderr: Callable[[bytes], None] | None = None,
                 clock: Callable[[], int] | None = None,
                 random: Callable[[int], bytes] | None = None):
        self.args = [a.encode() if isinstance(a, str) else bytes(a) for a in args]
        self.env = [f"{k}={v}".encode() for k, v in (env or {}).items()]
        self.stdin = bytes(stdin)
        self.stdin_pos = 0
        self.out = {1: stdout or (lambda b: (sys.stdout.buffer.write(b), sys.stdout.flush())),
                    2: stderr or (lambda b: (sys.stderr.buffer.write(b), sys.stderr.flush()))}
        self.clock = clock or time.time_ns
        self.random = random or os.urandom
        self.mem: Memory | None = None
        self.exit_code: int | None = None
        self.calls: dict[str, int] = {}

    def bind(self, memory: Memory, call=None) -> None:
        self.mem = memory

    def imports(self) -> dict[str, Callable[[list[int]], list[int]]]:
        """{"wasi_snapshot_preview1.name": host function} for every function here."""
        out = {}
        for name in FUNCS:
            out[f"{MODULE}.{name}"] = self._wrap(name, getattr(self, name))
        return out

    def grant(self, module: str, name: str) -> Callable[[list[int]], list[int]] | None:
        """The host function for the import module.name, or None (not granted)."""
        if module != MODULE or name not in FUNCS:
            return None
        return self._wrap(name, getattr(self, name))

    def _wrap(self, name, f):
        def host(args: list[int]) -> list[int]:
            self.calls[name] = self.calls.get(name, 0) + 1
            try:
                r = f(*args)
            except WasiFault:
                r = EFAULT
            return [] if r is None else [r]
        return host

    # -- args / environ ------------------------------------------------------------
    def _sizes(self, items, count_ptr, size_ptr):
        self.mem.put(count_ptr, "I", len(items))
        self.mem.put(size_ptr, "I", sum(len(a) + 1 for a in items))
        return SUCCESS

    def _get(self, items, ptrs, buf):
        for a in items:
            self.mem.put(ptrs, "I", buf)
            self.mem.write(buf, a + b"\0")
            ptrs += 4
            buf += len(a) + 1
        return SUCCESS

    def args_sizes_get(self, argc_ptr, size_ptr):
        return self._sizes(self.args, argc_ptr, size_ptr)

    def args_get(self, argv, buf):
        return self._get(self.args, argv, buf)

    def environ_sizes_get(self, count_ptr, size_ptr):
        return self._sizes(self.env, count_ptr, size_ptr)

    def environ_get(self, environ, buf):
        return self._get(self.env, environ, buf)

    # -- file descriptors (stdio only) -------------------------------------------------
    def _iovs(self, iovs, n):
        for i in range(n):
            yield self.mem.u32(iovs + 8 * i), self.mem.u32(iovs + 8 * i + 4)

    def fd_write(self, fd, iovs, n, nwritten):
        if fd not in self.out:
            return EBADF
        data = b"".join(self.mem.read(p, ln) for p, ln in self._iovs(iovs, n))
        self.out[fd](data)
        self.mem.put(nwritten, "I", len(data))
        return SUCCESS

    def fd_read(self, fd, iovs, n, nread):
        if fd != 0:
            return EBADF
        total = 0
        for p, ln in self._iovs(iovs, n):
            chunk = self.stdin[self.stdin_pos:self.stdin_pos + ln]
            self.mem.write(p, chunk)
            self.stdin_pos += len(chunk)
            total += len(chunk)
            if len(chunk) < ln:
                break
        self.mem.put(nread, "I", total)
        return SUCCESS

    def fd_close(self, fd):
        return SUCCESS if fd in (0, 1, 2) else EBADF

    def fd_seek(self, fd, offset, whence, newoffset):
        return ESPIPE if fd in (0, 1, 2) else EBADF

    def fd_tell(self, fd, offset):
        return ESPIPE if fd in (0, 1, 2) else EBADF

    def fd_sync(self, fd):
        return SUCCESS if fd in (0, 1, 2) else EBADF

    def fd_fdstat_get(self, fd, buf):
        if fd not in (0, 1, 2):
            return EBADF
        self.mem.put(buf, "BxHxxxxQQ", FT_CHARACTER_DEVICE, 0, RIGHTS_ALL, RIGHTS_ALL)
        return SUCCESS

    def fd_fdstat_set_flags(self, fd, flags):
        return SUCCESS if fd in (0, 1, 2) else EBADF

    def fd_filestat_get(self, fd, buf):
        if fd not in (0, 1, 2):
            return EBADF
        self.mem.put(buf, "QQBxxxxxxxQQQQQ", 0, 0, FT_CHARACTER_DEVICE, 1, 0, 0, 0, 0)
        return SUCCESS

    def fd_prestat_get(self, fd, buf):
        return EBADF                                   # no preopened directories

    def fd_prestat_dir_name(self, fd, path, n):
        return EBADF

    def path_open(self, *a):
        return ENOTCAPABLE

    def path_filestat_get(self, *a):
        return ENOTCAPABLE

    def path_create_directory(self, *a):
        return ENOTCAPABLE

    def path_unlink_file(self, *a):
        return ENOTCAPABLE

    def path_remove_directory(self, *a):
        return ENOTCAPABLE

    def path_rename(self, *a):
        return ENOTCAPABLE

    def path_readlink(self, *a):
        return ENOTCAPABLE

    def fd_readdir(self, *a):
        return EBADF

    # -- time, randomness, scheduling, exit ---------------------------------------------
    def clock_res_get(self, clock_id, res):
        if clock_id > 3:
            return EINVAL
        self.mem.put(res, "Q", 1000)
        return SUCCESS

    def clock_time_get(self, clock_id, precision, out):
        if clock_id > 3:
            return EINVAL
        t = self.clock() if clock_id == 0 else time.monotonic_ns()
        self.mem.put(out, "Q", t & (1 << 64) - 1)
        return SUCCESS

    def random_get(self, buf, n):
        self.mem.write(buf, self.random(n))
        return SUCCESS

    def sched_yield(self):
        return SUCCESS

    def poll_oneoff(self, subs, events, n, nevents):
        """Clock subscriptions only (sleep); each one fires."""
        out = 0
        wait = 0
        for i in range(n):
            s = subs + 48 * i
            userdata, tag = struct.unpack("<QB", self.mem.read(s, 9))
            if tag != 0:                               # fd_read / fd_write: not supported
                err = ENOTCAPABLE
            else:
                cid, timeout, _, flags = struct.unpack("<IxxxxQQH", self.mem.read(s + 16, 26))
                if flags & 1:                          # absolute
                    timeout = max(0, timeout - (self.clock() if cid == 0 else time.monotonic_ns()))
                wait = max(wait, timeout)
                err = SUCCESS
            self.mem.put(events + 32 * out, "QHBxxxxx", userdata, err, tag)
            self.mem.write(events + 32 * out + 16, bytes(16))
            out += 1
        if wait:
            time.sleep(wait / 1e9)
        self.mem.put(nevents, "I", out)
        return SUCCESS

    def proc_exit(self, code):
        self.exit_code = code
        raise ProcExit(code)

    def proc_raise(self, sig):
        return ENOSYS


FUNCS = [n for n in vars(Wasi) if not n.startswith("_") and n not in ("bind", "imports", "grant")]


# ----------------------------------------------------------------- running a program
def _grants(img, wasi: Wasi) -> dict[str, Callable]:
    out = {}
    for im in img.imports:
        f = wasi.grant(im.module, im.name)
        if f is not None:
            out[f"{im.module}.{im.name}"] = f
    return out


def _entry(img) -> str:
    """A wasip1 command's `_start`, or a WASI 0.2 program's wasi:cli/run (R3)."""
    return img.component.run if img.component is not None else "_start"


def _status(img, results) -> int:
    """wasi:cli/run returns result<_, _>: Ok exits 0, Err 1 (as Wasmtime)."""
    return 1 if img.component is not None and results and results[0] & 0xFF else 0


def run_model(module, wasi: Wasi, max_pages: int = 256, **kw) -> int:
    """Run a wasip1 command (its `_start`) or a WASI 0.2 program (wasi:cli/run) on
    the reference model; returns the exit status. `module`: Wasm, or an Image."""
    from .convert import convert
    from .model import Context
    img = convert(bytes(module)) if isinstance(module, (bytes, bytearray)) else module
    by = {f"{im.module}.{im.name}": im.wasm_index for im in img.imports}
    ctx = Context(img, imports={by[k]: f for k, f in _grants(img, wasi).items()},
                  max_pages=max_pages, **kw)
    wasi.bind(ModelMemory(ctx), ctx.call_nested)
    try:
        return _status(img, ctx.invoke(_entry(img), []))
    except ProcExit as e:
        return e.code


def load_device(wpu, module, wasi: Wasi, max_pages: int = 256, stack_slots: int = 2048,
                call_depth: int = 128, ctx: int | None = None):
    """Instantiate a wasip1 command in a hardware context (not started)."""
    from .convert import convert
    from .device import Program
    img = convert(bytes(module)) if isinstance(module, (bytes, bytearray)) else module
    p = Program(wpu, img, imports=_grants(img, wasi), max_pages=max_pages,
                stack_slots=stack_slots, call_depth=call_depth, ctx=ctx)
    wasi.bind(DeviceMemory(p.dev), p.call_nested)
    return p


def start_device(p, wasi: Wasi, budget: int = 1 << 40) -> int:
    """Run the loaded command's `_start`; returns its exit status."""
    from .device import S_READY
    try:
        return _status(p.image, p.invoke(_entry(p.image)))
    except ProcExit as e:
        p.dev.set("STATE", S_READY)          # it stopped in the host call: end it
        return e.code


def run_device(wpu, module, wasi: Wasi, max_pages: int = 256, stack_slots: int = 2048,
               call_depth: int = 128, ctx: int | None = None, keep: bool = False):
    """Run a wasip1 command in a hardware context; returns (exit status, Program).
    The context is freed unless `keep`."""
    p = load_device(wpu, module, wasi, max_pages, stack_slots, call_depth, ctx)
    code = start_device(p, wasi)
    if not keep:
        p.close()
    return code, p
