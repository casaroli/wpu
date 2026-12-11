"""Differential fuzzing smoke test (a short run; see tests/common/fuzz.py for long runs)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from common.fuzz import run_one  # noqa: E402


@pytest.mark.parametrize("seed", range(60))
def test_random_module(seed):
    run_one(seed, ROOT / "build" / "fuzz")
