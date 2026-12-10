from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from ..device_tasks import get_device_task_manager
from ..media_identity import DeviceMediaStore, device_state_dir
from ..multicam_sync_engine import _run
from ..resource_scheduler import GLOBAL_RESOURCE_SCHEDULER, ResourceCancelled
from ..sync_timeline_runtime import _load_manual_offsets, _read_json, _resolve_effective_sync_task, _safe_task, _media_index_ready
from ..workspace import WorkspaceConfig, WorkspaceRegistry
from .resolve_plan import build_resolve_plan

TASK_TYPE = "resolve_delivery"
FILENAME = "原片同步母版_待转换多机位.drp"
DELIVERY_KIND = "direct_sync_timeline"


def _root() -> Path:
    return device_state_dir().resolve() / "resolve-deliveries"


def _scope(workspace_id: str, project_id: str) -> str:
    return hashlib.sha256(f"{workspace_id}\0{project_id}".encode()).hexdigest()


def task_targets(value: dict[str, Any]) -> dict[str, str]:
    request_id = str(value.get("request_id", ""))
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("Resolve 交付请求无效")
    return {"request_id": request_id}


def _deliverable(scope: str, task_id: str) -> Path:
    if not re.fullmatch(r"device_task_[0-9a-f]{32}", task_id):
        raise ValueError("Resolve 交付任务无效")
    return _root() / "projects" / scope / task_id / FILENAME


def _request_path(request_id: str) -> Path:
    checked = task_targets({"request_id": request_id})["request_id"]
    return _root() / "requests" / f"{checked}.json"


