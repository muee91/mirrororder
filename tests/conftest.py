from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_mirrororder_device_state(tmp_path, monkeypatch) -> None:
    """Prevent any pytest run from reading or polluting live Application Support state."""
    isolated = str(tmp_path / "_mirrororder_test_device_state")
    monkeypatch.setenv("MIRRORORDER_DATA_DIR", isolated)
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", isolated)
