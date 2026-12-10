from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from script_organizer.workspace_db import WorkspaceDatabase, _safe_workspace_key

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import clean_local_test_pollution as cleaner  # noqa: E402


def _seed_fake_environment(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    app_sup = home / "Library" / "Application Support" / "com.mirrororder.desktop"
    (app_sup / "workspaces" / "ws_9b9a4e7f2c1d4aa6b80c3f8b7e2d1a90").mkdir(parents=True)
    (app_sup / "workspaces" / "ws_main_acceptance_disposable").mkdir(parents=True)
    (app_sup / "workspaces" / "script_organizer.workspace_db.WorkspaceDatabase_object_at_0x100").mkdir(parents=True)
    (app_sup / "live-packages" / "live_finder-qa-a").mkdir(parents=True)
    (app_sup / "model-secrets.json").write_text('{"secret": "keep"}', encoding="utf-8")
    (app_sup / "tasks").mkdir(parents=True)
    (app_sup / "tasks" / "device-tasks.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {"task_id": "real_1", "actor": "desktop", "targets": {"model": "qwen"}},
                    {"task_id": "smoke_1", "actor": "packaged-smoke", "targets": {"model": ""}},
                ]
            }
        ),
        encoding="utf-8",
    )

    webkit = home / "Library" / "WebKit"
    (webkit / "com.mirrororder.desktop").mkdir(parents=True)
    (webkit / "com.mirrororder.qa.action-final").mkdir(parents=True)
    (webkit / "mirrororder-desktop").mkdir(parents=True)

    prefs = home / "Library" / "Preferences"
    prefs.mkdir(parents=True)
    (prefs / "com.mirrororder.desktop.plist").write_text("prod", encoding="utf-8")
    (prefs / "com.mirrororder.dailyslateqa20261120.plist").write_text("qa", encoding="utf-8")

    caches = home / "Library" / "Caches"
    (caches / "com.mirrororder.local.monitorshell26").mkdir(parents=True)

    (home / ".mirrororder-attachment-20261120").mkdir(parents=True)
    (home / ".mirrororder-screenshot.abc").write_text("png", encoding="utf-8")

    apps = tmp_path / "Applications"
    (apps / "镜序.app").mkdir(parents=True)
    (apps / ".mirrororder-update.1234").mkdir(parents=True)

    tmp_root = tmp_path / "tmp"
    (tmp_root / "mirrororder-polish.xyz").mkdir(parents=True)
    tmpdir = tmp_path / "tmpdir"
    (tmpdir / "mirrororder-timeline-golden-1").mkdir(parents=True)
    (tmpdir / "mirrororder.previous.1.app").mkdir(parents=True)

    return {
        "home": home,
        "app_sup": app_sup,
        "webkit": webkit,
        "prefs": prefs,
        "caches": caches,
        "apps": apps,
        "tmp_root": tmp_root,
        "tmpdir": tmpdir,
    }


def test_clean_local_test_pollution_dry_run_and_apply_preserve_production(tmp_path: Path) -> None:
    env = _seed_fake_environment(tmp_path)

    findings, skipped, _ = cleaner.run_cleanup(
        apply=False,
        home=env["home"],
        tmp_root=env["tmp_root"],
        tmpdir=env["tmpdir"],
        applications_dir=env["apps"],
        repo_root=tmp_path,
    )
    assert skipped == []
    assert len(findings) == 14
    assert (env["app_sup"] / "workspaces" / "ws_main_acceptance_disposable").exists()

    applied, skipped, _ = cleaner.run_cleanup(
        apply=True,
        home=env["home"],
        tmp_root=env["tmp_root"],
        tmpdir=env["tmpdir"],
        applications_dir=env["apps"],
        repo_root=tmp_path,
    )
    assert skipped == []
    assert len(applied) == 14

    # Production data is untouched
    assert (env["app_sup"] / "workspaces" / "ws_9b9a4e7f2c1d4aa6b80c3f8b7e2d1a90").is_dir()
    assert (env["app_sup"] / "model-secrets.json").is_file()
    assert (env["webkit"] / "com.mirrororder.desktop").is_dir()
    assert (env["prefs"] / "com.mirrororder.desktop.plist").is_file()
    assert (env["apps"] / "镜序.app").is_dir()
    tasks = json.loads((env["app_sup"] / "tasks" / "device-tasks.json").read_text(encoding="utf-8"))["tasks"]
    assert [t["task_id"] for t in tasks] == ["real_1"]

    # QA / synthetic leftovers are removed
    assert not (env["app_sup"] / "workspaces" / "ws_main_acceptance_disposable").exists()
    assert not (env["app_sup"] / "workspaces" / "script_organizer.workspace_db.WorkspaceDatabase_object_at_0x100").exists()
    assert not (env["app_sup"] / "live-packages" / "live_finder-qa-a").exists()
    assert not (env["webkit"] / "com.mirrororder.qa.action-final").exists()
    assert not (env["webkit"] / "mirrororder-desktop").exists()
    assert not (env["prefs"] / "com.mirrororder.dailyslateqa20261120.plist").exists()
    assert not (env["caches"] / "com.mirrororder.local.monitorshell26").exists()
    assert not (env["home"] / ".mirrororder-attachment-20261120").exists()
    assert not (env["home"] / ".mirrororder-screenshot.abc").exists()
    assert not (env["apps"] / ".mirrororder-update.1234").exists()
    assert not (env["tmp_root"] / "mirrororder-polish.xyz").exists()
    assert not (env["tmpdir"] / "mirrororder-timeline-golden-1").exists()
    assert not (env["tmpdir"] / "mirrororder.previous.1.app").exists()


def test_safe_workspace_key_rejects_non_string_and_empty_values(tmp_path: Path) -> None:
    db = WorkspaceDatabase("ws_demo", tmp_path / "ws.sqlite3")
    with pytest.raises(TypeError):
        _safe_workspace_key(db)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _safe_workspace_key(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _safe_workspace_key("   ")
    assert _safe_workspace_key("ws_9b9a4e7f2c1d4aa6b80c3f8b7e2d1a90") == "ws_9b9a4e7f2c1d4aa6b80c3f8b7e2d1a90"
