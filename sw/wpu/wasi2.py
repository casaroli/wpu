"""WASI 0.2 in the manager (R3, D-096): the functions a wasm32-wasip2 program imports.

A WASI 0.2 program is a component; the converter turns it into its program module
(sw/wpu/component.py), whose imports are named after the functions they lower:
module "wasi:io/streams@0.2.12", name "[method]output-stream.write". Each one here is
that function with the canonical ABI's lowering written out (the flat parameters;
results that do not fit one value go through a return pointer, the last parameter):

- resources (`output-stream`, `pollable`, ...) are handles into one table per
  instance; a handle of the wrong type, or one already dropped, traps;
- a returned list or string is put in the program's memory where its
  `cabi_realloc` says: the manager calls the program from inside the host call
  (D-095), through the `call` it is bound with.

The state (arguments, environment, stdin, the output streams, the clocks and the
random source) is preview 1's (`Wasi`), so one object serves either kind of program.
Any version 0.2.x of an interface is accepted: 0.2's minor versions only add.
"""

from __future__ import annotations

import struct
import time
from typing import Callable

from .bulk import BulkTrap
from .wasi import ProcExit, Wasi

# stream-error's cases, result's and option's discriminants
OK, ERR = 0, 1
NONE, SOME = 0, 1
LAST_OPERATION_FAILED, CLOSED = 0, 1
WRITE_PERMIT = 1 << 16          # check-write: what a write may be (the program asks again)


class AbiTrap(BulkTrap):
    """The canonical ABI traps the call (a bad handle, a bad pointer): the program
    traps, as in Wasmtime."""

    def __init__(self, why: str):
        super().__init__("UNREACHABLE")
        self.why = why


def _iface(module: str) -> str | None:
    """"wasi:io/streams@0.2.12" -> "wasi:io/streams"; None if not a 0.2 interface."""
    name, _, ver = module.partition("@")
    return name if name.startswith("wasi:") and ver.startswith("0.2.") else None


class Wasi2(Wasi):
    """WASI 0.2 (and preview 1) state of one program instance. `bind(memory, call)`:
    `call(export, args)` runs one of the program's functions in its context while it
    is in a host call (D-095), and returns its results."""

    def __init__(self, *a, realloc: str = "cabi_realloc", **kw):
        super().__init__(*a, **kw)
        self.realloc_name = realloc
        self.call: Callable[[str, list[int]], list[int]] | None = None
        self.handles: list = [None]          # 0 is never a handle
        self.free: list[int] = []
        self.in_realloc = False             # the program's cabi_realloc runs (D-095)
        # the signal that asks the program to end, once it has come (else 0); None: none
        # can come (D-102)
        self.signal: Callable[[], int] | None = None

    def bind(self, memory, call=None) -> None:
        super().bind(memory)
        self.call = call

    # ------------------------------------------------------------------ binding
    def grant(self, module: str, name: str) -> Callable[[list[int]], list[int]] | None:
        iface = _iface(module)
        if iface is None:
            return super().grant(module, name)
        f = P2.get((iface, name))
        if f is None:
            return None
        key = f"{iface}.{name}"

        def host(args: list[int]) -> list[int]:
            if self.in_realloc:             # cabi_realloc may not leave its component
                raise AbiTrap(f"{key} called from cabi_realloc")
            self.calls[key] = self.calls.get(key, 0) + 1
            r = f(self, *args)
            return [] if r is None else [r]
        return host

    # ------------------------------------------------------------------ resources
    def new(self, kind: str, obj=None) -> int:
        if self.free:
            h = self.free.pop()
            self.handles[h] = (kind, obj)
        else:
            h = len(self.handles)
            self.handles.append((kind, obj))
        return h

    def get(self, h: int, kind: str):
        e = self.handles[h] if 0 < h < len(self.handles) else None
        if e is None or e[0] != kind:
            raise AbiTrap(f"handle {h} is not a live {kind}")
        return e[1]

    def drop(self, h: int, kind: str) -> None:
        self.get(h, kind)
        self.handles[h] = None
        self.free.append(h)

    # ------------------------------------------------------------------ lowering
    def alloc(self, align: int, size: int) -> int:
        """cabi_realloc(0, 0, align, size) in the program (D-095)."""
        if self.call is None:
            raise AbiTrap("the program cannot be called (no realloc)")
        self.in_realloc = True
        try:
            p = self.call(self.realloc_name, [0, 0, align, size])[0] & 0xFFFF_FFFF
        finally:
            self.in_realloc = False
        if p % align or p + size > self.mem.size():
            raise AbiTrap(f"cabi_realloc gave {p:#x} for {size} bytes (align {align})")
        return p

    def put_bytes(self, data: bytes, align: int = 1) -> tuple[int, int]:
        p = self.alloc(align, len(data))
        self.mem.write(p, data)
        return p, len(data)

    def put_list(self, elems: list[bytes], align: int) -> tuple[int, int]:
        """A list of fixed-size elements, already laid out."""
        return self.put_bytes(b"".join(elems), align)[0], len(elems)

    def put_strings(self, items: list[bytes], per: int = 1) -> tuple[int, int]:
        """A list of strings, `per` to an element: the list is allocated first, then
        its strings in order (the canonical ABI's order)."""
        p = self.alloc(4, 8 * len(items))
        for i, x in enumerate(items):
            self.mem.put(p + 8 * i, "II", *self.put_bytes(x))
        return p, len(items) // per

    def stream_error(self, ret: int, at: int, closed: bool = True) -> None:
        self.mem.put(ret, "B", ERR)
        self.mem.put(ret + at, "BxxxI", CLOSED if closed else LAST_OPERATION_FAILED, 0)


