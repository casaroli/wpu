"""Differential fuzzing: random integer-only modules from `wasm-tools smith`, run on
Wasmtime and on converter + reference model, which must agree on everything.

    .venv/bin/python -m tests.common.fuzz --count 2000      # long run
Failures are saved to build/fuzz/<seed>.wasm with a .txt explaining the mismatch.
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

import wasmtime  # noqa: E402

from common.diff import compare  # noqa: E402
from wpu.convert import ConvertError, parse  # noqa: E402

SMITH_V0 = [
    "--allow-floats", "false", "--simd-enabled", "false", "--relaxed-simd-enabled", "false",
    "--bulk-memory-enabled", "false", "--reference-types-enabled", "false",
    "--multi-value-enabled", "false", "--saturating-float-to-int-enabled", "false",
    "--sign-extension-ops-enabled", "true", "--tail-call-enabled", "false",
    "--exceptions-enabled", "false", "--gc-enabled", "false", "--threads-enabled", "false",
    "--memory64-enabled", "false", "--custom-page-sizes-enabled", "false",
    "--extended-const-enabled", "false", "--wide-arithmetic-enabled", "false",
    "--compact-imports-enabled", "false",
    "--max-memories", "1", "--max-tables", "1", "--max-imports", "0",
    "--max-memory32-bytes", str(16 * 65536), "--max-table-elements", "1000",
    "--export-everything", "true", "--ensure-termination", "--fuel", "3000",
    "--min-funcs", "4", "--max-funcs", "30", "--max-instructions", "4000",
]

ARG_POOL = [0, 1, 2, 7, 31, 32, 63, 64, 0xFF, 0x7FFF_FFFF, 0x8000_0000, 0xFFFF_FFFF,
            0x7FFF_FFFF_FFFF_FFFF, 0x8000_0000_0000_0000, 0xFFFF_FFFF_FFFF_FFFF]


def make_module(seed: int) -> bytes | None:
    """A random v0 module with at least one function body (smith sometimes returns
    nearly empty modules; retry deterministically from the seed)."""
    for attempt in range(8):
        wasm = _smith(seed * 8 + attempt)
        if wasm is not None and len(parse(wasm).bodies) > 0:
            return wasm
    return None


def _smith(seed: int) -> bytes | None:
    rng = random.Random(seed)
    extra = ["--min-uleb-size", str(rng.choice([1, 1, 1, 2, 5])),
             # Half the modules avoid traps, so execution goes deep instead of stopping early.
             "--disallow-traps", rng.choice(["true", "false"])]
    r = subprocess.run(["wasm-tools", "smith", *SMITH_V0, *extra],
                       input=rng.randbytes(rng.choice([4096, 16384, 65536])),
                       capture_output=True)
    return r.stdout if r.returncode == 0 else None


def calls_for(wasm: bytes, seed: int) -> list[tuple[str, list[int]]]:
    rng = random.Random(seed ^ 0x5EED)
    module = wasmtime.Module(wasmtime.Engine(), wasm)
    calls = []
    for e in module.exports:
        if isinstance(e.type, wasmtime.FuncType):
            for _ in range(3):
                args = [rng.choice(ARG_POOL) if rng.random() < 0.5 else rng.getrandbits(64)
                        for _ in e.type.params]
                calls.append((e.name, args))
    rng.shuffle(calls)
    return calls


def run_one(seed: int, out_dir: Path | None = None) -> str:
    """Returns "ok", "skip:<why>" or raises AssertionError with the mismatch."""
    wasm = make_module(seed)
    if wasm is None:
        return "skip:smith"
    try:
        calls = calls_for(wasm, seed)
        compare(wasm, calls)
    except ConvertError as e:
        msg = f"converter rejected a v0 module: {e}"
        _save(out_dir, seed, wasm, msg)
        raise AssertionError(msg) from None
    except AssertionError as e:
        _save(out_dir, seed, wasm, str(e))
        raise
    return "ok"


def _save(out_dir: Path | None, seed: int, wasm: bytes, msg: str) -> None:
    if out_dir is None:
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{seed}.wasm").write_bytes(wasm)
    (out_dir / f"{seed}.txt").write_text(msg + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=500)
    ap.add_argument("--start", type=int, default=0)
    a = ap.parse_args()
    out = ROOT / "build" / "fuzz"
    ok = fail = skip = 0
    t0 = time.time()
    for seed in range(a.start, a.start + a.count):
        try:
            r = run_one(seed, out)
            ok += r == "ok"
            skip += r != "ok"
        except AssertionError as e:
            fail += 1
            print(f"seed {seed}: {str(e).splitlines()[0][:200]}")
    print(f"{ok} agree, {fail} mismatches, {skip} skipped in {time.time() - t0:.0f} s"
          + (f"; failing modules in {out}" if fail else ""))
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