def remove_project_deliveries(workspace_id: str, project_id: str) -> None:
    if not workspace_id or not project_id:
        return
    import shutil

    scope = _scope(workspace_id, project_id)
    project_dir = _root() / "projects" / scope
    if project_dir.exists():
        shutil.rmtree(project_dir, ignore_errors=True)
    requests_dir = _root() / "requests"
    if requests_dir.is_dir():
        for req_file in requests_dir.glob("*.json"):
            try:
                data = json.loads(req_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("scope") == scope:
                req_file.unlink(missing_ok=True)


def _prune_old_deliveries(scope: str, *, keep_latest: int = 3, protected_task_id: str = "") -> list[str]:
    import shutil

    scope_dir = _root() / "projects" / scope
    if not scope_dir.is_dir():
        return []
    keep_n = max(1, int(keep_latest))
    candidates = [p for p in scope_dir.iterdir() if p.is_dir() and p.name.startswith("device_task_")]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    kept_ids: set[str] = set()
    if protected_task_id:
        kept_ids.add(protected_task_id)
    for item in candidates:
        if len(kept_ids) >= keep_n:
            break
        kept_ids.add(item.name)
    removed_ids: list[str] = []
    for item in candidates:
        if item.name in kept_ids:
            continue
        shutil.rmtree(item, ignore_errors=True)
        removed_ids.append(item.name)
    if removed_ids:
        active_req_ids = {
            str((t.get("targets") or {}).get("request_id") or "")
            for t in get_device_task_manager().list()
            if t.get("type") == TASK_TYPE and t.get("status") in {"queued", "running"}
        }
        requests_dir = _root() / "requests"
        if requests_dir.is_dir():
            for req_file in requests_dir.glob("*.json"):
                if req_file.stem in active_req_ids:
                    continue
                try:
                    data = json.loads(req_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("scope") == scope:
                    # Only remove requests whose deliverable is no longer present.
                    matching_tasks = [
                        t for t in get_device_task_manager().list()
                        if (t.get("targets") or {}).get("request_id") == req_file.stem
                    ]
                    if matching_tasks and all(str(t.get("task_id", "")) in removed_ids for t in matching_tasks):
                        req_file.unlink(missing_ok=True)
    return removed_ids


def _read_request(request_id: str) -> dict[str, Any]:
    value = json.loads(_request_path(request_id).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Resolve 交付请求格式无效")
    return value


def submit_resolve_delivery(workspace: WorkspaceConfig, project_id: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    workspace_project_config = WorkspaceRegistry(workspace).project_config(project_id)
    report = _read_json(workspace_project_config.output_dir / "sync" / "sync_report.json")
    sync, _latest_attempt = _resolve_effective_sync_task(
        list(tasks),
        report,
        workspace_project_config.output_dir / "sync" / "synchronized.fcpxml",
        _media_index_ready(workspace_project_config),
    )
    if not sync or sync.get("status") != "completed":
        raise ValueError("请先完成该项目的多机位同步")
    sync_task_id = str(sync["task_id"])
    offsets = _load_manual_offsets(workspace_project_config, sync_task_id)
    offset_revision = int(offsets.get("revision", 0) or 0)
    alignment = report.get("recording_alignment") if isinstance(report.get("recording_alignment"), dict) else {}
    rec_rev = int(alignment.get("revision", 0) or 0) if alignment.get("status") == "confirmed" and alignment.get("sync_task_id") == sync_task_id else 0
    scope = _scope(workspace.workspace_id, project_id)
    request_id = uuid4().hex
    path = _request_path(request_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "workspace": str(workspace.config_path), "workspace_id": workspace.workspace_id,
        "project_id": project_id, "sync_task_id": sync_task_id, "scope": scope,
        "offset_revision": offset_revision, "recording_alignment_revision": rec_rev,
    }, ensure_ascii=False), encoding="utf-8")
    manager = get_device_task_manager()
    key = f"resolve:{DELIVERY_KIND}:{scope}:{sync_task_id}:r{offset_revision}:a{rec_rev}"
    for previous in manager.list():
        prior_key = str(previous.get("idempotency_key", ""))
        if (prior_key == key or prior_key.startswith(f"{key}:")) and previous.get("status") == "completed":
            previous_id = str(previous["task_id"])
            if not _deliverable(scope, previous_id).is_file():
                key = f"{key}:{previous_id}"
            break
    task = manager.submit(TASK_TYPE, {"request_id": request_id}, key)
    if task["targets"]["request_id"] != request_id:
        path.unlink()
    return task


def resolve_artifact(
    project: Any,
    sync: dict[str, Any] | None,
    ready: bool,
    *,
    offset_revision: int = 0,
    recording_alignment_revision: int = 0,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "target": "davinci", "label": "DaVinci Resolve", "format": "DRP · 原片同步母版（待手动转多机位）",
        "filename": FILENAME, "available": False, "stale": False, "stale_reason": "", "local_path": "",
        "unavailable_reason": "not_generated" if ready else "sync_not_ready",
    }
    workspace_id = str(getattr(project, "workspace_id", "") or "")
    if not ready or not sync or not workspace_id:
        return result
    scope = _scope(workspace_id, project.project_id)
    latest = None
    for task in get_device_task_manager().list():
        if task.get("type") != TASK_TYPE:
            continue
        request_id = task.get("targets", {}).get("request_id", "")
        try:
            request = _read_request(request_id)
        except (OSError, ValueError):
            continue
        if request.get("scope") != scope or request.get("sync_task_id") != sync.get("task_id"):
            continue
        if latest is None:
            latest = _safe_task(task)
        if task.get("status") == "completed" and task.get("result", {}).get("delivery_kind") == DELIVERY_KIND:
            try:
                path = _deliverable(scope, str(task["task_id"]))
            except (KeyError, ValueError):
                continue
            if path.is_file() and path.resolve() == path:
                req_offset = int(request.get("offset_revision", 0) or 0)
                req_rec = int(request.get("recording_alignment_revision", 0) or 0)
                stale_reasons: list[str] = []
                if req_offset != offset_revision:
                    stale_reasons.append(f"manual_offset_r{offset_revision}")
                if req_rec != recording_alignment_revision:
                    stale_reasons.append(f"recording_alignment_r{recording_alignment_revision}")
                result.update(
                    available=True,
                    stale=bool(stale_reasons),
                    stale_reason="、".join(stale_reasons),
                    local_path=str(path),
                    unavailable_reason="",
                )
                result["details"] = task.get("result", {})
                break
    if latest:
        result["task"] = latest
    return result


def run_task(manager: Any, task_id: str, task: dict[str, Any]) -> None:
    def cancelled() -> bool:
        return manager._cancel_requested(task_id)

    def progress(message: str) -> None:
        manager._update(task_id, stage="resolve_delivery", message=message)

    try:
        if cancelled():
            raise ResourceCancelled("Resolve 交付已取消")
        manager._update(task_id, status="running", stage="starting", message="准备 Resolve 交付")
        request_id = task_targets(task["targets"])["request_id"]
        request = _read_request(request_id)
        workspace = WorkspaceConfig.from_file(request["workspace"])
        project_id = request["project_id"]
        scope = _scope(workspace.workspace_id, project_id)
        if scope != request["scope"] or workspace.workspace_id != request["workspace_id"]:
            raise ValueError("Resolve 交付请求与当前工作区不匹配")
        config = WorkspaceRegistry(workspace).project_config(project_id)
        project = SimpleNamespace(config=config, workspace_id=workspace.workspace_id, project_id=project_id)
        with GLOBAL_RESOURCE_SCHEDULER.slot("sync", project_id, task_id, cancelled=cancelled):
            tasks = json.loads((config.output_dir / "tasks.json").read_text(encoding="utf-8"))["tasks"]
            progress("核对同步版本和本机媒体")
            plan = build_resolve_plan(project, tasks, DeviceMediaStore(), cancelled)
        if plan["sync_task_id"] != request["sync_task_id"]:
            raise ValueError("同步版本已更新，请重新生成 Resolve 工程")
        plan["project_name"] = f"{config.name} · 镜序原片同步 · {task_id[-12:]}"
        with GLOBAL_RESOURCE_SCHEDULER.slot("resolve_delivery", project_id, task_id, cancelled=cancelled):
            destination = _deliverable(scope, task_id)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix=".working-", dir=destination.parent) as folder:
                private = Path(folder)
                manifest, staging, receipt = (private / name for name in ("plan.json", FILENAME, "receipt.json"))
                manifest.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
                try:
                    _run(Path(__file__).parent, "resolve_native.py", [str(manifest), str(staging), str(receipt)],
                         progress, timeout=1200, cancel_requested=cancelled)
                except RuntimeError as error:
                    failure = next((line for line in str(error).splitlines() if line.startswith("Resolve 交付失败：")), None)
                    if failure:
                        raise ValueError(failure.removeprefix("Resolve 交付失败：")) from None
                    raise
                if cancelled():
                    raise ResourceCancelled("Resolve 交付已取消")
                result = json.loads(receipt.read_text(encoding="utf-8"))
                if (result.get("delivery_kind") != DELIVERY_KIND or result.get("native_multicam") is not False
                        or result.get("conversion_required") is not True):
                    raise ValueError("Resolve 交付回执未证明原片同步母版，请重新生成")
                (destination.parent / "原片依赖与转换说明.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                sync_report = _read_json(config.output_dir / "sync" / "sync_report.json")
                if isinstance(sync_report, dict):
                    from .sync_audio_delivery import write_recording_audit_csv

                    rate_pair = plan.get("rate") or [25, 1]
                    fps_val = float(rate_pair[0]) / float(rate_pair[1]) if len(rate_pair) == 2 and rate_pair[1] else None
                    write_recording_audit_csv(
                        destination.parent,
                        alignment=sync_report.get("recording_alignment") if isinstance(sync_report.get("recording_alignment"), dict) else None,
                        inventory=sync_report.get("recording_inventory") if isinstance(sync_report.get("recording_inventory"), dict) else None,
                        fps=fps_val,
                    )
                staging.replace(destination)
            manager._update(task_id, status="completed", stage="completed", result=result, message="原片同步母版已生成；需在 Resolve 手动转换多机位")
            _prune_old_deliveries(scope, keep_latest=3, protected_task_id=task_id)
    except ResourceCancelled:
        manager._update(task_id, status="cancelled", stage="cancelled", message="Resolve 交付已取消")
    except Exception as error:
        manager._update(task_id, status="failed", stage="failed", error=str(error), message="Resolve 交付失败")