class Wasi2Part(Wasi2):
    """The WASI state of one program of a composition (R3 step B): handles, memory and
    calls of its own; the rest (arguments, stdin's position, the streams) the whole's."""

    def __init__(self, whole: Wasi2):
        self.whole = whole
        self.realloc_name = whole.realloc_name
        self.mem = self.call = None
        self.handles, self.free, self.in_realloc = [None], [], False
        self.lent: dict[int, object] = {}     # borrowed handles: the call each is of

    def __getattr__(self, name: str):          # (only what this object has not)
        return getattr(self.whole, name)

    # a WASI resource another program lent: used like one's own; dropping the handle
    # leaves the resource (compose.Part keeps the count)
    def get(self, h: int, kind):
        e = self.handles[h] if 0 < h < len(self.handles) else None
        return e[1] if e is not None and e[0] == ("borrow", kind) else super().get(h, kind)

    def drop(self, h: int, kind):
        if h in self.lent:
            self.get(h, kind)
            del self.lent[h]
            kind = self.handles[h][0]
        return super().drop(h, kind)

    @property
    def stdin_pos(self):
        return self.whole.stdin_pos

    @stdin_pos.setter
    def stdin_pos(self, v):
        self.whole.stdin_pos = v

    @property
    def exit_code(self):
        return self.whole.exit_code

    @exit_code.setter
    def exit_code(self, v):
        self.whole.exit_code = v


def _p2(table: dict):
    def reg(iface: str, name: str):
        def deco(f):
            table[(iface, name)] = f
            return f
        return deco
    return reg


P2: dict[tuple[str, str], Callable] = {}
fn = _p2(P2)


# ---------------------------------------------------------------------- wasi:cli
@fn("wasi:cli/environment", "get-arguments")
def _get_arguments(w: Wasi2, ret):
    w.mem.put(ret, "II", *w.put_strings(w.args))


@fn("wasi:cli/environment", "get-environment")
def _get_environment(w: Wasi2, ret):
    kv = [x.partition(b"=") for x in w.env]
    w.mem.put(ret, "II", *w.put_strings([s for k, _, v in kv for s in (k, v)], 2))


@fn("wasi:cli/environment", "initial-cwd")
def _initial_cwd(w: Wasi2, ret):
    w.mem.put(ret, "B", NONE)


@fn("wasi:cli/exit", "exit")
def _exit(w: Wasi2, status):
    w.exit_code = 0 if status == OK else 1
    raise ProcExit(w.exit_code)


