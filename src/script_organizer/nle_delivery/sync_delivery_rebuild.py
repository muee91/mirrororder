"""Rebuild standard NLE sync deliverables (Premiere / FCP / Jianying) into a new immutable version directory.

Applies current manual clip/recording offsets and confirmed original WAV placements
without overwriting previously delivered versions or mutating .multicam-sync/work.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import xml.etree.ElementTree as ET
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Iterable, Sequence
from uuid import uuid4

from ..media_identity import DeviceMediaStore, _atomic_json
from ..multicam_sync_engine import (
    _prepare_multiple_media_roots,
    _resolve_engine,
    _run,
    _sync_media_roles,
    _write_config,
)
from ..resource_scheduler import ResourceCancelled
from ..sync_timeline_runtime import _load_manual_offsets, build_sync_timeline
from .sync_audio_delivery import embed_aligned_recordings_in_deliveries, write_recording_audit_csv

REBUILD_CONTRACT = "sync_standard_delivery_receipt.v1"
TASK_TYPE = "sync_delivery_rebuild"
VALID_TARGETS = ("premiere", "final-cut", "jianying")

_TARGET_SPECS = {
    "final-cut": ("fcpxml", "synchronized.fcpxml", "build_fcpxml.py", "synchronized.fcpxml"),
    "jianying": ("capcut_fcpxml", "synchronized_capcut.fcpxml", "build_capcut_fcpxml.py", "synchronized_final.fcpxml"),
    "premiere": ("premiere_xml", "synchronized_premiere.xml", "build_pr_xml.py", "synchronized_premiere.xml"),
}


def normalize_rebuild_targets(raw: object) -> tuple[str, ...]:
    if raw is None:
        return VALID_TARGETS
    if not isinstance(raw, (list, tuple)):
        raise ValueError("targets 必须是列表")
    selected: list[str] = []
    for item in raw:
        key = str(item or "").strip()
        if key not in VALID_TARGETS:
            raise ValueError(f"不支持的标准交付目标：{key}")
        if key not in selected:
            selected.append(key)
    if not selected:
        raise ValueError("至少选择一个标准交付目标")
    return tuple(selected)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _validate_premiere_xml(path: Path) -> str:
    try:
        tree = ET.parse(path)
        root = tree.getroot()
    except (OSError, ET.ParseError) as error:
        return f"failed: {error}"
    if root.tag != "xmeml" or next(root.iter("sequence"), None) is None:
        return "failed: missing xmeml sequence"
    if next(root.iter("clipitem"), None) is None:
        return "failed: empty clipitem"
    return "passed"


def _copy_work_with_offsets(
    src_work: Path,
    dst_work: Path,
    days: Sequence[str],
    clip_offsets: dict[str, int],
    fps: float,
) -> None:
    dst_work.mkdir(parents=True, exist_ok=True)
    for item in src_work.iterdir():
        if item.is_file() and item.name in {"config.json", "index.tsv", "camera_map.json"}:
            shutil.copy2(item, dst_work / item.name)
    for day in days:
        src_tsv = src_work / f"positions_{day}_compressed.tsv"
        if not src_tsv.is_file():
            raise FileNotFoundError(f"缺少同步位置表：{src_tsv.name}")
        with src_tsv.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)
        if clip_offsets and fps > 0:
            for row in rows:
                cid = str(row.get("id") or "").strip()
                delta = int(clip_offsets.get(cid, 0) or 0)
                if delta:
                    try:
                        pos = float(row.get("pos") or 0.0)
                    except ValueError:
                        pos = 0.0
                    row["pos"] = f"{max(0.0, pos + delta / fps):.6f}"
        with (dst_work / src_tsv.name).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)


def rebuild_standard_sync_deliveries(
    project: Any,
    tasks: Iterable[object],
    *,
    targets: Sequence[str] | None = None,
    progress: Callable[[str], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    def check_cancelled() -> None:
        if cancel_requested is not None and cancel_requested():
            raise ResourceCancelled("标准交付重生成已取消")

    def emit(message: str) -> None:
        if progress:
            progress(message)

    check_cancelled()
    selected_targets = normalize_rebuild_targets(list(targets) if targets is not None else None)
    task_history = list(tasks)
    timeline = build_sync_timeline(project, task_history)
    timebase = timeline.get("timebase") or {}
    if not timeline.get("ready") or timeline.get("phase") != "completed":
        raise ValueError("同步母版尚未就绪，无法重生成标准工程")
    if timebase.get("status") != "confirmed":
        raise ValueError("同步母版时间基尚未确认")

    config = project.config
    roots = tuple(getattr(config, "media_roots", ()) or ())
    if not roots and getattr(config, "media_root", None):
        roots = (config.media_root,)
    if not roots:
        raise ValueError("本机素材目录未登记")
    missing_roots = [root for root in roots if not Path(root).is_dir()]
    if missing_roots:
        raise FileNotFoundError("素材目录不存在：" + "、".join(str(r) for r in missing_roots))

    output_dir = Path(config.output_dir)
    report_path = output_dir / "sync" / "sync_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    sync_task_id = str((timeline.get("task") or {}).get("task_id") or report.get("sync_task_id") or "")
    if not sync_task_id:
        raise ValueError("缺少当前同步母版版本标识")

    days = [str(item) for item in (report.get("days") or []) if str(item)]
    src_work = output_dir / ".multicam-sync" / "work"
    if not days or not src_work.is_dir():
        raise ValueError("缺少原始同步工作目录，无法重建标准工程")

    offsets = _load_manual_offsets(config, sync_task_id)
    offset_revision = int(offsets.get("revision", 0) or 0)
    fps = float(timebase["numerator"]) / float(timebase["denominator"])

    raw_alignment = report.get("recording_alignment") if isinstance(report.get("recording_alignment"), dict) else {}
    alignment_active = (
        raw_alignment.get("status") == "confirmed"
        and str(raw_alignment.get("sync_task_id") or "") == sync_task_id
    )
    recording_alignment_revision = int(raw_alignment.get("revision", 0) or 0) if alignment_active else 0
    effective_alignment: dict[str, Any] = {}
    if alignment_active:
        effective_alignment = deepcopy(raw_alignment)
        rec_offsets = offsets.get("recording_offsets") or {}
        for row in effective_alignment.get("placements") or []:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("media_id") or "")
            delta = int(rec_offsets.get(mid, 0) or 0)
            if delta:
                row["at"] = max(0, int(row.get("at", 0)) + delta)

    engine, _origin = _resolve_engine()
    script_dir = engine / "scripts"
    media_roles, camera_labels, _summary = _sync_media_roles(config)

    new_version = uuid4().hex
    new_delivery_dir = Path(roots[0]).resolve() / "交付" / f"同步-{new_version}"
    new_delivery_dir.mkdir(parents=True, exist_ok=False)

    stage = output_dir / ".multicam-sync" / "media-layout"
    media_base, _layout, export_base = _prepare_multiple_media_roots(roots, stage, config.camera_patterns)

    generated_paths: dict[str, Path] = {}
    validation_results: dict[str, str] = {}

    with TemporaryDirectory(prefix=".rebuild-work-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        tmp_work = tmp_path / "work"
        tmp_cfg = tmp_path / "config.json"
        _copy_work_with_offsets(src_work, tmp_work, days, offsets.get("clip_offsets") or {}, fps)

        for target in selected_targets:
            check_cancelled()
            report_key, filename, script_name, out_arg = _TARGET_SPECS[target]
            if not (script_dir / script_name).is_file():
                continue
            emit(f"生成 {target} 标准同步工程（偏移 r{offset_revision}）")
            _write_config(
                tmp_cfg,
                media_base,
                export_base,
                tmp_work,
                new_delivery_dir,
                config.name,
                out_arg,
                config.camera_patterns,
                media_roles,
                camera_labels,
            )
            _run(
                script_dir,
                script_name,
                [],
                emit,
                config_path=tmp_cfg,
                cancel_requested=cancel_requested,
            )
            out_file = new_delivery_dir / filename
            if out_file.is_file():
                generated_paths[target] = out_file
                if target in {"final-cut", "jianying"}:
                    _run(
                        script_dir,
                        "validate_fcpxml.py",
                        [str(out_file), str(out_file.parent)],
                        emit,
                        config_path=tmp_cfg,
                        cancel_requested=cancel_requested,
                    )
                    validation_results[target] = "passed"
                else:
                    validation_results[target] = _validate_premiere_xml(out_file)

    inventory = report.get("recording_inventory") if isinstance(report.get("recording_inventory"), dict) else {}
    embedded = {"fcpxml": False, "capcut_fcpxml": False, "premiere_xml": False, "placement_count": 0}
    if effective_alignment and generated_paths:
        check_cancelled()
        emit("写入已确认同期原 WAV 音轨")
        local_paths: dict[str, Path] = {}
        store = DeviceMediaStore()
        workspace_id = str(getattr(project, "workspace_id", "") or "")
        project_id = str(getattr(project, "project_id", "") or "")
        for row in effective_alignment.get("placements") or []:
            mid = str(row.get("media_id") or "")
            if not mid:
                continue
            resolved = store.resolve(workspace_id, project_id, {"media_id": mid, "name": row.get("name", "")}) if workspace_id else ""
            if resolved and Path(resolved).is_file():
                local_paths[mid] = Path(resolved)
        embedded = embed_aligned_recordings_in_deliveries(
            fcpxml=generated_paths.get("final-cut"),
            capcut_fcpxml=generated_paths.get("jianying"),
            premiere_xml=generated_paths.get("premiere"),
            alignment=effective_alignment,
            local_paths=local_paths,
            inventory=inventory,
            roots=roots,
        )
        for target in ("final-cut", "jianying"):
            if generated_paths.get(target):
                _run(
                    script_dir,
                    "validate_fcpxml.py",
                    [str(generated_paths[target]), str(new_delivery_dir)],
                    emit,
                    cancel_requested=cancel_requested,
                )
                validation_results[target] = "passed"
        if generated_paths.get("premiere"):
            validation_results["premiere"] = _validate_premiere_xml(generated_paths["premiere"])

    recording_audit = write_recording_audit_csv(
        new_delivery_dir,
        alignment=effective_alignment or None,
        inventory=inventory,
        fps=fps,
    )

    generated_at = datetime.now(timezone.utc).isoformat()
    receipt_targets: dict[str, dict[str, Any]] = {}
    for target, out_file in generated_paths.items():
        report_key, filename, _script_name, _out_arg = _TARGET_SPECS[target]
        sha256, size_bytes = _sha256_file(out_file)
        receipt_targets[target] = {
            "delivery_version": new_version,
            "sync_task_id": sync_task_id,
            "offset_revision": offset_revision,
            "recording_alignment_revision": recording_alignment_revision,
            "filename": filename,
            "sha256": sha256,
            "bytes": size_bytes,
            "audio_embedded": bool(embedded.get(report_key)),
            "validation_status": validation_results.get(target, "passed"),
            "generated_at": generated_at,
        }

    receipt = {
        "contract": REBUILD_CONTRACT,
        "sync_task_id": sync_task_id,
        "delivery_version": new_version,
        "offset_revision": offset_revision,
        "recording_alignment_revision": recording_alignment_revision,
        "generated_at": generated_at,
        "clip_count": int(timeline.get("clip_count") or 0),
        "audio_placement_count": int(embedded.get("placement_count") or 0),
        "targets": receipt_targets,
    }
    if recording_audit is not None:
        receipt["recording_audit_csv"] = recording_audit["filename"]
        receipt["recording_audit_summary"] = recording_audit
    _atomic_json(new_delivery_dir / "delivery_receipt.json", receipt)

    latest_report = json.loads(report_path.read_text(encoding="utf-8"))
    for target, out_file in generated_paths.items():
        report_key = _TARGET_SPECS[target][0]
        latest_report[report_key] = str(out_file)
    if set(selected_targets) == set(VALID_TARGETS):
        latest_report["delivery_version"] = new_version
    audio_embedded_map = dict(latest_report.get("audio_delivery_embedded") or {})
    for target in selected_targets:
        report_key = _TARGET_SPECS[target][0]
        if target in generated_paths:
            audio_embedded_map[report_key] = bool(embedded.get(report_key))
    latest_report["audio_delivery_embedded"] = audio_embedded_map

    prev_state = latest_report.get("standard_delivery_state") if isinstance(latest_report.get("standard_delivery_state"), dict) else {}
    prev_targets = prev_state.get("targets") if isinstance(prev_state.get("targets"), dict) else {}
    merged_targets = {**prev_targets, **receipt_targets}
    latest_report["standard_delivery_state"] = {
        "contract": REBUILD_CONTRACT,
        "updated_at": generated_at,
        "targets": merged_targets,
    }
    _atomic_json(report_path, latest_report)

    emit(f"标准交付重生成完成 · {len(receipt_targets)} 个工程文件已校验")
    return receipt


__all__ = [
    "REBUILD_CONTRACT",
    "TASK_TYPE",
    "VALID_TARGETS",
    "normalize_rebuild_targets",
    "rebuild_standard_sync_deliveries",
]
