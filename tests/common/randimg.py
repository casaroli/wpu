"""Random WPU images for "no escape" fuzzing of the RTL (M2).

These images do NOT come from the converter: they are what a malicious or broken
converter could produce (D-008). Instructions are mostly well-formed, with random
fields that stray past every limit (locals, globals, stack, call depth, memory,
table, code bounds), plus raw garbage words. The RTL must agree with the model on
every retired instruction and trap, and its "no escape" assertions must never fire.
"""

from __future__ import annotations

import random

from wpu import isa
from wpu.image import I32, I64, NULL_PC, DataSegment, Func, FuncType, Global, Image, Import

from .record import Call, Record

# Every opcode but the waits: a wait that blocks needs another thread to wake it (the
# thread tests cover it; random images run one context alone)
OPS = sorted((o for o in isa.OPS.values()
              if o.name not in ("MEMORY_ATOMIC_WAIT32", "MEMORY_ATOMIC_WAIT64")),
             key=lambda o: o.code)
# Atomics are a quarter of the opcodes but would be a quarter of every image: most
# trap at once (random addresses), so few images would reach anything deeper. They
# make up about 1 in 20 instructions instead.
ATOMICS = [o for o in OPS if o.cls in (isa.Cls.ATOM, isa.Cls.RMW)]
PLAIN = [o for o in OPS if o.cls not in (isa.Cls.ATOM, isa.Cls.RMW)]
FLT_UNARY = ("ABS", "NEG", "CEIL", "FLOOR", "TRUNC", "NEAREST", "SQRT")


def _small(rng: random.Random, hi: int) -> int:
    r = rng.random()
    if r < 0.8:
        return rng.randrange(0, hi + 1)
    if r < 0.95:
        return rng.randrange(0, 4 * hi + 8)
    return rng.getrandbits(32)