@fn("wasi:cli/exit", "exit-with-code")
def _exit_with_code(w: Wasi2, code):
    w.exit_code = code & 0xFF
    raise ProcExit(w.exit_code)


@fn("wasi:cli/stdin", "get-stdin")
def _get_stdin(w: Wasi2):
    return w.new("input-stream", 0)


@fn("wasi:cli/stdout", "get-stdout")
def _get_stdout(w: Wasi2):
    return w.new("output-stream", 1)


@fn("wasi:cli/stderr", "get-stderr")
def _get_stderr(w: Wasi2):
    return w.new("output-stream", 2)


for _which in ("stdin", "stdout", "stderr"):
    # not a terminal (as Wasmtime when the stream is not one)
    fn(f"wasi:cli/terminal-{_which}", f"get-terminal-{_which}")(
        lambda w, ret: w.mem.put(ret, "B", NONE))
fn("wasi:cli/terminal-input", "[resource-drop]terminal-input")(
    lambda w, h: w.drop(h, "terminal-input"))
fn("wasi:cli/terminal-output", "[resource-drop]terminal-output")(
    lambda w, h: w.drop(h, "terminal-output"))


# ----------------------------------------------------------------------- wasi:io
fn("wasi:io/error", "[resource-drop]error")(lambda w, h: w.drop(h, "error"))


@fn("wasi:io/error", "[method]error.to-debug-string")
def _error_debug(w: Wasi2, h, ret):
    msg = str(w.get(h, "error")).encode()
    w.mem.put(ret, "II", *w.put_bytes(msg))


def _read(w: Wasi2, h, n, ret):
    """input-stream.read and blocking-read: stdin is all there (non-blocking either way)."""
    if w.get(h, "input-stream") != 0:
        raise AbiTrap("not stdin")
    if w.stdin_pos >= len(w.stdin) and n > 0:
        w.stream_error(ret, 4)
        return
    chunk = w.stdin[w.stdin_pos:w.stdin_pos + min(n, 1 << 20)]
    w.stdin_pos += len(chunk)
    p, ln = w.put_bytes(chunk)
    w.mem.put(ret, "BxxxII", OK, p, ln)


fn("wasi:io/streams", "[method]input-stream.read")(_read)
fn("wasi:io/streams", "[method]input-stream.blocking-read")(_read)


def _skip(w: Wasi2, h, n, ret):
    if w.get(h, "input-stream") != 0:
        raise AbiTrap("not stdin")
    if w.stdin_pos >= len(w.stdin) and n > 0:
        w.stream_error(ret, 8)
        return
    k = min(n, len(w.stdin) - w.stdin_pos)
    w.stdin_pos += k
    w.mem.put(ret, "BxxxxxxxQ", OK, k)


fn("wasi:io/streams", "[method]input-stream.skip")(_skip)
fn("wasi:io/streams", "[method]input-stream.blocking-skip")(_skip)
fn("wasi:io/streams", "[method]input-stream.subscribe")(
    lambda w, h: (w.get(h, "input-stream"), w.new("pollable", None))[1])
fn("wasi:io/streams", "[resource-drop]input-stream")(lambda w, h: w.drop(h, "input-stream"))


@fn("wasi:io/streams", "[method]output-stream.check-write")
def _check_write(w: Wasi2, h, ret):
    w.get(h, "output-stream")
    w.mem.put(ret, "BxxxxxxxQ", OK, WRITE_PERMIT)


def _write(w: Wasi2, h, ptr, n, ret):
    fd = w.get(h, "output-stream")
    w.out[fd](w.mem.read(ptr, n))
    w.mem.put(ret, "B", OK)


fn("wasi:io/streams", "[method]output-stream.write")(_write)
fn("wasi:io/streams", "[method]output-stream.blocking-write-and-flush")(_write)


def _flush(w: Wasi2, h, ret):
    w.get(h, "output-stream")
    w.mem.put(ret, "B", OK)


fn("wasi:io/streams", "[method]output-stream.flush")(_flush)
fn("wasi:io/streams", "[method]output-stream.blocking-flush")(_flush)


