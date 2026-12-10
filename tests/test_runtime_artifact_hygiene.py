from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from script_organizer.config import ProjectConfig
from script_organizer.desktop_runtime import _storage_summary_payload
from script_organizer.device_runtime_settings import application_support_root
from script_organizer.device_tasks import DeviceTaskManager
from script_organizer.face_quality import identity_quality_flags
from script_organizer.media_identity import device_state_dir
from script_organizer.multicam_sync_engine import (
    purge_sync_audio_cache,
    resolve_recording_fingerprints_dir,
    resolve_sync_audio_dir,
)
from script_organizer.nle_delivery import resolve_delivery
from script_organizer.paper_pdf_drafts import PDFDrafts, remove_project_paper_drafts
from script_organizer.project_transfer.operations import _inventory
from script_organizer.tasks_v2 import TaskManager
from script_organizer.workspace_db import WorkspaceDatabase


def test_application_support_root_prefers_canonical_and_falls_back_to_legacy(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MIRRORORDER_DATA_DIR", raising=False)
    monkeypatch.delenv("MIRRORORDER_DEVICE_STATE_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    if sys.platform == "darwin":
        base = tmp_path / "Library" / "Application Support"
        canonical = base / "com.mirrororder.desktop"
        legacy = base / "MirrorOrder"
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        canonical = tmp_path / "xdg" / "com.mirrororder.desktop"
        legacy = tmp_path / ".config" / "mirrororder"

    assert application_support_root() == canonical
    assert device_state_dir() == canonical

    legacy.mkdir(parents=True)
    assert application_support_root() == legacy

    canonical.mkdir(parents=True)
    assert application_support_root() == canonical

    custom = tmp_path / "custom-data"
    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(custom))
    assert application_support_root() == custom.resolve()


def test_sync_cache_migration_purge_and_transfer_exclusions(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    output = proj / "output"
    work = output / ".multicam-sync" / "work"
    (work / "audio").mkdir(parents=True)
    (work / "recording-fingerprints").mkdir(parents=True)
    (work / "audio" / "clip1.f32").write_bytes(b"12345678")
    (work / "recording-fingerprints" / "fp1.npz").write_bytes(b"npz")
    (work / "positions_day1.tsv").write_text("id\tpos\n", encoding="utf-8")
    (work / "config.json").write_text("{}", encoding="utf-8")
    (output / "sync").mkdir(parents=True)
    (output / "sync" / "sync_report.json").write_text('{"status":"completed"}', encoding="utf-8")
    (proj / "project.toml").write_text('[project]\nid="p1"\nname="Demo"\n', encoding="utf-8")

    # _inventory excludes legacy audio/*.f32, recording-fingerprints/*.npz, and work/config.json
    files, _ = _inventory(proj, include_cache=False)
    rels = {item.relative.as_posix() for item in files}
    assert "project.toml" in rels
    assert "output/sync/sync_report.json" in rels
    assert "output/.multicam-sync/work/positions_day1.tsv" in rels
    assert "output/.multicam-sync/work/audio/clip1.f32" not in rels
    assert "output/.multicam-sync/work/recording-fingerprints/fp1.npz" not in rels
    assert "output/.multicam-sync/work/config.json" not in rels

    # for_write=True atomically migrates legacy dirs into cache/multicam-sync/
    audio_dir = resolve_sync_audio_dir(output, for_write=True)
    fp_dir = resolve_recording_fingerprints_dir(output, for_write=True)
    assert audio_dir == proj / "cache" / "multicam-sync" / "audio"
    assert fp_dir == proj / "cache" / "multicam-sync" / "recording-fingerprints"
    assert (audio_dir / "clip1.f32").is_file()
    assert (fp_dir / "fp1.npz").is_file()
    assert not (work / "audio").exists()

    # purge_sync_audio_cache reclaims cache bytes without touching sync master tables
    cfg = ProjectConfig.from_file(proj / "project.toml")
    purged = purge_sync_audio_cache(cfg)
    assert purged["reclaimed_bytes"] == 11
    assert purged["kept_sync_master"] is True
    assert not (proj / "cache" / "multicam-sync").exists()
    assert (work / "positions_day1.tsv").is_file()
    assert (output / "sync" / "sync_report.json").is_file()


def test_project_delete_cascades_caches_and_prunes_deliveries(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", str(tmp_path / "device"))
    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(tmp_path / "device"))
    ws_id = "ws_test"
    proj_id = "proj_1"

    # 1. WorkspaceDatabase.remove_project cleans frames & identity-frames
    db = WorkspaceDatabase(ws_id)
    db.sync_project_summary(proj_id, name="Demo", input_kind="media-directory", config_path="./project.toml")
    frames_dir = db.path.parent / "frames" / proj_id
    id_frames_dir = db.path.parent / "identity-frames" / proj_id
    frames_dir.mkdir(parents=True)
    id_frames_dir.mkdir(parents=True)
    (frames_dir / "f1.jpg").write_bytes(b"jpg")
    (id_frames_dir / "f2.jpg").write_bytes(b"jpg")
    db.remove_project(proj_id)
    assert not frames_dir.exists()
    assert not id_frames_dir.exists()

    # 2. remove_project_paper_drafts cleans draft rows and rendered png
    drafts = PDFDrafts(device_state_dir(), ws_id, proj_id, native_picker=None, native_renderer=None)
    render_file = drafts.cache / "page1.png"
    render_file.write_bytes(b"png")
    with drafts.connect() as conn:
        conn.execute(
            "INSERT INTO drafts VALUES(?, ?, ?, ?, ?, ?, ?)",
            (drafts.scope, "pdf-draft-x", "a" * 64, 1, "", "page1.png", "{}"),
        )
        conn.commit()
    remove_project_paper_drafts(device_state_dir(), ws_id, proj_id)
    assert not render_file.exists()
    with sqlite3.connect(drafts.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM drafts WHERE scope=?", (drafts.scope,)).fetchone()[0] == 0

    # 3. _prune_old_deliveries keeps latest 3 and remove_project_deliveries wipes all
    scope = resolve_delivery._scope(ws_id, proj_id)
    for idx in range(5):
        d = resolve_delivery._root() / "projects" / scope / f"device_task_{idx:032d}"
        d.mkdir(parents=True)
        (d / resolve_delivery.FILENAME).write_bytes(b"drp")
        ts = time.time() - (100 - idx * 10)
        os.utime(d, (ts, ts))
    removed = resolve_delivery._prune_old_deliveries(scope, keep_latest=3)
    assert len(removed) == 2
    remaining = sorted((resolve_delivery._root() / "projects" / scope).iterdir())
    assert len(remaining) == 3
    resolve_delivery.remove_project_deliveries(ws_id, proj_id)
    assert not (resolve_delivery._root() / "projects" / scope).exists()


def test_task_managers_prune_terminal_history_and_logs() -> None:
    raw_tasks = [
        {"task_id": "t_old_sync", "type": "multicam_sync", "status": "completed", "logs": [f"l{i}" for i in range(250)]}
    ]
    for i in range(140):
        raw_tasks.append({"task_id": f"t_{i}", "type": "transcribe", "status": "failed", "logs": ["x"]})
    raw_tasks.append({"task_id": "t_active", "type": "transcribe", "status": "running", "logs": ["run"]})

    pruned = TaskManager._prune_tasks(raw_tasks, max_terminal=100, max_logs_per_task=200)
    ids = {t["task_id"] for t in pruned}
    assert "t_old_sync" in ids  # latest completed of multicam_sync preserved
    assert "t_active" in ids  # active task preserved
    assert len(pruned[0]["logs"]) == 200
    assert len(pruned) == 102  # 100 terminal + t_old_sync + t_active

    dev_tasks = [
        {"task_id": f"d_res_{i}", "type": "resolve_delivery", "status": "completed", "logs": [f"l{j}" for j in range(220)]}
        for i in range(5)
    ] + [
        {"task_id": f"d_fail_{i}", "type": "local_vision_prepare", "status": "failed", "logs": ["err"]}
        for i in range(120)
    ] + [{"task_id": "d_run", "type": "identity_runtime_prepare", "status": "queued", "logs": ["q"]}]

    pruned_dev = DeviceTaskManager._prune_device_tasks(dev_tasks, max_terminal=100, max_logs_per_task=200)
    dev_ids = {t["task_id"] for t in pruned_dev}
    assert {"d_res_2", "d_res_3", "d_res_4"}.issubset(dev_ids)
    assert "d_run" in dev_ids
    assert len(pruned_dev[0]["logs"]) == 200
    assert len(pruned_dev) <= 104


def test_desktop_storage_summary_and_static_prop_flags(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(tmp_path / "device"))
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", str(tmp_path / "device"))

    proj = tmp_path / "proj"
    (proj / "cache" / "multicam-sync" / "audio").mkdir(parents=True)
    (proj / "cache" / "multicam-sync" / "audio" / "a.f32").write_bytes(b"0" * 4096)
    (proj / "output").mkdir(parents=True)
    (proj / "output" / "script.json").write_text('{"segments": []}', encoding="utf-8")
    toml = proj / "project.toml"
    toml.write_text('[project]\nid="p_store"\nname="测试剧"\n[output]\ndirectory="./output"\n', encoding="utf-8")

    fake_current = type(
        "FakeService",
        (),
        {
            "workspace": type("Ws", (), {"workspace_id": "ws_store"})(),
            "registry": type(
                "Reg",
                (),
                {"list": lambda self: [type("E", (), {"project_id": "p_store", "name": "测试剧", "config_path": toml})()]},
            )(),
            "tasks": type("Tasks", (), {"list": lambda self, pid: []})(),
        },
    )()

    payload = _storage_summary_payload(fake_current)
    assert payload["contract"] == "desktop_storage.v1"
    assert payload["reclaimable_sync_cache_bytes"] == 4096
    assert payload["projects"][0]["sync_audio_cache_bytes"] == 4096
    assert payload["projects"][0]["authoritative_bytes"] > 0

    # High-saturation static prop (e.g. door god / wall poster) & extreme OOD norm
    prop_flags = identity_quality_flags([{"quality_norm": 22.0, "chroma_mean": 28.0, "hsv_s_p75": 150.0}])
    assert prop_flags["is_static_prop"] is True
    ood_flags = identity_quality_flags([{"quality_norm": 27.9, "chroma_mean": 8.0, "hsv_s_p75": 40.0}])
    assert ood_flags["is_static_prop"] is True
    # Normal human actor face should not be flagged as static prop
    actor_flags = identity_quality_flags([{"quality_norm": 20.5, "chroma_mean": 11.0, "hsv_s_p75": 65.0}])
    assert actor_flags["is_static_prop"] is False


def test_known_text_alignment_cache_uses_application_support_root(monkeypatch, tmp_path: Path) -> None:
    from script_organizer import known_text_alignment

    monkeypatch.delenv("MIRRORORDER_ALIGNMENT_CACHE_DIR", raising=False)
    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(tmp_path / "device"))
    assert known_text_alignment._cache_dir() == (tmp_path / "device").resolve() / "caches" / "alignment"


def test_vision_provider_temporary_frames_cleans_up_on_success_and_error(tmp_path: Path) -> None:
    import pytest
    from script_organizer.vision_provider import VisionProvider, VisionProviderConfig

    provider = VisionProvider(VisionProviderConfig(provider="local", model="fixture"))
    created_dirs: list[Path] = []

    def fake_extract(_path: str, _start: float, _end: float | None) -> list[Path]:
        d = tmp_path / f"mirrororder-vision-{len(created_dirs)}"
        d.mkdir(parents=True)
        f = d / "frame-1.jpg"
        f.write_bytes(b"jpg")
        created_dirs.append(d)
        return [f]

    provider.extract_frames = fake_extract  # type: ignore[method-assign]
    with provider.temporary_frames("a.mp4", 0.0, 1.0) as frames:
        assert len(frames) == 1 and created_dirs[0].is_dir()
    assert not created_dirs[0].exists()

    with pytest.raises(RuntimeError):
        with provider.temporary_frames("a.mp4", 0.0, 1.0):
            assert created_dirs[1].is_dir()
            raise RuntimeError("boom")
    assert not created_dirs[1].exists()
