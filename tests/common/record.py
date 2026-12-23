"""Record every model context a test run creates, for replay on the RTL (M2).

With WPU_RECORD=<file> set, tests/conftest.py calls install(): each wpu.model.Context
then records its image, its manager configuration, every call (with the fuel at call
time) and its host-call log. At the end of the session the records are pickled to
<file>. tests/rtl/test_core.py replays them on the model and the RTL in lockstep,
feeding host-call results from the log (record/replay, D-019/D-020).

The log holds what a host call returned, nothing else. A context whose host also
writes its memory or calls back into it (WASI: ModelMemory, call_nested) cannot be
replayed from it and is left out; test_core.py's wasi and wasi_p2 run such programs
in lockstep with their real host.
"""

from __future__ import annotations

import atexit
import os
import pickle
from dataclasses import dataclass, field
from pathlib import Path

from wpu import model, wasi


@dataclass
class Call:
    wasm_index: int
    args: list[int]
    fuel: int | None


@dataclass
class Record:
    name: str                       # test id that created it
    image: bytes                    # Image.to_bytes()
    stub_pcs: list[int]
    import_keys: list[int]          # imports the manager provided
    import_cap: int
    stack_slots: int
    call_depth: int
    max_pages: int
    start_fuel: int | None
    calls: list[Call] = field(default_factory=list)
    host_log: list = field(default_factory=list)   # the model's HostEvent list (live)
    host_acts: bool = False         # the host did more than return results


RECORDS: list[Record] = []
current_test = "?"
_installed = False


def install(path: str):
    global _installed
    if _installed:
        return
    _installed = True
    orig_post_init = model.Context.__post_init__
    orig_call_index = model.Context.call_index

    def post_init(self):
        img = self.image
        rec = Record(current_test, img.to_bytes(), sorted(getattr(img, "stub_pcs", []) or []),
                     sorted(self.imports),
                     self.import_cap if self.import_cap is not None
                     else sum(1 << i for i in self.imports if i < 64),
                     self.stack_slots, self.call_depth, self.max_pages, self.fuel)
        self._record = rec
        RECORDS.append(rec)
        # The start function runs inside __post_init__ (through call_index, recorded).
        try:
            orig_post_init(self)
        finally:
            rec.host_log = self.host_log if hasattr(self, "host_log") else []

    def call_index(self, wasm_index, args):
        rec = getattr(self, "_record", None)
        if rec is not None:
            rec.calls.append(Call(wasm_index, list(args), self.fuel))
        return orig_call_index(self, wasm_index, args)

    orig_nested = model.Context.call_nested
    orig_memory = wasi.ModelMemory.__init__

    def call_nested(self, name, args):
        self._record.host_acts = True
        return orig_nested(self, name, args)

    def memory(self, ctx):
        ctx._record.host_acts = True
        orig_memory(self, ctx)

    model.Context.__post_init__ = post_init
    model.Context.call_index = call_index
    model.Context.call_nested = call_nested
    wasi.ModelMemory.__init__ = memory

    def dump():
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            pickle.dump([r for r in RECORDS if not r.host_acts], f)

    atexit.register(dump)


def load(path: str | os.PathLike) -> list[Record]:
    with open(path, "rb") as f:
        return pickle.load(f)
