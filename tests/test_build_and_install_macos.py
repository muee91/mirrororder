from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_and_install_macos.sh"


def test_build_and_install_macos_script_syntax_and_dry_run() -> None:
    if sys.platform != "darwin":
        pytest.skip("macOS-only script")
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    res = subprocess.run([str(SCRIPT), "--dry-run"], capture_output=True, text=True, check=True)
    assert "[DRY-RUN]" in res.stdout


def test_build_and_install_macos_atomic_replace_leaves_zero_temp_dirs(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        pytest.skip("macOS-only script")

    install_dir = tmp_path / "Applications"
    install_dir.mkdir()
    old_app = install_dir / "镜序.app"
    (old_app / "Contents").mkdir(parents=True)
    (old_app / "Contents" / "marker.txt").write_text("old", encoding="utf-8")

    new_app = tmp_path / "build" / "镜序.app"
    (new_app / "Contents").mkdir(parents=True)
    (new_app / "Contents" / "marker.txt").write_text("new", encoding="utf-8")

    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()

    env = os.environ.copy()
    env["MIRRORORDER_INSTALL_DIR"] = str(install_dir)
    env["TMPDIR"] = str(isolated_tmp)

    subprocess.run(
        [str(SCRIPT), "--skip-build", "--source-app", str(new_app)],
        env=env,
        check=True,
    )

    assert (old_app / "Contents" / "marker.txt").read_text(encoding="utf-8") == "new"
    assert list(install_dir.glob(".mirrororder-update.*")) == []
    assert list(isolated_tmp.glob("mirrororder.previous.*")) == []