def _write_zeroes(w: Wasi2, h, n, ret):
    fd = w.get(h, "output-stream")
    w.out[fd](bytes(n))
    w.mem.put(ret, "B", OK)


fn("wasi:io/streams", "[method]output-stream.write-zeroes")(_write_zeroes)
fn("wasi:io/streams", "[method]output-stream.blocking-write-zeroes-and-flush")(_write_zeroes)
fn("wasi:io/streams", "[method]output-stream.subscribe")(
    lambda w, h: (w.get(h, "output-stream"), w.new("pollable", None))[1])
fn("wasi:io/streams", "[resource-drop]output-stream")(lambda w, h: w.drop(h, "output-stream"))


# a pollable: None (always ready) or a monotonic deadline in ns
def _ready(deadline) -> bool:
    return deadline is None or time.monotonic_ns() >= deadline


@fn("wasi:io/poll", "[method]pollable.ready")
def _pollable_ready(w: Wasi2, h):
    return int(_ready(w.get(h, "pollable")))


@fn("wasi:io/poll", "[method]pollable.block")
def _pollable_block(w: Wasi2, h):
    d = w.get(h, "pollable")
    if d is not None:
        time.sleep(max(0, d - time.monotonic_ns()) / 1e9)


@fn("wasi:io/poll", "poll")
def _poll(w: Wasi2, ptr, n, ret):
    if n == 0:
        raise AbiTrap("poll of an empty list")
    hs = struct.unpack(f"<{n}I", w.mem.read(ptr, 4 * n))
    ds = [w.get(h, "pollable") for h in hs]
    if not any(_ready(d) for d in ds):
        first = min(d for d in ds if d is not None)
        time.sleep(max(0, first - time.monotonic_ns()) / 1e9)
    ready = [struct.pack("<I", i) for i, d in enumerate(ds) if _ready(d)]
    w.mem.put(ret, "II", *w.put_list(ready, 4))


fn("wasi:io/poll", "[resource-drop]pollable")(lambda w, h: w.drop(h, "pollable"))


# ------------------------------------------------------------------- wasi:clocks
fn("wasi:clocks/monotonic-clock", "now")(lambda w: time.monotonic_ns())
fn("wasi:clocks/monotonic-clock", "resolution")(lambda w: 1)
fn("wasi:clocks/monotonic-clock", "subscribe-instant")(lambda w, t: w.new("pollable", t))
fn("wasi:clocks/monotonic-clock", "subscribe-duration")(
    lambda w, d: w.new("pollable", time.monotonic_ns() + d))


@fn("wasi:clocks/wall-clock", "now")
def _wall_now(w: Wasi2, ret):
    t = w.clock()
    w.mem.put(ret, "QI", t // 1_000_000_000, t % 1_000_000_000)


@fn("wasi:clocks/wall-clock", "resolution")
def _wall_res(w: Wasi2, ret):
    w.mem.put(ret, "QI", 0, 1)


# ------------------------------------------------------------------- wasi:random
@fn("wasi:random/random", "get-random-bytes")
def _random_bytes(w: Wasi2, n, ret):
    w.mem.put(ret, "II", *w.put_bytes(w.random(n)))


fn("wasi:random/random", "get-random-u64")(
    lambda w: int.from_bytes(w.random(8), "little"))
fn("wasi:random/insecure", "get-insecure-random-bytes")(_random_bytes)
fn("wasi:random/insecure", "get-insecure-random-u64")(
    lambda w: int.from_bytes(w.random(8), "little"))


@fn("wasi:random/insecure-seed", "insecure-seed")
def _insecure_seed(w: Wasi2, ret):
    w.mem.write(ret, w.random(16))


# --------------------------------------------------------------- wasi:filesystem
# No file system in this manager (as preview 1 here): no preopened directories.
@fn("wasi:filesystem/preopens", "get-directories")
def _get_directories(w: Wasi2, ret):
    w.mem.put(ret, "II", *w.put_list([], 4))


@fn("wasi:filesystem/types", "filesystem-error-code")
def _fs_error_code(w: Wasi2, h, ret):
    w.get(h, "error")
    w.mem.put(ret, "B", NONE)
