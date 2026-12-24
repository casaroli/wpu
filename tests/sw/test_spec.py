"""Official WebAssembly spec tests on converter + reference model.

Needs `tools/spec/fetch.sh` to have been run (it fills build/spec using
`wasm-tools json-from-wast`, which parses all 259 core .wast files). Every file
must have zero failures, and the total number of passing assertions must not
drop below the recorded floor, so a regression cannot hide as a skip.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from common.spec import run_file  # noqa: E402

JSON = ROOT / "build" / "spec" / "json"
PASS_FLOOR = 29344         # passing assertions at testsuite commit in tools/spec/COMMIT (profile v1, D-068, threads proposal: 385)

FILES = sorted(p.name for p in JSON.iterdir()) if JSON.exists() else []
_totals = {"passed": 0, "files": 0}

pytestmark = pytest.mark.skipif(not FILES, reason="run tools/spec/fetch.sh first")


@pytest.mark.parametrize("name", FILES)
def test_spec_file(name):
    r = run_file(JSON / name / f"{name}.json")
    _totals["passed"] += r.passed
    _totals["files"] += 1
    assert not r.failed, "\n".join(r.failures[:20])


@pytest.mark.parametrize("name", [n for n in FILES if n.startswith(("f32", "f64", "float", "conversions", "const"))])
def test_spec_software_floats(name):
    """The float files again, for a core without the float unit (D-108)."""
    r, unit = run_file(JSON / name / f"{name}.json", floats="soft"), run_file(JSON / name / f"{name}.json")
    assert not r.failed, "\n".join(r.failures[:20])
    assert r.passed == unit.passed


def test_spec_pass_floor():
    if _totals["files"] != len(FILES):
        pytest.skip("run the whole spec suite to check the floor")
    assert _totals["passed"] >= PASS_FLOOR, f"only {_totals['passed']} spec assertions pass"