def generate(seed: int) -> tuple[Image, Record]:
    rng = random.Random(seed)
    nfuncs = rng.randrange(1, 6)
    n_globals = rng.randrange(0, 5)
    table_size = rng.randrange(0, 8)
    pages = rng.randrange(0, 3)
    max_pages = pages + rng.randrange(0, 3)
    types = [FuncType(tuple(rng.choice((I32, I64)) for _ in range(rng.randrange(0, 3))),
                      tuple(rng.choice((I32, I64)) for _ in range(rng.randrange(0, 2))))
             for _ in range(4)]
    n_imports = rng.randrange(0, 3)
    imports = [Import(i, rng.randrange(len(types)), "h", f"f{i}") for i in range(n_imports)]

    # Lay the functions out first (sizes unknown), then fill in targets.
    words: list[tuple[int, int, int, int] | int] = []   # (w0, b, imm) insns or raw words
    entries: list[int] = []
    insn_pcs: list[int] = []
    pending: list[tuple[int, str]] = []                  # (index into words, kind)
    pc = 0

    def emit(name, k=0, a=0, b=0, imm=0):
        nonlocal pc
        enc = isa.encode(name, k=k, a=a, b=b & 0xFFFFFFFF, imm64=imm)
        insn_pcs.append(pc)
        words.append(enc)
        pc += len(enc)
        return len(words) - 1

    ftypes = [rng.randrange(len(types)) for _ in range(nfuncs)]

    def effect(o, k, a, b):
        """(pops, pushes) of an instruction, for height-aware generation."""
        n, c = o.name, o.cls
        if c == isa.Cls.ALU:
            return (1, 1) if (o.op & 31) < 3 else (2, 1)
        if c == isa.Cls.CMP:
            return (1, 1) if (o.op & 31) == 0 else (2, 1)
        if c in (isa.Cls.CONV, isa.Cls.LOAD, isa.Cls.FCV):
            return 1, 1
        if c == isa.Cls.FLT:
            return (1, 1) if n.split("_", 1)[1] in FLT_UNARY else (2, 1)
        if c == isa.Cls.STORE:
            return 2, 0
        if c == isa.Cls.RMW:
            return 2, 1
        if c == isa.Cls.ATOM:                     # load, store, cmpxchg, -, notify, fence
            return ((1, 1), (2, 0), (3, 1), (3, 1), (2, 1), (0, 0))[o.op >> 3]
        return {"LOCAL_GET": (0, 1), "LOCAL_SET": (1, 0), "LOCAL_TEE": (1, 1),
                "GLOBAL_GET": (0, 1), "GLOBAL_SET": (1, 0), "I32_CONST": (0, 1),
                "I64_CONST": (0, 1), "DROP": (1, 0), "SELECT": (3, 1),
                "BR_IF": (1, 0), "BR_UNLESS": (1, 0), "BR_TABLE": (1, 0),
                "MEMORY_SIZE": (0, 1), "MEMORY_GROW": (1, 1), "HOSTCALL": (a, k),
                "CALL_INDIRECT": (1, 0), "RETURN_CALL": (k, 0),
                "RETURN_CALL_INDIRECT": (k + 1, 0), "MEMORY_COPY": (3, 0),
                "MEMORY_FILL": (3, 0)}.get(n, (0, 0))

    func_pcs: list[list[int]] = []
    for f in range(nfuncs):
        entries.append(pc)
        first_insn = len(insn_pcs)
        ft = types[ftypes[f]]
        nparams = len(ft.params) if rng.random() < 0.9 else _small(rng, 3)
        nparams = min(nparams, 0xFFFF)
        nlocals = rng.randrange(0, 5) if rng.random() < 0.97 else rng.getrandbits(32)
        nres = len(ft.results) if rng.random() < 0.9 else rng.randrange(0, 3)
        emit("ENTER", nres & 15, nparams, nlocals)
        nloc = nparams + (nlocals if nlocals < 16 else 0)
        h = 0                                             # operand height (straight line)
        for _ in range(rng.randrange(3, 60)):
            if rng.random() < 0.02:                       # raw garbage
                v = rng.getrandbits(32)
                words.append(v.to_bytes(4, "little"))
                pc += 4
                continue
            hostile = rng.random() < 0.1
            for _ in range(20):                           # prefer ops that fit the height
                o = rng.choice(ATOMICS if rng.random() < 0.05 else PLAIN)
                k, a, b, imm = rng.randrange(0, 4), 0, 0, 0
                if o.name == "HOSTCALL":
                    a, k = rng.randrange(0, 3), rng.randrange(0, 2)
                pops, _ = effect(o, k, a, b)
                if hostile or pops <= h:
                    break
            else:                                         # nothing fits: push instead
                o, k = isa.OPS["I32_CONST"], 0
            n = o.name
            if n in ("ENTER", "UNREACHABLE", "BRK") and not hostile and rng.random() < 0.8:
                o, n = isa.OPS["NOP"], "NOP"
            if n in ("BR", "BR_IF", "BR_UNLESS"):
                a = rng.randrange(0, 3) if rng.random() < 0.5 else 0
                i = emit(n, k if a else 0, a, 0)
                pending.append((i, f))
                h = max(0, h - effect(o, k, a, b)[0])
                continue
            if n == "BR_TABLE":
                cnt = rng.randrange(0, 4)
                emit(n, 0, 0, cnt if rng.random() < 0.9 else cnt + rng.randrange(1, 5))
                for _ in range(cnt + 1):
                    i = emit("BR", 0, 0, 0)               # entry: same format as BR
                    insn_pcs.pop()
                    pending.append((i, f))
                h = max(0, h - 1)
                continue
            if n == "CALL":
                i = emit(n, 0, 0, 0)
                pending.append((i, "entry"))
                continue
            if n == "RETURN_CALL":                        # K: the arguments it moves
                i = emit(n, rng.randrange(0, 4) if rng.random() < 0.9 else 15, 0, 0)
                pending.append((i, "entry"))
                h = 0
                continue
            if n in ("LOCAL_GET", "LOCAL_SET", "LOCAL_TEE"):
                b = _small(rng, max(nloc - 1, 0)) if hostile else rng.randrange(0, max(nloc, 1))
            elif n in ("GLOBAL_GET", "GLOBAL_SET"):
                b = _small(rng, n_globals) if hostile else rng.randrange(0, max(n_globals, 1))
            elif n == "HOSTCALL":
                b = _small(rng, n_imports + 1)
            elif n in ("CALL_INDIRECT", "RETURN_CALL_INDIRECT"):
                b = rng.randrange(0, len(types) + 1)
            elif n == "RETURN":
                k = nres if rng.random() < 0.7 else rng.randrange(0, 4)
            elif n == "I32_CONST":
                b = rng.choice((0, 1, 2, 7, 8, 64, 100, 1000, 65532, 0x10000, 0xFFFFFFFF,
                                rng.getrandbits(32), rng.randrange(0, 70000),
                                rng.randrange(0, 256)))
            elif n == "I64_CONST":
                imm = rng.choice((0, 1, 63, 1 << 63, (1 << 64) - 1, rng.getrandbits(64)))
            elif o.cls == isa.Cls.BLK and not hostile:    # mostly operands that fit
                base = rng.choice((0, 100, 65300, rng.randrange(0, 65000)))
                for v in (base + rng.randrange(0, 200), base + rng.randrange(0, 200),
                          rng.choice((0, 3, rng.randrange(0, 40), rng.randrange(0, 300)))):
                    emit("I32_CONST", 0, 0, v)
                h += 3
            elif o.cls in (isa.Cls.LOAD, isa.Cls.STORE):
                b = rng.choice((0, 0, 1, 3, 16, 65530, 65536, rng.getrandbits(32)))
            elif n == "ENTER":
                a, b = rng.randrange(0, 3), rng.randrange(0, 3)
            emit(n, k, a, b, imm)
            pops, pushes = effect(o, k, a, b)
            h = max(0, h - pops) + pushes
        if f == nfuncs - 1 and rng.random() < 0.3:
            # end the code with a br_table whose entries lie past the end of the code
            emit("I32_CONST", 0, 0, rng.choice((0, 1, 5, 0xFFFFFFFF)))
            emit("BR_TABLE", 0, 0, rng.randrange(1, 50))
        else:
            for _ in range(max(0, nres - h)):
                emit("I32_CONST", 0, 0, rng.randrange(0, 100))
            emit("RETURN", nres & 15)
        func_pcs.append(insn_pcs[first_insn + 1:])

    # Patch branch and call targets: usually real instruction starts.
    code_len = pc
    out = []
    for i, w in enumerate(words):
        out.append(bytearray(w))
    for i, kind in pending:
        if kind == "entry" and rng.random() < 0.85:
            t = rng.choice(entries)
        elif kind != "entry" and func_pcs[kind] and rng.random() < 0.8:
            t = rng.choice(func_pcs[kind])
        elif rng.random() < 0.85:
            t = rng.choice(insn_pcs)
        else:
            t = rng.choice((code_len, code_len - 4, code_len + 8, 2, 0xFFFFFFF8,
                            rng.getrandbits(32)))
        out[i][4:8] = (t & 0xFFFFFFFF).to_bytes(4, "little")
    code = b"".join(out)

    funcs = [Func(n_imports + j, e, ftypes[j], 0, 0, 0, 0)
             for j, e in enumerate(entries)]
    if rng.random() < 0.2:                               # an "entry" that is not an ENTER
        funcs.append(Func(n_imports + nfuncs, rng.choice(insn_pcs), 0, 0, 0, 0, 0))
    table = []
    for _ in range(table_size):
        r = rng.random()
        if r < 0.2:
            table.append((NULL_PC, 0xFFFF))
        elif r < 0.85:
            table.append((rng.choice(entries), rng.randrange(len(types))))
        else:
            table.append((rng.choice(insn_pcs + [code_len, 3]), rng.randrange(len(types))))
    img = Image(code=code, types=types, funcs=funcs, imports=imports)
    if table_size:
        from wpu.image import ElemSegment
        img.table_size = table_size
        img.table_max = table_size
        img.elems = [ElemSegment(0, table)]
    img.memory = (pages, max_pages) if rng.random() < 0.9 else None
    if img.memory and pages:
        img.data = [DataSegment(rng.randrange(0, 64), bytes(rng.getrandbits(8)
                                                             for _ in range(rng.randrange(1, 32))))]
    img.globals = [Global(rng.choice((I32, I64)), True, rng.getrandbits(32)) for _ in range(n_globals)]

    calls = []
    callable_ = [f.wasm_index for f in funcs]
    for _ in range(rng.randrange(1, 6)):
        fi = rng.choice(callable_)
        f = img.func_by_wasm_index(fi)
        args = [rng.choice((0, 1, 2, 3, 0xFFFFFFFF, rng.getrandbits(64)))
                for _ in types[f.type_id].params]
        calls.append(Call(fi, args, rng.choice((200, 1000, 3000))))
    keys = list(range(n_imports + 1))                     # one more than declared
    cap = rng.getrandbits(n_imports + 1) if rng.random() < 0.5 else (1 << (n_imports + 1)) - 1
    rec = Record(f"randimg seed {seed}", img.to_bytes(), [], keys, cap,
                 rng.choice((3, 5, 8, 12, 16, 64, 1024)), rng.choice((1, 2, 4, 16, 64)), max_pages, None,
                 calls, [])
    return img, rec


def host_functions(seed: int, keys):
    """Deterministic host functions for random images (same on both sides)."""
    def make(k):
        def f(args):
            h = hash((seed, k, tuple(args))) & 0xFFFF_FFFF_FFFF
            return [h, h ^ 0x5555]
        return f
    return {k: make(k) for k in keys}
