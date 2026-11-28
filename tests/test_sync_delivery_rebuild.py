from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from script_organizer.nle_delivery import resolve_delivery
from script_organizer.nle_delivery.sync_delivery_rebuild import REBUILD_CONTRACT, rebuild_standard_sync_deliveries
from script_organizer.sync_timeline_runtime import apply_sync_manual_offset, build_sync_delivery_artifacts


def _seed_project(tmp_path: Path):
    media_root = tmp_path / "media"
    media_root.mkdir()
    (media_root / "A").mkdir()
    (media_root / "B").mkdir()
    (media_root / "A" / "A001.MOV").write_bytes(b"a001")
    (media_root / "B" / "B001.MOV").write_bytes(b"b001")

    old_ver = "0" * 32
    old_dir = media_root / "交付" / f"同步-{old_ver}"
    old_dir.mkdir(parents=True)
    for fn in ("synchronized.fcpxml", "synchronized_capcut.fcpxml", "synchronized_premiere.xml"):
        (old_dir / fn).write_text("<old />", encoding="utf-8")

    output = tmp_path / "output"
    sync = output / "sync"
    work = output / ".multicam-sync" / "work"
    sync.mkdir(parents=True)
    work.mkdir(parents=True)
    (sync / "synchronized.fcpxml").write_text(
        '<fcpxml><resources><format id="f1" frameDuration="1/25s"/></resources><library><event><project><sequence format="f1"/></project></event></library></fcpxml>',
        encoding="utf-8",
    )
    (work / "positions_D1_compressed.tsv").write_text(
        "id\tday\tcam\tfile\tdur\ttc\tclipn\tpos\n"
        "c_a1\tD1\tA\tA001.MOV\t5.0\t01:00:00:00\t1\t0.0\n"
        "c_b1\tD1\tB\tB001.MOV\t5.0\t01:00:00:00\t1\t0.0\n",
        encoding="utf-8",
    )
    (output / "material_index.json").write_text(
        json.dumps(
            {
                "clips": [
                    {"clip_id": "clip_a1", "media_id": "M_" + "a" * 24, "source_asset_id": "day_D1_asset_0"},
                    {"clip_id": "clip_b1", "media_id": "M_" + "b" * 24, "source_asset_id": "day_D1_asset_1"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (sync / "sync_report.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "sync_task_id": "sync_t1",
                "delivery_version": old_ver,
                "days": ["D1"],
                "camera_detection": {"contract_version": "camera_detection.v2"},
                "fcpxml": str(old_dir / "synchronized.fcpxml"),
                "capcut_fcpxml": str(old_dir / "synchronized_capcut.fcpxml"),
                "premiere_xml": str(old_dir / "synchronized_premiere.xml"),
            }
        ),
        encoding="utf-8",
    )
    config = SimpleNamespace(
        output_dir=output,
        is_media_directory=True,
        media_roots=(media_root,),
        media_root=media_root,
        name="RebuildTest",
        camera_patterns={},
    )
    project = SimpleNamespace(config=config, project_id="p1", workspace_id="ws1")
    tasks = [{"task_id": "sync_t1", "type": "multicam_sync", "status": "completed", "created_at": "2026-11-27T00:00:00Z"}]
    return project, tasks, old_dir


def test_rebuild_standard_deliveries_creates_immutable_dir_and_clears_stale(tmp_path: Path, monkeypatch) -> None:
    project, tasks, old_dir = _seed_project(tmp_path)
    apply_sync_manual_offset(
        project,
        tasks,
        {"target_kind": "clip", "scope": "single", "track_id": "video:B", "clip_id": "c_b1", "delta_frames": 2, "expected_revision": 0},
    )
    stale_manifest = build_sync_delivery_artifacts(project, tasks)
    assert stale_manifest["delivery_state"] == "stale"

    import script_organizer.nle_delivery.sync_delivery_rebuild as rebuild_mod

    monkeypatch.setattr(rebuild_mod, "_prepare_multiple_media_roots", lambda roots, stage, patterns: (roots[0], "flat", roots[0]))
    monkeypatch.setattr(rebuild_mod, "_sync_media_roles", lambda cfg: ({}, [], {"excluded": 0, "camera_overrides": 0}))
    monkeypatch.setattr(rebuild_mod, "_resolve_engine", lambda: (tmp_path / "engine", "test"))
    scripts_dir = tmp_path / "engine" / "scripts"
    scripts_dir.mkdir(parents=True)
    for name in ("build_fcpxml.py", "build_capcut_fcpxml.py", "build_pr_xml.py", "validate_fcpxml.py"):
        (scripts_dir / name).write_text("# stub\n", encoding="utf-8")

    def fake_run(script_dir, script_name, args, emit, config_path=None, cancel_requested=None):
        cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
        out_dir = Path(cfg["OUT_DIR"])
        if script_name == "build_fcpxml.py":
            (out_dir / "synchronized.fcpxml").write_text("<fcpxml />", encoding="utf-8")
        elif script_name == "build_capcut_fcpxml.py":
            (out_dir / "synchronized_capcut.fcpxml").write_text("<fcpxml />", encoding="utf-8")
        elif script_name == "build_pr_xml.py":
            (out_dir / "synchronized_premiere.xml").write_text("<xmeml version='4'><sequence><media/></sequence><clipitem/></xmeml>", encoding="utf-8")
        return ""

    monkeypatch.setattr(rebuild_mod, "_run", fake_run)

    receipt = rebuild_standard_sync_deliveries(project, tasks)
    assert receipt["contract"] == REBUILD_CONTRACT
    assert receipt["offset_revision"] == 1
    assert set(receipt["targets"].keys()) == {"premiere", "final-cut", "jianying"}

    # Old directory untouched
    assert (old_dir / "synchronized.fcpxml").read_text(encoding="utf-8") == "<old />"
    # Receipt file has no absolute paths
    new_dir = project.config.media_roots[0] / "交付" / f"同步-{receipt['delivery_version']}"
    raw_receipt = (new_dir / "delivery_receipt.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_receipt

    fresh_manifest = build_sync_delivery_artifacts(project, tasks)
    assert fresh_manifest["delivery_state"] == "current"
    for item in fresh_manifest["artifacts"][1:]:
        assert item["stale"] is False
        assert item["receipt"]["offset_revision"] == 1
        assert len(item["preflight_checks"]) >= 3


def test_resolve_artifact_marks_stale_when_offset_changes(tmp_path: Path, monkeypatch) -> None:
    project = SimpleNamespace(workspace_id="ws", project_id="p1")
    scope = resolve_delivery._scope("ws", "p1")
    task = {
        "task_id": "device_task_" + "c" * 32,
        "type": "resolve_delivery",
        "status": "completed",
        "targets": {"request_id": "c" * 32},
        "result": {"delivery_kind": resolve_delivery.DELIVERY_KIND, "native_multicam": False, "conversion_required": True},
    }
    monkeypatch.setattr(resolve_delivery, "get_device_task_manager", lambda: SimpleNamespace(list=lambda: [task]))
    monkeypatch.setattr(resolve_delivery, "_read_request", lambda _: {"scope": scope, "sync_task_id": "s1", "offset_revision": 0, "recording_alignment_revision": 0})
    path = tmp_path / resolve_delivery.FILENAME
    path.write_bytes(b"drp")
    monkeypatch.setattr(resolve_delivery, "_deliverable", lambda *_: path)

    res = resolve_delivery.resolve_artifact(project, {"task_id": "s1"}, True, offset_revision=2, recording_alignment_revision=0)
    assert res["available"] is True
    assert res["stale"] is True
    assert "manual_offset_r2" in res["stale_reason"]
