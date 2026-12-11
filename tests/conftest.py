"""pytest hooks. WPU_RECORD=<file> records every model context for RTL replay (M2)."""

import os

import pytest

if os.environ.get("WPU_RECORD"):
    from tests.common import record

    record.install(os.environ["WPU_RECORD"])

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(item):
        record.current_test = item.nodeid
